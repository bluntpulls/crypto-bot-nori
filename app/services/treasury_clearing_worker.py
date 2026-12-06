from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.core.worker_version import WORKER_VERSION
from app.database.models import (
    TreasuryCrossNetworkClearing,
    TreasuryWorkerStatus,
)
from app.services.operational_monitoring import record_worker_instance_heartbeat
from app.services.treasury_clearing import TreasuryClearingService

_WORKER_NAME = "treasury_clearing_reconciliation"
_MAX_RETRIES = 5


@dataclass(frozen=True)
class TreasuryClearingWorkerResult:
    processed: int
    failed: int


class TreasuryClearingReconciliationWorker:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        enabled: bool,
        poll_interval_seconds: int = 30,
        batch_size: int = 100,
    ) -> None:
        if poll_interval_seconds < 1 or batch_size < 1:
            raise ValueError("Treasury clearing worker limits must be positive")
        self.session_factory = session_factory
        self.enabled = enabled
        self.poll_interval_seconds = poll_interval_seconds
        self.batch_size = batch_size
        self.logger = get_logger(_WORKER_NAME)

    async def run_once(self) -> TreasuryClearingWorkerResult:
        if not self.enabled:
            raise RuntimeError("Treasury clearing reconciliation worker is disabled")
        processed = 0
        failed = 0
        async with self.session_factory() as session:
            async with session.begin():
                status = await self._set_worker_status(
                    session,
                    state="starting",
                    started=True,
                )
                ids = await session.scalars(
                    select(TreasuryCrossNetworkClearing.id)
                    .where(
                        TreasuryCrossNetworkClearing.reconciliation_status.in_(
                            ("PENDING", "BACKED", "PAYOUT_PENDING", "DISPUTED")
                        )
                    )
                    .order_by(TreasuryCrossNetworkClearing.created_at)
                    .limit(self.batch_size)
                    .with_for_update(skip_locked=True)
                )
                clearing_ids = list(ids)
                service = TreasuryClearingService(session)
                for clearing_id in clearing_ids:
                    try:
                        async with session.begin_nested():
                            await service.reconcile_one(clearing_id)
                        processed += 1
                    except Exception as exc:
                        failed += 1
                        await self._record_failure(
                            session,
                            service,
                            clearing_id,
                            exc,
                        )
                status.state = "degraded" if failed else "healthy"
                status.last_heartbeat_at = datetime.now(UTC)
                status.last_successful_run_at = (
                    datetime.now(UTC) if failed == 0 else status.last_successful_run_at
                )
                status.processed_count += processed
                status.consecutive_failures = (
                    status.consecutive_failures + 1 if failed else 0
                )
                status.last_error_code = (
                    "clearing_reconciliation_failed" if failed else None
                )
        return TreasuryClearingWorkerResult(processed=processed, failed=failed)

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        if not self.enabled:
            raise RuntimeError("Treasury clearing reconciliation worker is disabled")
        while not stop_event.is_set():
            try:
                await self.run_once()
            except Exception as exc:
                self.logger.exception("treasury_clearing_cycle_failed")
                try:
                    await self._mark_cycle_failed(exc)
                except Exception:
                    self.logger.exception(
                        "treasury_clearing_health_update_failed"
                    )
            try:
                await asyncio.wait_for(
                    stop_event.wait(),
                    timeout=self.poll_interval_seconds,
                )
            except TimeoutError:
                continue
        await self._mark_stopped()

    async def _mark_cycle_failed(self, error: Exception) -> None:
        async with self.session_factory() as session:
            async with session.begin():
                status = await self._set_worker_status(
                    session,
                    state="degraded",
                    started=False,
                )
                status.last_heartbeat_at = datetime.now(UTC)
                status.consecutive_failures += 1
                status.last_error_code = type(error).__name__[:64]

    async def _record_failure(
        self,
        session: AsyncSession,
        service: TreasuryClearingService,
        clearing_id: UUID,
        error: Exception,
    ) -> None:
        clearing = await session.scalar(
            select(TreasuryCrossNetworkClearing)
            .where(TreasuryCrossNetworkClearing.id == clearing_id)
            .with_for_update()
        )
        if clearing is None:
            self.logger.error(
                "treasury_clearing_record_disappeared",
                clearing_id=str(clearing_id),
            )
            return
        clearing.retry_count += 1
        clearing.last_error_code = type(error).__name__[:64]
        await service._append_event(
            clearing=clearing,
            from_status=clearing.reconciliation_status,
            to_status=clearing.reconciliation_status,
            event_type="reconciliation_failed",
            actor_identity=_WORKER_NAME,
            idempotency_key=f"failure:{clearing.id}:{clearing.retry_count}",
            details={
                "error_type": type(error).__name__,
                "retry_count": clearing.retry_count,
            },
        )
        self.logger.error(
            "treasury_clearing_record_failed",
            clearing_id=str(clearing_id),
            error_type=type(error).__name__,
            retry_count=clearing.retry_count,
        )
        if clearing.retry_count >= _MAX_RETRIES:
            await service._mark_manual(
                clearing,
                "bounded_retries_exhausted",
                actor_identity=_WORKER_NAME,
            )

    async def _set_worker_status(
        self,
        session: AsyncSession,
        *,
        state: str,
        started: bool,
    ) -> TreasuryWorkerStatus:
        status = await session.scalar(
            select(TreasuryWorkerStatus)
            .where(TreasuryWorkerStatus.worker_name == _WORKER_NAME)
            .with_for_update()
        )
        now = datetime.now(UTC)
        if status is None:
            status = TreasuryWorkerStatus(
                worker_name=_WORKER_NAME,
                worker_version=WORKER_VERSION,
                state=state,
                last_started_at=now if started else None,
                last_heartbeat_at=now,
                last_attempted_at=now,
                consecutive_failures=0,
                processed_count=0,
            )
            session.add(status)
            await session.flush()
        else:
            status.worker_version = WORKER_VERSION
            status.state = state
            status.last_heartbeat_at = now
            status.last_attempted_at = now
            if started:
                status.last_started_at = now
        await record_worker_instance_heartbeat(
            session,
            worker_name=_WORKER_NAME,
            state=state,
        )
        return status

    async def _mark_stopped(self) -> None:
        async with self.session_factory() as session:
            async with session.begin():
                await self._set_worker_status(
                    session,
                    state="stopping",
                    started=False,
                )
        async with self.session_factory() as session:
            async with session.begin():
                status = await self._set_worker_status(
                    session,
                    state="stopped",
                    started=False,
                )
                status.last_heartbeat_at = datetime.now(UTC)
