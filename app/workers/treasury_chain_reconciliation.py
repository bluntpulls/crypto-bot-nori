from __future__ import annotations

import argparse
import asyncio
import signal
import sys

from app.blockchain.adapters.tron_mainnet_readonly import TronMainnetProviderPair
from app.core.config import get_settings
from app.core.logging import get_logger, setup_logging
from app.database.session import SessionLocal, engine
from app.services.treasury_chain_reconciliation import (
    TreasuryChainReconciliationWorker,
)


async def _run(*, once: bool) -> int:
    settings = get_settings()
    setup_logging(settings.log_level)
    logger = get_logger("treasury_chain_reconciliation")
    try:
        if not settings.treasury_chain_reconciliation_enabled:
            logger.error("treasury_chain_reconciliation_disabled")
            return 2
        providers = TronMainnetProviderPair.from_settings(settings)
        worker = TreasuryChainReconciliationWorker(
            SessionLocal,
            settings,
            providers,
            enabled=True,
            poll_interval_seconds=(
                settings.treasury_chain_reconciliation_poll_interval_seconds
            ),
        )
        if once:
            await worker.run_once()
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
        await worker.run_forever(stop_event)
        return 0
    except Exception:
        logger.exception("treasury_chain_reconciliation_failed")
        return 1
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Reconcile persisted Treasury TRON payout identities"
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
