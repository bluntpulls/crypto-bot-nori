from __future__ import annotations

import argparse
import asyncio
import signal
import sys

from app.blockchain.adapters.tron_mainnet_readonly import TronMainnetProviderPair
from app.core.config import get_settings
from app.core.logging import get_logger, setup_logging
from app.database.session import SessionLocal, engine
from app.services.operational_monitoring import record_treasury_worker_status
from app.services.tron_withdrawal_reconciliation import (
    TronWithdrawalReconciliationWorker,
)


async def _run(*, once: bool) -> int:
    settings = get_settings()
    setup_logging(settings.log_level)
    logger = get_logger("tron_withdrawal_reconciliation")
    worker_started = False
    try:
        if not settings.tron_withdrawal_reconciliation_enabled:
            logger.error("tron_withdrawal_reconciliation_disabled")
            return 2

        async with SessionLocal() as session:
            async with session.begin():
                await record_treasury_worker_status(
                    session,
                    worker_name="tron_withdrawal_reconciliation",
                    state="starting",
                    started=True,
                )
        worker_started = True
        providers = TronMainnetProviderPair.from_settings(settings)
        stop_event = asyncio.Event()
        if not once:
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

                        signal.signal(
                            shutdown_signal,
                            handle_signal,
                        )

        while True:
            try:
                async with SessionLocal() as session:
                    processed = await TronWithdrawalReconciliationWorker(
                        session,
                        settings,
                        providers,
                    ).run_once()
                logger.info(
                    "tron_withdrawal_reconciliation_cycle_complete",
                    processed=processed,
                )
            except Exception:
                logger.exception("tron_withdrawal_reconciliation_cycle_failed")
                if once:
                    return 1

            if once:
                return 0
            try:
                await asyncio.wait_for(
                    stop_event.wait(),
                    timeout=settings.tron_withdrawal_reconciliation_poll_interval_seconds,
                )
                return 0
            except TimeoutError:
                continue
    finally:
        if worker_started:
            try:
                for state in ("stopping", "stopped"):
                    async with SessionLocal() as session:
                        async with session.begin():
                            await record_treasury_worker_status(
                                session,
                                worker_name="tron_withdrawal_reconciliation",
                                state=state,
                            )
            except Exception as exc:
                logger.error(
                    "tron_withdrawal_shutdown_status_failed",
                    error_category=type(exc).__name__,
                )
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Reconcile persisted TRON withdrawal transactions"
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
