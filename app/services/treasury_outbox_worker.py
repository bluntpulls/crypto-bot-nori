from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Protocol
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.blockchain.adapters.tron_mainnet_readonly import TronMainnetProviderPair
from app.core.worker_version import WORKER_VERSION
from app.database.models import (
    FeePayout,
    FeePayoutOutbox,
    TreasuryTronPayoutExecution,
    TreasuryWorkerStatus,
)
from app.services.financial_ledger_service import (
    FinancialLedgerConflict,
    FinancialLedgerService,
)
from app.services.operational_monitoring import record_worker_instance_heartbeat
from app.services.tron_execution_core import TreasuryPayoutSource
from app.services.tron_treasury_execution import TreasuryPayoutExecutionAdapter

TREASURY_OUTBOX_WORKER: Final = "treasury_outbox_recovery"


class TreasuryPayoutProcessor(Protocol):
    async def process_approved_payout(self, payout_id: UUID) -> None: ...


class SharedCoreTreasuryPayoutProcessor:
    """Dispatch an outbox claim through the durable Treasury shared-core adapter."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        adapter_factory: Callable[[AsyncSession], TreasuryPayoutExecutionAdapter],
        providers: TronMainnetProviderPair,
    ) -> None:
        self.sessions = sessions
        self.adapter_factory = adapter_factory
        self.providers = providers

    async def process_approved_payout(self, payout_id: UUID) -> None:
        async with self.sessions() as session:
            execution = await session.scalar(
                select(TreasuryTronPayoutExecution).where(
                    TreasuryTronPayoutExecution.fee_payout_id == payout_id
                )
            )
            if execution is None:
                raise FinancialLedgerConflict(
                    "Treasury payout has no durable execution record"
                )
            adapter = self.adapter_factory(session)
            source = TreasuryPayoutSource(fee_payout_id=payout_id)

            if execution.status == "approved":
                await adapter.sign(payout_id=payout_id)
                await adapter.broadcast(payout_id=payout_id)
                return
            if execution.status == "signed":
                await adapter.broadcast(payout_id=payout_id)
                return
            if execution.status in {"submitted", "uncertain"}:
                if execution.transaction_id is None:
                    operation = await adapter.load_operation(source)
                    await adapter.record_manual_review(
                        operation,
                        hashlib.sha256(
                            f"interrupted-signing:{execution.id}".encode()
                        ).hexdigest(),
                    )
                    await session.commit()
                    return
                await adapter.reconcile(
                    payout_id=payout_id,
                    providers=self.providers,
                )
                return
            if execution.status in {"destination_validating", "signing"}:
                operation = await adapter.load_operation(source)
                await adapter.record_manual_review(
                    operation,
                    hashlib.sha256(
                        f"interrupted-signing:{execution.id}".encode()
                    ).hexdigest(),
                )
                await session.commit()
                return
            if execution.status in {"chain_confirmed", "exchange_pending"}:
                return
            raise FinancialLedgerConflict(
                "Treasury execution state is not eligible for outbox processing"
            )


@dataclass(frozen=True)
class TreasuryOutboxCycle:
    claimed: int
    completed: int
    failed: int


class TreasuryOutboxRecoveryWorker:
    """Lease-driven, bounded Treasury outbox handoff with restart recovery."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        processor: TreasuryPayoutProcessor,
        *,
        enabled: bool = False,
        worker_identity: str | None = None,
        poll_interval_seconds: int = 15,
    ) -> None:
        if type(poll_interval_seconds) is not int or poll_interval_seconds < 1:
            raise ValueError("Treasury outbox poll interval must be positive")
        self.sessions = sessions
        self.processor = processor
        self.enabled = enabled
        self.poll_interval_seconds = poll_interval_seconds
        self.worker_identity = worker_identity or f"treasury-outbox-{uuid4()}"
        if not self.worker_identity.strip() or len(self.worker_identity) > 128:
            raise ValueError("Treasury outbox worker identity must be 1 to 128 characters")
        self.last_error: str | None = None

    async def run_once(self, *, limit: int = 10) -> TreasuryOutboxCycle:
        if not self.enabled:
            return TreasuryOutboxCycle(claimed=0, completed=0, failed=0)
        async with self.sessions() as session:
            async with session.begin():
                payout_ids = await FinancialLedgerService(
                    session
                ).claim_fee_payout_outbox(
                    worker_identity=self.worker_identity,
                    limit=limit,
                    lease_seconds=60,
                )

        completed = 0
        failed = 0
        for payout_id in payout_ids:
            try:
                await self._validate_claim(payout_id)
                await self.processor.process_approved_payout(payout_id)
            except Exception as exc:
                self.last_error = type(exc).__name__[:64]
                async with self.sessions() as session:
                    async with session.begin():
                        await FinancialLedgerService(
                            session
                        ).fail_fee_payout_outbox_claim(
                            payout_id=payout_id,
                            worker_identity=self.worker_identity,
                            error_code=self.last_error,
                        )
                failed += 1
            else:
                async with self.sessions() as session:
                    async with session.begin():
                        await FinancialLedgerService(
                            session
                        ).complete_fee_payout_outbox_claim(
                            payout_id=payout_id,
                            worker_identity=self.worker_identity,
                        )
                self.last_error = None
                completed += 1
        await self._write_health(
            state="healthy" if failed == 0 else "degraded",
            processed_count=completed,
            last_error_code=self.last_error,
        )
        return TreasuryOutboxCycle(
            claimed=len(payout_ids),
            completed=completed,
            failed=failed,
        )

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        failures = 0
        await self._write_health(
            state="starting",
            processed_count=0,
            last_error_code=None,
        )
        try:
            while not stop_event.is_set():
                delay = self.poll_interval_seconds
                try:
                    cycle = await self.run_once()
                    failures = 0 if cycle.failed == 0 else failures + 1
                    if cycle.claimed == 0:
                        delay = self.poll_interval_seconds
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    failures += 1
                    delay = min(
                        self.poll_interval_seconds * 2 ** min(failures - 1, 8),
                        300,
                    )
                    await self._write_health(
                        state="degraded",
                        processed_count=0,
                        last_error_code=type(exc).__name__[:64],
                    )
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
                except TimeoutError:
                    pass
        finally:
            await self._write_health(
                state="stopping",
                processed_count=0,
                last_error_code=None,
            )
            await self._write_health(
                state="stopped",
                processed_count=0,
                last_error_code=None,
            )

    async def _validate_claim(self, payout_id: UUID) -> None:
        async with self.sessions() as session:
            async with session.begin():
                outbox = await session.scalar(
                    select(FeePayoutOutbox)
                    .where(FeePayoutOutbox.payout_id == payout_id)
                    .with_for_update()
                )
                payout = await session.get(FeePayout, payout_id)
                execution = await session.scalar(
                    select(TreasuryTronPayoutExecution)
                    .where(
                        TreasuryTronPayoutExecution.fee_payout_id == payout_id
                    )
                    .with_for_update()
                )
                if (
                    outbox is None
                    or outbox.status != "processing"
                    or outbox.lease_owner != self.worker_identity
                    or outbox.release_evidence_hash is None
                    or payout is None
                    or payout.status != "queued"
                    or execution is None
                    or execution.status
                    not in {
                        "approved",
                        "destination_validating",
                        "signing",
                        "signed",
                        "submitted",
                        "uncertain",
                        "chain_confirmed",
                        "exchange_pending",
                    }
                ):
                    raise FinancialLedgerConflict(
                        "Outbox claim is not bound to an authorized Treasury payout"
                    )

    async def _write_health(
        self,
        *,
        state: str,
        processed_count: int,
        last_error_code: str | None,
    ) -> None:
        async with self.sessions() as session:
            table = TreasuryWorkerStatus.__table__
            statement = pg_insert(TreasuryWorkerStatus).values(
                worker_name=TREASURY_OUTBOX_WORKER,
                worker_version=WORKER_VERSION,
                state=state,
                last_heartbeat_at=datetime.now(UTC),
                last_attempted_at=datetime.now(UTC),
                last_successful_run_at=(
                    datetime.now(UTC) if state == "healthy" else None
                ),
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
                        if state == "healthy"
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
            await session.execute(statement)
            await record_worker_instance_heartbeat(
                session,
                worker_name=TREASURY_OUTBOX_WORKER,
                state=state,
                successful_run=state == "healthy",
                error_category=last_error_code,
            )
            await session.commit()
