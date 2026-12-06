from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.stdlib import BoundLogger

from app.blockchain.adapters.tron_mainnet_readonly import TronMainnetProviderPair
from app.core.config import Settings
from app.core.tron_mainnet import TRON_MAINNET_NETWORK_KEY
from app.core.worker_version import WORKER_VERSION
from app.database.models import (
    SupportedNetwork,
    TronDepositWorkerStatus,
    Wallet,
    WalletAddress,
)
from app.services.operational_monitoring import record_worker_instance_heartbeat
from app.services.tron_deposit_credit_dispatcher import (
    TronDepositCreditDispatcher,
)
from app.services.tron_deposit_observer import TronDepositObserver

TRON_DEPOSIT_WORKER_NAME: Final = "tron-mainnet-deposit"


@dataclass(frozen=True)
class TronDepositWorkerOptions:
    initial_block: int = 0
    scan_batch_blocks: int = 100
    transaction_page_size: int = 100
    max_batches_per_address: int = 10
    poll_interval_seconds: int = 15
    backoff_base_seconds: int = 2
    backoff_max_seconds: int = 300

    @classmethod
    def from_settings(cls, settings: Settings) -> TronDepositWorkerOptions:
        return cls(
            initial_block=settings.tron_deposit_initial_block,
            scan_batch_blocks=settings.tron_deposit_scan_batch_blocks,
            transaction_page_size=settings.tron_deposit_transaction_page_size,
            max_batches_per_address=settings.tron_deposit_max_batches_per_address,
            poll_interval_seconds=settings.tron_deposit_poll_interval_seconds,
            backoff_base_seconds=settings.tron_deposit_backoff_base_seconds,
            backoff_max_seconds=settings.tron_deposit_backoff_max_seconds,
        )


@dataclass(frozen=True)
class TronDepositWorkerCycle:
    addresses_processed: int
    ranges_processed: int
    last_wallet_address_id: int | None
    review_required: bool
    deposits_queued: int
    deposits_credited: int
    credit_blocked: int
    credit_failures: int


@dataclass(frozen=True)
class TronDepositWorkerHealth:
    worker_name: str
    state: str
    healthy: bool
    reason: str
    last_heartbeat_at: datetime | None
    last_successful_scan_at: datetime | None
    consecutive_failures: int
    deposits_queued: int
    deposits_credited: int
    credit_blocked: int
    credit_failures: int


