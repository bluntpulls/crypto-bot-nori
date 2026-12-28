"""Background worker entrypoint."""

from __future__ import annotations

import asyncio
import signal

from app.blockchain.services.registry import AdapterRegistry
from app.bot.telegram_client import create_bot
from app.core.config import get_settings
from app.core.logging import get_logger, setup_logging
from app.core.redis import close_redis, get_redis
from app.database.models import OperationalWorkerInstance
from app.database.seed import seed_networks
from app.database.session import SessionLocal, engine
from app.services.balance_service import BalanceService
from app.services.check_service import CheckService
from app.services.fee_payout_creation import FeePayoutCreationWorker
from app.services.operational_monitoring import (
    WorkerProcessIdentity,
    acquire_worker_lease,
    record_treasury_worker_status,
    record_worker_instance_heartbeat,
    release_worker_lease,
    renew_worker_lease,
    worker_process_identity,
)
from app.services.price_service import PriceService
from app.services.transaction_service import TransactionService
from app.services.wallet_service import WalletService
from app.services.watcher_service import WatcherService


async def _close_worker_resources(bot, logger) -> None:
    if bot is not None:
        try:
            await bot.session.close()
        except Exception as exc:
            logger.error(
                "worker_bot_session_close_failed",
                error_category=type(exc).__name__,
            )
    try:
        await close_redis()
    except Exception as exc:
        logger.error(
            "worker_redis_close_failed",
            error_category=type(exc).__name__,
        )
    try:
        await engine.dispose()
    except Exception as exc:
        logger.error(
            "worker_database_close_failed",
            error_category=type(exc).__name__,
        )


async def _release_worker_lease_safely(
    worker_name: str,
    identity: WorkerProcessIdentity,
    logger,
) -> None:
    try:
        async with SessionLocal() as session:
            async with session.begin():
                await release_worker_lease(
                    session,
                    worker_name=worker_name,
                    identity=identity,
                )
    except Exception as exc:
        logger.error(
            "worker_lease_release_failed",
            error_category=type(exc).__name__,
        )


async def _expire_checks(logger) -> None:
    settings = get_settings()
    redis = await get_redis()
    adapters = AdapterRegistry(settings)
    async with SessionLocal() as session:
        prices = PriceService(settings, redis)
        wallets = WalletService(session, settings, adapters)
        balances = BalanceService(session, settings, adapters, prices, redis)
        txs = TransactionService(session, settings, adapters, prices)
        checks = CheckService(session, settings, wallets, balances, txs)
        n = await checks.expire_due(limit=200)
        if n:
            logger.info("checks_expired", count=n)


