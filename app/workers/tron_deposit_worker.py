from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sys
from datetime import datetime

from app.blockchain.adapters.tron_mainnet_readonly import TronMainnetProviderPair
from app.core.config import get_settings
from app.core.logging import get_logger, setup_logging
from app.database.session import SessionLocal, engine
from app.services.tron_deposit_worker import (
    TronDepositWorker,
    TronDepositWorkerOptions,
    read_worker_health,
)


async def _run(*, healthcheck: bool) -> int:
    settings = get_settings()
    setup_logging(settings.log_level)
    logger = get_logger("tron_deposit_worker")
    try:
        if healthcheck:
            health = await read_worker_health(
                SessionLocal,
                max_age_seconds=settings.tron_deposit_health_max_age_seconds,
            )
            print(
                json.dumps(
                    {
                        "worker": health.worker_name,
                        "state": health.state,
                        "healthy": health.healthy,
                        "reason": health.reason,
                        "last_heartbeat_at": _isoformat(health.last_heartbeat_at),
                        "last_successful_scan_at": _isoformat(
                            health.last_successful_scan_at
                        ),
                        "consecutive_failures": health.consecutive_failures,
                        "deposits_queued": health.deposits_queued,
                        "deposits_credited": health.deposits_credited,
                        "credit_blocked": health.credit_blocked,
                        "credit_failures": health.credit_failures,
                    },
                    sort_keys=True,
                )
            )
            return 0 if health.healthy else 1

        if not settings.tron_deposit_worker_enabled:
            logger.error("tron_deposit_worker_disabled")
            return 2

        providers = TronMainnetProviderPair.from_settings(settings)
        worker = TronDepositWorker(
            SessionLocal,
            providers,
            TronDepositWorkerOptions.from_settings(settings),
            logger=logger,
        )
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for signal_name in ("SIGINT", "SIGTERM"):
            shutdown_signal = getattr(signal, signal_name, None)
            if shutdown_signal is not None:
                try:
                    loop.add_signal_handler(shutdown_signal, stop_event.set)
                except NotImplementedError:
                    signal.signal(
                        shutdown_signal,
                        lambda _signum, _frame: loop.call_soon_threadsafe(stop_event.set),
                    )

        await worker.run_forever(stop_event)
        return 0
    finally:
        await engine.dispose()


def _isoformat(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only TRON Mainnet deposit observer")
    parser.add_argument(
        "--healthcheck",
        action="store_true",
        help="Exit nonzero unless worker heartbeat and scan time are fresh",
    )
    arguments = parser.parse_args()
    sys.exit(asyncio.run(_run(healthcheck=arguments.healthcheck)))


if __name__ == "__main__":
    main()
