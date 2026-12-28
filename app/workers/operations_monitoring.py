from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import UTC, datetime, timedelta

from aiogram import Bot

from app.bot.telegram_client import create_bot
from app.core.config import get_settings
from app.core.logging import get_logger, setup_logging
from app.core.redis import close_redis, get_redis
from app.database.session import SessionLocal, engine
from app.services.operational_monitoring import (
    AdminTelegramAlertAdapter,
    OperationalAlertEvent,
    OperationalAlertService,
    build_operational_health_report,
)


async def _run(*, once: bool) -> int:
    settings = get_settings()
    setup_logging(settings.log_level)
    logger = get_logger("operations_monitoring")
    if not settings.operations_alerts_enabled:
        logger.error("operations_alerts_disabled")
        return 2

    bot: Bot | None = None
    try:
        bot = create_bot(settings)
        dispatcher = AdminTelegramAlertAdapter(bot, settings.admin_ids)
        alerts = OperationalAlertService(
            SessionLocal,
            dispatcher,
            enabled=True,
            rate_limit_seconds=settings.operations_alert_rate_limit_seconds,
        )
        last_ephemeral_alert: dict[str, datetime] = {}

        async def ping_redis() -> object:
            return await (await get_redis()).ping()

        while True:
            report = await build_operational_health_report(
                settings,
                SessionLocal,
                redis_ping=ping_redis,
            )
            candidates = report.get("alert_candidates", [])
            if not isinstance(candidates, list):
                candidates = []
            for candidate in candidates:
                if not isinstance(candidate, dict):
                    continue
                try:
                    event = OperationalAlertEvent(
                        alert_type=str(candidate["alert_type"]),
                        severity=str(candidate["severity"]),
                        scope=str(candidate["scope"]),
                    )
                    database = report.get("database")
                    migration = report.get("migration")
                    persistent_alerts_available = (
                        isinstance(database, dict)
                        and database.get("status") == "healthy"
                        and isinstance(migration, dict)
                        and migration.get("status") == "healthy"
                    )
                    if persistent_alerts_available:
                        await alerts.publish(event)
                    else:
                        previous = last_ephemeral_alert.get(event.alert_type)
                        now = datetime.now(UTC)
                        if previous is None or now - previous >= timedelta(
                            seconds=settings.operations_alert_rate_limit_seconds
                        ):
                            await dispatcher.dispatch(event)
                            last_ephemeral_alert[event.alert_type] = now
                except Exception as exc:
                    logger.error(
                        "operations_alert_dispatch_failed",
                        alert_type=candidate.get("alert_type"),
                        error_category=type(exc).__name__,
                    )
            if once:
                return 0
            await asyncio.sleep(settings.operations_monitor_poll_interval_seconds)
    finally:
        try:
            if bot is not None:
                await bot.session.close()
        finally:
            try:
                await close_redis()
            finally:
                await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Monitor operational health")
    parser.add_argument("--once", action="store_true", help="Run one monitoring cycle")
    arguments = parser.parse_args()
    sys.exit(asyncio.run(_run(once=arguments.once)))


if __name__ == "__main__":
    main()
