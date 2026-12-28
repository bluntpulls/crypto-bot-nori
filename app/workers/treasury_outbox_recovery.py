from __future__ import annotations

import argparse
import asyncio
import signal
import sys

from app.blockchain.adapters.tron_mainnet_readonly import TronMainnetProviderPair
from app.blockchain.adapters.tron_withdrawal_resources import (
    TronMainnetTrc20ResourceProvider,
)
from app.core import financial_execution
from app.core.config import get_settings
from app.core.logging import get_logger, setup_logging
from app.database.session import SessionLocal, engine
from app.services.treasury_outbox_worker import (
    SharedCoreTreasuryPayoutProcessor,
    TreasuryOutboxRecoveryWorker,
)
from app.services.tron_treasury_execution import TreasuryPayoutExecutionAdapter


async def _run(*, once: bool) -> int:
    settings = get_settings()
    setup_logging(settings.log_level)
    logger = get_logger("treasury_outbox_recovery")
    try:
        if not settings.treasury_outbox_recovery_enabled:
            logger.error("treasury_outbox_recovery_disabled")
            return 2
        if not settings.treasury_payout_processing_enabled:
            logger.error("treasury_payout_processing_disabled")
            return 2
        if not financial_execution.FINANCIAL_EXECUTION_ENABLED:
            logger.error("financial_execution_disabled")
            return 2

        providers = TronMainnetProviderPair.from_settings(settings)
        resource_provider = TronMainnetTrc20ResourceProvider(providers)
        processor = SharedCoreTreasuryPayoutProcessor(
            SessionLocal,
            lambda session: TreasuryPayoutExecutionAdapter(
                session,
                settings,
                unsigned_transaction_provider=resource_provider,
                resource_provider=resource_provider,
            ),
            providers,
        )
        worker = TreasuryOutboxRecoveryWorker(
            SessionLocal,
            processor,
            enabled=True,
            poll_interval_seconds=(
                settings.treasury_outbox_recovery_poll_interval_seconds
            ),
        )
        if once:
            result = await worker.run_once()
            logger.info(
                "treasury_outbox_recovery_cycle_complete",
                claimed=result.claimed,
                completed=result.completed,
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
        logger.exception("treasury_outbox_recovery_failed")
        return 1
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Process released Treasury payout outbox records"
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run one recovery pass and exit",
    )
    args = parser.parse_args()
    sys.exit(asyncio.run(_run(once=args.once)))


if __name__ == "__main__":
    main()
