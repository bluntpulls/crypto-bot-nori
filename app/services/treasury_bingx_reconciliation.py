from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tron_mainnet import (
    TRON_MAINNET_NETWORK_KEY,
    TRON_MAINNET_USDT_CONTRACT,
)
from app.core.worker_version import WORKER_VERSION
from app.database.models import (
    BingxPayoutDestinationVersion,
    FeePayout,
    SupportedNetwork,
    SupportedToken,
    TreasuryTronPayoutExecution,
    TreasuryWorkerStatus,
)
from app.services.bingx_deposit_history import (
    BingxDepositConflict,
    BingxDepositHistoryProvider,
    BingxDepositHistoryQuery,
    BingxDepositRecord,
    match_bingx_deposit,
)
from app.services.operational_monitoring import record_worker_instance_heartbeat
from app.services.tron_treasury_payout import TreasuryTronPayoutLifecycleService

_PAGE_SIZE = 100
_MAX_PAGES = 10
_WORKER_NAME = "treasury_bingx_reconciliation"


class TreasuryBingxReconciliationError(RuntimeError):
    pass


@dataclass(frozen=True)
class TreasuryBingxWorkerHealth:
    enabled: bool
    last_success_at: datetime | None
    last_error: str | None


class TreasuryBingxReconciliationWorker:
    """Read-only BingX deposit observer; it never infers an exchange credit."""

    def __init__(
        self,
        session: AsyncSession,
        provider: BingxDepositHistoryProvider,
        *,
        enabled: bool = False,
    ) -> None:
        self.session = session
        self.provider = provider
        self.enabled = enabled
        self.lifecycle = TreasuryTronPayoutLifecycleService(
            session,
            admin_ids=set(),
        )
        self._last_success_at: datetime | None = None
        self._last_error: str | None = None

    @property
    def health(self) -> TreasuryBingxWorkerHealth:
        return TreasuryBingxWorkerHealth(
            enabled=self.enabled,
            last_success_at=self._last_success_at,
            last_error=self._last_error,
        )

    async def run_once(self, *, limit: int = 50) -> int:
        if not self.enabled:
            return 0
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("BingX reconciliation batch size must be from 1 to 500")
        started_at = datetime.now(UTC)
        try:
            execution_ids = list(
                (
                    await self.session.scalars(
                        select(TreasuryTronPayoutExecution.id)
                        .where(
                            TreasuryTronPayoutExecution.status.in_(
                                ("chain_confirmed", "exchange_pending")
                            )
                        )
                        .order_by(
                            TreasuryTronPayoutExecution.bingx_last_checked_at.asc().nulls_first(),
                            TreasuryTronPayoutExecution.created_at,
                        )
                        .limit(limit)
                    )
                ).all()
            )
            processed = 0
            for execution_id in execution_ids:
                if await self._reconcile_one(execution_id, started_at=started_at):
                    processed += 1
            self._last_success_at = datetime.now(UTC)
            self._last_error = None
            await self._persist_health(
                state="healthy",
                processed_count=processed,
                last_successful_run_at=self._last_success_at,
                last_error_code=None,
            )
            return processed
        except Exception as exc:
            await self.session.rollback()
            self._last_error = type(exc).__name__
            await self._persist_health(
                state="degraded",
                processed_count=0,
                last_successful_run_at=None,
                last_error_code=type(exc).__name__[:64],
            )
            raise

    async def _persist_health(
        self,
        *,
        state: str,
        processed_count: int,
        last_successful_run_at: datetime | None,
        last_error_code: str | None,
    ) -> None:
        table = TreasuryWorkerStatus.__table__
        statement = pg_insert(TreasuryWorkerStatus).values(
            worker_name=_WORKER_NAME,
            worker_version=WORKER_VERSION,
            state=state,
            last_heartbeat_at=datetime.now(UTC),
            last_attempted_at=datetime.now(UTC),
            last_successful_run_at=last_successful_run_at,
            consecutive_failures=0 if state == "healthy" else 1,
            processed_count=processed_count,
            last_error_code=last_error_code,
        )
        excluded = statement.excluded
        statement = statement.on_conflict_do_update(
            index_elements=[TreasuryWorkerStatus.worker_name],
            set_={
                "state": excluded.state,
                "worker_version": excluded.worker_version,
                "last_heartbeat_at": excluded.last_heartbeat_at,
                "last_attempted_at": excluded.last_attempted_at,
                "last_successful_run_at": (
                    excluded.last_successful_run_at
                    if last_successful_run_at is not None
                    else table.c.last_successful_run_at
                ),
                "consecutive_failures": (
                    0
                    if state == "healthy"
                    else table.c.consecutive_failures + 1
                ),
                "processed_count": excluded.processed_count,
                "last_error_code": excluded.last_error_code,
            },
        )
        await self.session.execute(statement)
        await record_worker_instance_heartbeat(
            self.session,
            worker_name=_WORKER_NAME,
            state=state,
            successful_run=last_successful_run_at is not None,
            error_category=last_error_code,
        )
        await self.session.commit()

    async def _reconcile_one(
        self,
        execution_id: UUID,
        *,
        started_at: datetime,
    ) -> bool:
        execution = await self.session.scalar(
            select(TreasuryTronPayoutExecution)
            .where(
                TreasuryTronPayoutExecution.id == execution_id,
                TreasuryTronPayoutExecution.status.in_(("chain_confirmed", "exchange_pending")),
            )
            .with_for_update(skip_locked=True)
        )
        if execution is None or (
            execution.bingx_last_checked_at is not None
            and execution.bingx_last_checked_at >= started_at
        ):
            return False
        if not execution.transaction_id:
            raise TreasuryBingxReconciliationError(
                "Chain-confirmed payout has no durable transaction identity"
            )
        payout = await self.session.get(FeePayout, execution.fee_payout_id)
        if payout is None:
            raise LookupError("Treasury fee payout was not found")
        destination = await self.session.get(
            BingxPayoutDestinationVersion,
            payout.destination_version_id,
        )
        if destination is None:
            raise TreasuryBingxReconciliationError("Treasury payout destination version is missing")
        network = await self.session.get(SupportedNetwork, destination.network_id)
        token = await self.session.get(SupportedToken, destination.asset_token_id)
        if (
            network is None
            or token is None
            or network.key != TRON_MAINNET_NETWORK_KEY
            or token.symbol.upper() != "USDT"
            or token.decimals != 6
            or token.contract_address != TRON_MAINNET_USDT_CONTRACT
        ):
            raise TreasuryBingxReconciliationError(
                "BingX reconciliation source is not Mainnet TRON USDT"
            )
        records = await self._query_records(
            execution.transaction_id,
            start_time_ms=max(0, int(payout.created_at.timestamp() * 1000)),
        )
        raw_amount = payout.amount_base_units
        if isinstance(raw_amount, Decimal):
            amount_base_units = raw_amount
        elif isinstance(raw_amount, int) and not isinstance(raw_amount, bool):
            amount_base_units = Decimal(raw_amount)
        else:
            raise TreasuryBingxReconciliationError(
                "Treasury payout amount is not a supported base-unit value"
            )
        if amount_base_units <= 0 or amount_base_units != amount_base_units.to_integral_value():
            raise TreasuryBingxReconciliationError(
                "Treasury payout amount is not an integer USDT base-unit value"
            )
        expected_amount = amount_base_units.scaleb(-6)
        try:
            record = match_bingx_deposit(
                records,
                transaction_id=execution.transaction_id,
                amount=expected_amount,
                destination_address=destination.destination_address,
            )
        except BingxDepositConflict:
            execution.bingx_status_code = None
            await self._mark_manual_review(
                execution,
                reason="conflicting_bingx_records",
                evidence=self._records_evidence(execution.transaction_id, records),
            )
            await self.session.commit()
            return True

        observation = self._records_evidence(
            execution.transaction_id,
            records,
            status_code=record.status_code if record is not None else None,
        )
        if execution.status == "chain_confirmed":
            await self._transition(
                execution,
                from_state="chain_confirmed",
                to_state="exchange_pending",
                event_type="exchange_pending",
                evidence=observation,
            )
        execution.bingx_status_code = record.status_code if record is not None else None
        execution.bingx_last_checked_at = datetime.now(UTC)
        await self.session.commit()
        return True

    async def _query_records(
        self,
        transaction_id: str,
        *,
        start_time_ms: int,
    ) -> tuple[BingxDepositRecord, ...]:
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        records: list[BingxDepositRecord] = []
        for page_number in range(_MAX_PAGES):
            page = await self.provider.query_deposits(
                BingxDepositHistoryQuery(
                    transaction_id=transaction_id,
                    start_time_ms=start_time_ms,
                    end_time_ms=now_ms,
                    offset=page_number * _PAGE_SIZE,
                    limit=_PAGE_SIZE,
                )
            )
            records.extend(page)
            if len(page) < _PAGE_SIZE:
                return tuple(records)
        raise TreasuryBingxReconciliationError(
            "BingX transaction history exceeded the bounded pagination window"
        )

    async def _mark_manual_review(
        self,
        execution: TreasuryTronPayoutExecution,
        *,
        reason: str,
        evidence: dict[str, object],
    ) -> None:
        if execution.status == "chain_confirmed":
            await self._transition(
                execution,
                from_state="chain_confirmed",
                to_state="exchange_pending",
                event_type="exchange_pending",
                evidence=evidence,
            )
        if execution.status != "exchange_pending":
            raise TreasuryBingxReconciliationError(
                "Payout cannot enter manual review from its current state"
            )
        execution.status = "manual_review"
        execution.bingx_last_checked_at = datetime.now(UTC)
        await self._transition(
            execution,
            from_state="exchange_pending",
            to_state="manual_review",
            event_type="manual_review",
            evidence={"reason": reason, **evidence},
        )

    async def _transition(
        self,
        execution: TreasuryTronPayoutExecution,
        *,
        from_state: str,
        to_state: str,
        event_type: str,
        evidence: dict[str, object],
    ) -> None:
        execution.status = to_state
        await self.lifecycle._audit(
            execution=execution,
            from_state=from_state,
            to_state=to_state,
            event_type=event_type,
            actor="treasury-bingx-reconciler",
            evidence=evidence,
            idempotency_key=f"{event_type}:{uuid4()}",
        )

    @staticmethod
    def _records_evidence(
        transaction_id: str,
        records: tuple[BingxDepositRecord, ...],
        *,
        status_code: int | None = None,
    ) -> dict[str, object]:
        record_values = [
            {
                "asset": record.asset,
                "network": record.network,
                "amount": str(record.amount),
                "transaction_id": record.transaction_id,
                "status_code": record.status_code,
                "address": record.address,
                "insert_time_ms": record.insert_time_ms,
            }
            for record in records
        ]
        digest = hashlib.sha256(
            json.dumps(record_values, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return {
            "transaction_id": transaction_id,
            "record_count": len(records),
            "status_code": status_code,
            "records_hash": digest,
        }