class TronDepositWorker:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        providers: TronMainnetProviderPair,
        options: TronDepositWorkerOptions,
        *,
        logger: BoundLogger,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], Coroutine[Any, Any, None]] = asyncio.sleep,
    ) -> None:
        self.sessions = sessions
        self.providers = providers
        self.options = options
        self.logger = logger
        self._clock = clock
        self._sleep = sleep

    async def run_once(self) -> TronDepositWorkerCycle:
        async with self.sessions() as session:
            address_ids = list(
                (
                    await session.scalars(
                        select(WalletAddress.id)
                        .join(
                            SupportedNetwork,
                            SupportedNetwork.id == WalletAddress.network_id,
                        )
                        .join(Wallet, Wallet.id == WalletAddress.wallet_id)
                        .where(
                            SupportedNetwork.key == TRON_MAINNET_NETWORK_KEY,
                            Wallet.is_active.is_(True),
                        )
                        .order_by(WalletAddress.id)
                    )
                ).all()
            )

        ranges_processed = 0
        review_required = False
        last_wallet_address_id: int | None = None
        for wallet_address_id in address_ids:
            last_wallet_address_id = wallet_address_id
            for _ in range(self.options.max_batches_per_address):
                async with self.sessions() as session:
                    observer = TronDepositObserver(session, self.providers)
                    result = await observer.scan_address(
                        wallet_address_id,
                        initial_block=self.options.initial_block,
                        batch_size=self.options.scan_batch_blocks,
                        transaction_page_size=self.options.transaction_page_size,
                    )
                    await session.commit()

                made_progress = result.scanned_through >= result.scanned_from
                ranges_processed += int(made_progress)
                review_required = review_required or result.requires_review
                if result.requires_review or not made_progress:
                    break

        credit_result = await TronDepositCreditDispatcher(
            self.sessions,
            logger=self.logger,
        ).run_once()
        review_required = (
            review_required
            or credit_result.review_required > 0
            or credit_result.rejected > 0
        )
        degraded = (
            review_required
            or credit_result.blocked > 0
            or credit_result.failed > 0
        )
        error_code = None
        if credit_result.blocked:
            error_code = "FinancialExecutionDisabled"
        elif credit_result.failed:
            error_code = "DepositCreditFailure"
        elif review_required:
            error_code = "DepositCreditReviewRequired"

        await self._write_status(
            state="degraded" if degraded else "healthy",
            last_successful_scan_at=self._now(),
            last_wallet_address_id=last_wallet_address_id,
            addresses_processed=len(address_ids),
            ranges_processed=ranges_processed,
            deposits_queued=credit_result.queued,
            deposits_credited=credit_result.credited,
            credit_blocked=credit_result.blocked,
            credit_failures=credit_result.failed,
            consecutive_failures=0,
            last_error_code=error_code,
        )

        return TronDepositWorkerCycle(
            addresses_processed=len(address_ids),
            ranges_processed=ranges_processed,
            last_wallet_address_id=last_wallet_address_id,
            review_required=review_required,
            deposits_queued=credit_result.queued,
            deposits_credited=credit_result.credited,
            credit_blocked=credit_result.blocked,
            credit_failures=credit_result.failed,
        )

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        failures = 0
        last_error_code: str | None = None
        await self._write_status(
            state="starting",
            last_started_at=self._now(),
            addresses_processed=0,
            ranges_processed=0,
            consecutive_failures=0,
            last_error_code=None,
        )
        self.logger.info("tron_deposit_worker_started", worker=TRON_DEPOSIT_WORKER_NAME)
        try:
            while not stop_event.is_set():
                delay = self.options.poll_interval_seconds
                try:
                    cycle = await self.run_once()
                    failures = 0
                    last_error_code = None
                    self.logger.info(
                        "tron_deposit_scan_cycle_complete",
                        addresses=cycle.addresses_processed,
                        ranges=cycle.ranges_processed,
                        review_required=cycle.review_required,
                        deposits_queued=cycle.deposits_queued,
                        deposits_credited=cycle.deposits_credited,
                        credit_blocked=cycle.credit_blocked,
                        credit_failures=cycle.credit_failures,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    failures += 1
                    last_error_code = type(exc).__name__[:64]
                    delay = self._backoff_delay(failures)
                    await self._write_status(
                        state="degraded",
                        addresses_processed=0,
                        ranges_processed=0,
                        consecutive_failures=failures,
                        last_error_code=last_error_code,
                    )
                    self.logger.warning(
                        "tron_deposit_scan_cycle_failed",
                        error_type=type(exc).__name__,
                        consecutive_failures=failures,
                        retry_in_seconds=delay,
                    )

                await self._wait_or_stop(stop_event, delay)
        finally:
            await self._write_status(
                state="stopping",
                addresses_processed=0,
                ranges_processed=0,
                consecutive_failures=failures,
                last_error_code=last_error_code,
            )
            await self._write_status(
                state="stopped",
                addresses_processed=0,
                ranges_processed=0,
                consecutive_failures=failures,
                last_error_code=last_error_code,
            )
            self.logger.info("tron_deposit_worker_stopped", worker=TRON_DEPOSIT_WORKER_NAME)

    async def _write_status(
        self,
        *,
        state: str,
        last_started_at: datetime | None = None,
        last_successful_scan_at: datetime | None = None,
        last_wallet_address_id: int | None = None,
        addresses_processed: int,
        ranges_processed: int,
        consecutive_failures: int,
        last_error_code: str | None,
        deposits_queued: int = 0,
        deposits_credited: int = 0,
        credit_blocked: int = 0,
        credit_failures: int = 0,
    ) -> None:
        now = self._now()
        table = TronDepositWorkerStatus.__table__
        statement = pg_insert(TronDepositWorkerStatus).values(
            worker_name=TRON_DEPOSIT_WORKER_NAME,
            worker_version=WORKER_VERSION,
            state=state,
            last_started_at=last_started_at,
            last_heartbeat_at=now,
            last_attempted_at=now,
            last_successful_scan_at=last_successful_scan_at,
            last_wallet_address_id=last_wallet_address_id,
            addresses_processed=addresses_processed,
            ranges_processed=ranges_processed,
            deposits_queued=deposits_queued,
            deposits_credited=deposits_credited,
            credit_blocked=credit_blocked,
            credit_failures=credit_failures,
            consecutive_failures=consecutive_failures,
            last_error_code=last_error_code,
        )
        excluded = statement.excluded
        statement = statement.on_conflict_do_update(
            index_elements=[TronDepositWorkerStatus.worker_name],
            set_={
                "state": excluded.state,
                "worker_version": excluded.worker_version,
                "last_started_at": func.coalesce(
                    excluded.last_started_at,
                    table.c.last_started_at,
                ),
                "last_heartbeat_at": excluded.last_heartbeat_at,
                "last_attempted_at": excluded.last_attempted_at,
                "last_successful_scan_at": func.coalesce(
                    excluded.last_successful_scan_at,
                    table.c.last_successful_scan_at,
                ),
                "last_wallet_address_id": func.coalesce(
                    excluded.last_wallet_address_id,
                    table.c.last_wallet_address_id,
                ),
                "addresses_processed": excluded.addresses_processed,
                "ranges_processed": excluded.ranges_processed,
                "deposits_queued": excluded.deposits_queued,
                "deposits_credited": excluded.deposits_credited,
                "credit_blocked": excluded.credit_blocked,
                "credit_failures": excluded.credit_failures,
                "consecutive_failures": excluded.consecutive_failures,
                "last_error_code": excluded.last_error_code,
            },
        )
        async with self.sessions() as session:
            async with session.begin():
                await session.execute(statement)
                await record_worker_instance_heartbeat(
                    session,
                    worker_name=TRON_DEPOSIT_WORKER_NAME,
                    state=state,
                    successful_run=last_successful_scan_at is not None,
                    error_category=last_error_code,
                )

    def _backoff_delay(self, failures: int) -> int:
        exponent = min(failures - 1, 30)
        return min(
            self.options.backoff_base_seconds * (2**exponent),
            self.options.backoff_max_seconds,
        )

    async def _wait_or_stop(self, stop_event: asyncio.Event, delay: float) -> None:
        tasks: tuple[asyncio.Task[Any], asyncio.Task[Any]] = (
            asyncio.create_task(stop_event.wait()),
            asyncio.create_task(self._sleep(delay)),
        )
        try:
            done, _ = await asyncio.wait(
                tasks,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                task.result()
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Worker clock must return a timezone-aware datetime")
        return now.astimezone(UTC)


async def read_worker_health(
    sessions: async_sessionmaker[AsyncSession],
    *,
    max_age_seconds: int,
    now: datetime | None = None,
) -> TronDepositWorkerHealth:
    if max_age_seconds < 1:
        raise ValueError("Worker health maximum age must be positive")
    current_time = now or datetime.now(UTC)
    if current_time.tzinfo is None or current_time.utcoffset() is None:
        raise ValueError("Health check time must be timezone-aware")
    current_time = current_time.astimezone(UTC)
    async with sessions() as session:
        status = await session.get(TronDepositWorkerStatus, TRON_DEPOSIT_WORKER_NAME)
    if status is None:
        return TronDepositWorkerHealth(
            worker_name=TRON_DEPOSIT_WORKER_NAME,
            state="unknown",
            healthy=False,
            reason="worker_status_missing",
            last_heartbeat_at=None,
            last_successful_scan_at=None,
            consecutive_failures=0,
            deposits_queued=0,
            deposits_credited=0,
            credit_blocked=0,
            credit_failures=0,
        )

    heartbeat = status.last_heartbeat_at
    successful_scan = status.last_successful_scan_at
    if status.state != "healthy":
        reason = "worker_not_healthy"
        healthy = False
    elif heartbeat is None or (current_time - heartbeat) > timedelta(seconds=max_age_seconds):
        reason = "heartbeat_stale"
        healthy = False
    elif successful_scan is None or (
        current_time - successful_scan
    ) > timedelta(seconds=max_age_seconds):
        reason = "successful_scan_stale"
        healthy = False
    else:
        reason = "ok"
        healthy = True
    return TronDepositWorkerHealth(
        worker_name=TRON_DEPOSIT_WORKER_NAME,
        state=status.state,
        healthy=healthy,
        reason=reason,
        last_heartbeat_at=heartbeat,
        last_successful_scan_at=successful_scan,
        consecutive_failures=status.consecutive_failures,
        deposits_queued=status.deposits_queued,
        deposits_credited=status.deposits_credited,
        credit_blocked=status.credit_blocked,
        credit_failures=status.credit_failures,
    )