async def main() -> None:
    settings = get_settings()
    setup_logging(settings.log_level)
    logger = get_logger("worker")

    logger.info("worker_starting")
    worker_name = "telegram_bot_process"
    identity = worker_process_identity(worker_name)
    lease_acquired = False
    try:
        async with SessionLocal() as session:
            async with session.begin():
                await record_treasury_worker_status(
                    session,
                    worker_name=worker_name,
                    state="starting",
                    started=True,
                )
                lease_acquired = await acquire_worker_lease(
                    session,
                    worker_name=worker_name,
                    identity=identity,
                )
                if not lease_acquired:
                    await record_treasury_worker_status(
                        session,
                        worker_name=worker_name,
                        state="degraded",
                        error_category="LeaseNotAcquired",
                    )
    except Exception:
        if lease_acquired:
            await _release_worker_lease_safely(worker_name, identity, logger)
        await _close_worker_resources(None, logger)
        raise

    if not lease_acquired:
        logger.error("worker_singleton_lease_not_acquired")
        try:
            async with SessionLocal() as session:
                async with session.begin():
                    await record_treasury_worker_status(
                        session,
                        worker_name=worker_name,
                        state="stopped",
                    )
        finally:
            await _close_worker_resources(None, logger)
        return

    stop_event = asyncio.Event()
    lease_lost_event = asyncio.Event()
    bot = None
    lease_task = None

    async def maintain_worker_lease() -> None:
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=20)
            except TimeoutError:
                try:
                    async with SessionLocal() as session:
                        async with session.begin():
                            renewed = await renew_worker_lease(
                                session,
                                worker_name=worker_name,
                                identity=identity,
                            )
                            if renewed:
                                instance = await session.get(
                                    OperationalWorkerInstance,
                                    identity.instance_id,
                                )
                                if instance is not None:
                                    await record_worker_instance_heartbeat(
                                        session,
                                        worker_name=worker_name,
                                        state=instance.state,
                                        identity=identity,
                                    )
                except Exception as exc:
                    logger.error(
                        "worker_lease_renewal_failed",
                        error_category=type(exc).__name__,
                    )
                    lease_lost_event.set()
                    return
                if not renewed:
                    lease_lost_event.set()
                    return

    ticks = 0
    try:
        loop = asyncio.get_running_loop()
        for signal_name in ("SIGINT", "SIGTERM"):
            shutdown_signal = getattr(signal, signal_name, None)
            if shutdown_signal is not None:
                try:
                    loop.add_signal_handler(shutdown_signal, stop_event.set)
                except NotImplementedError:
                    def handle_signal(*args: object) -> None:
                        del args
                        loop.call_soon_threadsafe(stop_event.set)

                    signal.signal(shutdown_signal, handle_signal)

        lease_task = asyncio.create_task(maintain_worker_lease())
        bot = create_bot(settings)
        adapters = AdapterRegistry(settings)
        watcher = WatcherService(settings, adapters, bot)
        async with SessionLocal() as session:
            await seed_networks(session, settings)
        while not stop_event.is_set():
            if lease_lost_event.is_set():
                logger.error("worker_singleton_lease_lost")
                break
            async with SessionLocal() as session:
                async with session.begin():
                    lease_current = await renew_worker_lease(
                        session,
                        worker_name=worker_name,
                        identity=identity,
                    )
            if not lease_current or stop_event.is_set() or lease_lost_event.is_set():
                logger.error("worker_singleton_lease_lost")
                break
            cycle_failed = False
            processed_count = 0
            try:
                async with SessionLocal() as session:
                    async with session.begin():
                        payout_batch = await FeePayoutCreationWorker(
                            session
                        ).run_once()
                processed_count = payout_batch.inspected
                if payout_batch.inspected:
                    logger.info(
                        "fee_payout_creation_cycle_complete",
                        inspected=payout_batch.inspected,
                        queued=payout_batch.queued,
                        deferred=payout_batch.deferred,
                    )
            except Exception:
                cycle_failed = True
                logger.exception("fee_payout_creation_cycle_failed")
            try:
                await watcher.run_once()
                ticks += 1
                if ticks % 4 == 0:
                    await _expire_checks(logger)
            except Exception as exc:
                cycle_failed = True
                logger.warning("worker_loop_error", error_type=type(exc).__name__)
            async with SessionLocal() as session:
                async with session.begin():
                    lease_renewed = await renew_worker_lease(
                        session,
                        worker_name=worker_name,
                        identity=identity,
                    )
                    await record_treasury_worker_status(
                        session,
                        worker_name=worker_name,
                        state=(
                            "degraded"
                            if cycle_failed or not lease_renewed
                            else "healthy"
                        ),
                        successful_run=not cycle_failed and lease_renewed,
                        error_category=(
                            "LeaseLost"
                            if not lease_renewed
                            else "worker_cycle_failed"
                            if cycle_failed
                            else None
                        ),
                        processed_count=processed_count,
                    )
            if not lease_renewed:
                logger.error("worker_singleton_lease_lost")
                break
            if lease_lost_event.is_set():
                logger.error("worker_singleton_lease_lost")
                break
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=15)
            except TimeoutError:
                pass
    finally:
        if lease_task is not None:
            lease_task.cancel()
            await asyncio.gather(lease_task, return_exceptions=True)
        try:
            async with SessionLocal() as session:
                async with session.begin():
                    await record_treasury_worker_status(
                        session,
                        worker_name=worker_name,
                        state="stopping",
                    )
        except Exception as exc:
            logger.error(
                "worker_shutdown_stopping_status_failed",
                error_category=type(exc).__name__,
            )
        await _release_worker_lease_safely(worker_name, identity, logger)
        try:
            async with SessionLocal() as session:
                async with session.begin():
                    await record_treasury_worker_status(
                        session,
                        worker_name=worker_name,
                        state="stopped",
                    )
        except Exception as exc:
            logger.error(
                "worker_shutdown_stopped_status_failed",
                error_category=type(exc).__name__,
            )
        await _close_worker_resources(bot, logger)


if __name__ == "__main__":
    asyncio.run(main())
