from __future__ import annotations

import argparse
import asyncio
import signal
import sys

from app.core.config import Settings, get_settings
from app.core.logging import get_logger, setup_logging
from app.database.session import SessionLocal, engine
from app.services.bingx_deposit_history import LiveBingxDepositHistoryProvider
from app.services.operational_monitoring import record_treasury_worker_status
from app.services.treasury_bingx_reconciliation import (
    TreasuryBingxReconciliationWorker,
)


def _provider(settings: Settings) -> LiveBingxDepositHistoryProvider:
    return LiveBingxDepositHistoryProvider(
        enabled=settings.bingx_deposit_history_enabled,
        api_key=settings.bingx_api_key.get_secret_value(),
        api_secret=settings.bingx_api_secret,
        recv_window_ms=settings.bingx_recv_window_ms,
    )


async def _run(*, once: bool) -> int:
    settings = get_settings()
    setup_logging(settings.log_level)
    logger = get_logger("treasury_bingx_reconciliation")
    worker_started = False
    try:
        if not settings.treasury_bingx_reconciliation_enabled:
            logger.error("treasury_bingx_reconciliation_disabled")
            return 2
        async with SessionLocal() as session:
            async with session.begin():
                await record_treasury_worker_status(
                    session,
                    worker_name="treasury_bingx_reconciliation",
                    state="starting",
                    started=True,
                )
        worker_started = True
        if once:
            async with SessionLocal() as session:
                await TreasuryBingxReconciliationWorker(
                    session,
                    _provider(settings),
                    enabled=True,
                ).run_once()
            return 0

        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for signal_name in ("SIGINT", "SIGTERM"):
            shutdown_signal = getattr(signal, signal_name, None)
            if shutdown_signal is not None:
                try:
                    loop.add_signal_handler(shutdown_signal, stop_event.set)
                except NotImplementedError:
                    def handle_signal(_signum: int, _frame: object) -> None:
                        del _signum, _frame
                        loop.call_soon_threadsafe(stop_event.set)

                    signal.signal(
                        shutdown_signal,
                        handle_signal,
                    )

        while not stop_event.is_set():
            try:
                async with SessionLocal() as session:
                    await TreasuryBingxReconciliationWorker(
                        session,
                        _provider(settings),
                        enabled=True,
                    ).run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("treasury_bingx_reconciliation_cycle_failed")
            try:
                await asyncio.wait_for(
                    stop_event.wait(),
                    timeout=settings.treasury_bingx_reconciliation_poll_interval_seconds,
                )
            except TimeoutError:
                continue
        return 0
    except Exception:
        logger.exception("treasury_bingx_reconciliation_failed")
        return 1
    finally:
        if worker_started:
            try:
                for state in ("stopping", "stopped"):
                    async with SessionLocal() as session:
                        async with session.begin():
                            await record_treasury_worker_status(
                                session,
                                worker_name="treasury_bingx_reconciliation",
                                state=state,
                            )
            except Exception as exc:
                logger.error(
                    "treasury_bingx_shutdown_status_failed",
                    error_category=type(exc).__name__,
                )
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Observe Treasury payout records in BingX deposit history"
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run one reconciliation pass and exit",
    )
    arguments = parser.parse_args()
    sys.exit(asyncio.run(_run(once=arguments.once)))


if __name__ == "__main__":
    main()
