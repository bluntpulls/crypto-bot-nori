from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Final

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.blockchain.adapters.tron_mainnet_readonly import TronMainnetProviderPair
from app.core.config import Settings
from app.core.worker_version import WORKER_VERSION
from app.database.models import TreasuryTronPayoutExecution, TreasuryWorkerStatus
from app.services.operational_monitoring import record_worker_instance_heartbeat
from app.services.tron_treasury_execution import TreasuryPayoutExecutionAdapter

TREASURY_CHAIN_RECONCILIATION_WORKER: Final = "treasury_chain_reconciliation"
_MAX_BATCH_SIZE: Final = 100
_MAX_BACKOFF_SECONDS: Final = 300


class TreasuryChainReconciliationWorker:
    """Reconcile persisted Treasury transaction identities without rebroadcasting."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        settings: Settings,
        providers: TronMainnetProviderPair,
        *,
        enabled: bool = False,
        poll_interval_seconds: int = 15,
    ) -> None:
        if type(poll_interval_seconds) is not int or poll_interval_seconds < 1:
            raise ValueError("Treasury reconciliation interval must be positive")
        self.sessions = sessions
        self.settings = settings
        self.providers = providers
        self.enabled = enabled
        self.poll_interval_seconds = poll_interval_seconds

    async def run_once(self, *, limit: int = 25) -> int:
        if not self.enabled:
            return 0
        if type(limit) is not int or not 1 <= limit <= _MAX_BATCH_SIZE:
            raise ValueError("Treasury reconciliation batch size must be from 1 to 100")

        processed = 0
        try:
            async with self.sessions() as session:
                execution_ids = list(
                    (
                        await session.scalars(
                            select(TreasuryTronPayoutExecution.id)
                            .where(
                                TreasuryTronPayoutExecution.status.in_(
                                    ("submitted", "uncertain")
                                ),
                                TreasuryTronPayoutExecution.transaction_id.is_not(None),
                            )
                            .order_by(
                                TreasuryTronPayoutExecution.updated_at,
                                TreasuryTronPayoutExecution.created_at,
                            )
                            .limit(limit)
                            .with_for_update(skip_locked=True)
                        )
                    ).all()
                )
                for execution_id in execution_ids:
                    execution = await session.get(
                        TreasuryTronPayoutExecution,
                        execution_id,
                    )
                    if execution is None or execution.status not in {
                        "submitted",
                        "uncertain",
                    }:
                        continue
                    result = await TreasuryPayoutExecutionAdapter(
                        session,
                        self.settings,
                    ).reconcile(
                        payout_id=execution.fee_payout_id,
                        providers=self.providers,
                    )
                    await session.commit()
                    processed += int(result != "pending")
                await self._write_status(
                    session,
                    state="healthy",
                    last_successful_run_at=datetime.now(UTC),
                    consecutive_failures=0,
                    processed_count=processed,
                    last_error_code=None,
                )
                await session.commit()
            return processed
        except Exception as exc:
            async with self.sessions() as session:
                await self._write_status(
                    session,
                    state="degraded",
                    last_successful_run_at=None,
                    consecutive_failures_increment=True,
                    processed_count=processed,
                    last_error_code=type(exc).__name__[:64],
                )
                await session.commit()
            raise

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        failures = 0
        await self._write_start_status()
        try:
            while not stop_event.is_set():
                delay = self.poll_interval_seconds
                try:
                    await self.run_once()
                    failures = 0
                except asyncio.CancelledError:
                    raise
                except Exception:
                    failures += 1
                    delay = min(
                        self.poll_interval_seconds * (2 ** min(failures - 1, 8)),
                        _MAX_BACKOFF_SECONDS,
                    )
                await self._wait_or_stop(stop_event, delay)
        finally:
            async with self.sessions() as session:
                await self._write_status(
                    session,
                    state="stopping",
                    last_successful_run_at=None,
                    processed_count=0,
                    last_error_code=None,
                )
                await session.commit()
            async with self.sessions() as session:
                await self._write_status(
                    session,
                    state="stopped",
                    last_successful_run_at=None,
                    processed_count=0,
                    last_error_code=None,
                )
                await session.commit()

    async def _write_start_status(self) -> None:
        async with self.sessions() as session:
            await self._write_status(
                session,
                state="starting",
                last_started_at=datetime.now(UTC),
                last_successful_run_at=None,
                processed_count=0,
                last_error_code=None,
            )
            await session.commit()

    async def _write_status(
        self,
        session: AsyncSession,
        *,
        state: str,
        last_successful_run_at: datetime | None,
        processed_count: int,
        last_error_code: str | None,
        last_started_at: datetime | None = None,
        consecutive_failures: int | None = None,
        consecutive_failures_increment: bool = False,
    ) -> None:
        table = TreasuryWorkerStatus.__table__
        values: dict[str, object] = {
            "worker_name": TREASURY_CHAIN_RECONCILIATION_WORKER,
            "worker_version": WORKER_VERSION,
            "state": state,
            "last_started_at": last_started_at,
            "last_heartbeat_at": datetime.now(UTC),
            "last_attempted_at": datetime.now(UTC),
            "last_successful_run_at": last_successful_run_at,
            "consecutive_failures": consecutive_failures or 0,
            "processed_count": processed_count,
            "last_error_code": last_error_code,
        }
        statement = pg_insert(TreasuryWorkerStatus).values(**values)
        excluded = statement.excluded
        failure_value = (
            table.c.consecutive_failures + 1
            if consecutive_failures_increment
            else excluded.consecutive_failures
        )
        statement = statement.on_conflict_do_update(
            index_elements=[TreasuryWorkerStatus.worker_name],
            set_={
                "state": excluded.state,
                "worker_version": excluded.worker_version,
                "last_started_at": (
                    excluded.last_started_at
                    if last_started_at is not None
                    else table.c.last_started_at
                ),
                "last_heartbeat_at": excluded.last_heartbeat_at,
                "last_attempted_at": excluded.last_attempted_at,
                "last_successful_run_at": (
                    excluded.last_successful_run_at
                    if last_successful_run_at is not None
                    else table.c.last_successful_run_at
                ),
                "consecutive_failures": failure_value,
                "processed_count": excluded.processed_count,
                "last_error_code": excluded.last_error_code,
            },
        )
        await session.execute(statement)
        await record_worker_instance_heartbeat(
            session,
            worker_name=TREASURY_CHAIN_RECONCILIATION_WORKER,
            state=state,
            successful_run=last_successful_run_at is not None,
            error_category=last_error_code,
        )

    @staticmethod
    async def _wait_or_stop(stop_event: asyncio.Event, delay: float) -> None:
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=delay)
        except TimeoutError:
            pass
