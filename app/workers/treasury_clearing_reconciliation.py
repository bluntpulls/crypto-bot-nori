from __future__ import annotations

import argparse
import asyncio
import signal
import sys

from app.core.config import get_settings
from app.core.logging import get_logger, setup_logging
from app.services.treasury_clearing_worker import (
    TreasuryClearingReconciliationWorker,
)


async def _run(*, once: bool) -> int:
    settings = get_settings()
    setup_logging(settings.log_level)
    logger = get_logger("treasury_clearing_reconciliation")
    from app.database.session import SessionLocal, engine

    try:
        if not settings.treasury_clearing_reconciliation_enabled:
            logger.error("treasury_clearing_reconciliation_disabled")
            return 2
        worker = TreasuryClearingReconciliationWorker(
            SessionLocal,
            enabled=True,
            poll_interval_seconds=(
                settings.treasury_clearing_reconciliation_poll_interval_seconds
            ),
        )
        if once:
            result = await worker.run_once()
            logger.info(
                "treasury_clearing_reconciliation_complete",
                processed=result.processed,
                failed=result.failed,
            )
            return 0 if result.failed == 0 else 1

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

                    signal.signal(shutdown_signal, handle_signal)
        await worker.run_forever(stop_event)
        return 0
    except Exception:
        logger.exception("treasury_clearing_reconciliation_failed")
        return 1
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Reconcile Treasury cross-network clearing records"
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
