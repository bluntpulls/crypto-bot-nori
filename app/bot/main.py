"""Telegram polling bot entrypoint."""

from __future__ import annotations

import argparse
import asyncio
import os
import socket
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from aiogram import Bot, Dispatcher
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.types import (
    BotCommand,
    BotCommandScopeDefault,
    MenuButtonDefault,
    MenuButtonWebApp,
    WebAppInfo,
)
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.blockchain.services.registry import AdapterRegistry
from app.bot.emoji_pack import ensure_emoji_pack, patch_settings_from_ids
from app.bot.handlers import setup_routers
from app.bot.middlewares.access_control import AccessControlMiddleware
from app.bot.middlewares.rate_limit import RateLimitMiddleware
from app.bot.middlewares.services import ServicesMiddleware
from app.bot.telegram_client import create_bot
from app.core.config import Settings, get_settings
from app.core.logging import get_logger, setup_logging
from app.core.redis import close_redis, get_redis
from app.database.models import OperationalWorkerInstance, OperationalWorkerLease
from app.database.seed import seed_networks
from app.database.session import SessionLocal, engine
from app.services.operational_monitoring import (
    WorkerProcessIdentity,
    acquire_worker_lease,
    record_treasury_worker_status,
    record_worker_instance_heartbeat,
    release_worker_lease,
    renew_worker_lease,
    worker_process_identity,
)

POLLING_WORKER_NAME = "telegram_polling_bot"
POLLING_LEASE_SECONDS = 60
POLLING_HEARTBEAT_SECONDS = 20
MAX_TELEGRAM_RETRY_AFTER_SECONDS = 30


class TelegramStartupError(RuntimeError):
    def __init__(self, message: str, *, error_category: str) -> None:
        super().__init__(message)
        self.error_category = error_category


def create_dispatcher(settings: Settings) -> Dispatcher:
    dispatcher = Dispatcher(storage=RedisStorage.from_url(settings.redis_url))
    adapters = AdapterRegistry(settings)
    dispatcher.update.middleware(RateLimitMiddleware(settings))
    dispatcher.update.middleware(ServicesMiddleware(settings, adapters))
    dispatcher.update.middleware(AccessControlMiddleware(settings))
    dispatcher.include_router(setup_routers())
    return dispatcher


async def _telegram_request[T](
    operation: Callable[[], Awaitable[T]],
    *,
    action: str,
    attempts: int = 5,
) -> T:
    logger = get_logger("bot")
    if attempts < 1:
        raise ValueError("Telegram request attempts must be positive")
    for attempt in range(attempts):
        delay: float | None = None
        error_category = "TelegramAPIError"
        try:
            return await operation()
        except TelegramUnauthorizedError:
            raise TelegramStartupError(
                "Telegram rejected TELEGRAM_BOT_TOKEN.",
                error_category="Unauthorized",
            ) from None
        except TelegramRetryAfter as exc:
            error_category = "RateLimited"
            retry_after = float(exc.retry_after)
            if retry_after > MAX_TELEGRAM_RETRY_AFTER_SECONDS:
                raise TelegramStartupError(
                    f"Telegram {action} request was rate limited beyond the startup retry window.",
                    error_category=error_category,
                ) from None
            delay = max(retry_after, 1.0)
        except (TelegramNetworkError, TelegramServerError) as exc:
            error_category = type(exc).__name__
            delay = min(0.5 * (2**attempt), 8.0)
        except TelegramAPIError as exc:
            raise TelegramStartupError(
                f"Telegram {action} request failed.",
                error_category=type(exc).__name__,
            ) from None

        if attempt + 1 == attempts:
            raise TelegramStartupError(
                f"Telegram {action} request failed after retries.",
                error_category=error_category,
            ) from None
        logger.warning(
            "telegram_request_retry",
            action=action,
            error_category=error_category,
            delay_seconds=delay,
        )
        await asyncio.sleep(delay or 0)
    raise TelegramStartupError(
        f"Telegram {action} request failed.",
        error_category="RetryExhausted",
    )


async def _remove_webhook_preserving_updates(bot: Bot) -> bool:
    return await _telegram_request(
        lambda: bot.delete_webhook(drop_pending_updates=False),
        action="delete_webhook",
    )


async def verify_bot_identity(bot: Bot, settings: Settings):
    logger = get_logger("bot")
    me = await _telegram_request(bot.get_me, action="get_me")
    actual_username = me.username or ""
    expected_username = settings.bot_username.strip().lstrip("@")
    if not actual_username:
        raise TelegramStartupError(
            "Telegram did not return a bot username.",
            error_category="UsernameMissing",
        )
    if expected_username and actual_username.casefold() != expected_username.casefold():
        raise TelegramStartupError(
            "Telegram bot username does not match BOT_USERNAME.",
            error_category="UsernameMismatch",
        )
    settings.bot_username = actual_username
    settings.supports_inline_queries = bool(
        getattr(me, "supports_inline_queries", False)
    )
    logger.info("telegram_bot_authenticated", username=actual_username)
    return me


async def _optional_telegram_request(
    operation: Callable[[], Awaitable[object]],
    *,
    action: str,
) -> None:
    logger = get_logger("bot")
    try:
        await _telegram_request(operation, action=action)
    except TelegramStartupError as exc:
        logger.warning(
            "telegram_optional_configuration_failed",
            action=action,
            error_category=exc.error_category,
        )


async def setup_bot_chrome(bot: Bot, settings: Settings) -> None:
    await _optional_telegram_request(
        lambda: bot.set_my_name(name="NORI Wallet"),
        action="set_my_name",
    )
    await _optional_telegram_request(
        lambda: bot.set_my_description(
            description=(
                "NORI — криптокошелёк в Telegram.\n"
                "Получение, отправка и история операций."
            )
        ),
        action="set_my_description",
    )
    await _optional_telegram_request(
        lambda: bot.set_my_short_description(
            short_description="Кошелёк · чеки · переводы в Telegram"
        ),
        action="set_my_short_description",
    )
    await _optional_telegram_request(
        lambda: bot.set_my_commands(
            [
                BotCommand(command="start", description="Кошелёк"),
                BotCommand(command="wallet", description="Баланс"),
                BotCommand(command="checks", description="Чеки"),
                BotCommand(command="help", description="Помощь"),
            ],
            scope=BotCommandScopeDefault(),
        ),
        action="set_my_commands",
    )
    if settings.miniapp_url:
        await _optional_telegram_request(
            lambda: bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(
                    text="NORI",
                    web_app=WebAppInfo(url=settings.miniapp_url),
                )
            ),
            action="set_chat_menu_button",
        )
    else:
        await _optional_telegram_request(
            lambda: bot.set_chat_menu_button(menu_button=MenuButtonDefault()),
            action="set_chat_menu_button",
        )


async def _check_infrastructure(settings: Settings) -> None:
    if not settings.database_url:
        raise TelegramStartupError(
            "DATABASE_URL is required for the Telegram bot.",
            error_category="ConfigurationMissing",
        )
    if not settings.redis_url:
        raise TelegramStartupError(
            "REDIS_URL is required for the Telegram bot.",
            error_category="ConfigurationMissing",
        )
    try:
        async with SessionLocal() as session:
            await session.execute(text("SELECT 1"))
            await seed_networks(session, settings)
        await (await get_redis()).ping()
    except (SQLAlchemyError, RedisError, OSError, TimeoutError) as exc:
        raise TelegramStartupError(
            "Telegram bot dependency readiness check failed.",
            error_category=type(exc).__name__,
        ) from None


async def _register_polling_worker(
    logger,
) -> tuple[WorkerProcessIdentity, bool]:
    identity = worker_process_identity(POLLING_WORKER_NAME)
    async with SessionLocal() as session:
        async with session.begin():
            await record_worker_instance_heartbeat(
                session,
                worker_name=POLLING_WORKER_NAME,
                state="starting",
                identity=identity,
            )
            acquired = await acquire_worker_lease(
                session,
                worker_name=POLLING_WORKER_NAME,
                identity=identity,
                lease_seconds=POLLING_LEASE_SECONDS,
            )
            if acquired:
                await record_treasury_worker_status(
                    session,
                    worker_name=POLLING_WORKER_NAME,
                    state="starting",
                    identity=identity,
                    started=True,
                )
            else:
                await record_worker_instance_heartbeat(
                    session,
                    worker_name=POLLING_WORKER_NAME,
                    state="degraded",
                    identity=identity,
                    error_category="LeaseNotAcquired",
                )
    if not acquired:
        logger.error("telegram_polling_lease_not_acquired")
    return identity, acquired


async def _record_polling_status(
    identity: WorkerProcessIdentity,
    *,
    state: str,
    successful_run: bool = False,
    error_category: str | None = None,
) -> None:
    async with SessionLocal() as session:
        async with session.begin():
            await record_treasury_worker_status(
                session,
                worker_name=POLLING_WORKER_NAME,
                state=state,
                identity=identity,
                successful_run=successful_run,
                error_category=error_category,
            )


async def _maintain_polling_lease(
    dispatcher: Dispatcher,
    identity: WorkerProcessIdentity,
    stop_event: asyncio.Event,
    lease_lost_event: asyncio.Event,
    logger,
) -> None:
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(
                stop_event.wait(),
                timeout=POLLING_HEARTBEAT_SECONDS,
            )
            return
        except TimeoutError:
            pass

        try:
            async with SessionLocal() as session:
                async with session.begin():
                    renewed = await renew_worker_lease(
                        session,
                        worker_name=POLLING_WORKER_NAME,
                        identity=identity,
                        lease_seconds=POLLING_LEASE_SECONDS,
                    )
                    await record_treasury_worker_status(
                        session,
                        worker_name=POLLING_WORKER_NAME,
                        state="healthy" if renewed else "degraded",
                        identity=identity,
                        successful_run=renewed,
                        error_category=None if renewed else "LeaseLost",
                    )
        except Exception as exc:
            logger.error(
                "telegram_polling_heartbeat_failed",
                error_category=type(exc).__name__,
            )
            lease_lost_event.set()
            try:
                await dispatcher.stop_polling()
            except RuntimeError as stop_error:
                logger.error(
                    "telegram_polling_stop_failed",
                    error_category=type(stop_error).__name__,
                )
            return
        if not renewed:
            lease_lost_event.set()
            try:
                await dispatcher.stop_polling()
            except RuntimeError as exc:
                logger.error(
                    "telegram_polling_stop_failed",
                    error_category=type(exc).__name__,
                )
            return


async def _probe_url(url: str, *, attempts: int = 3) -> bool:
    try:
        import aiohttp

        timeout = aiohttp.ClientTimeout(total=5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for attempt in range(attempts):
                try:
                    async with session.get(url) as response:
                        if response.status < 500:
                            return True
                except (aiohttp.ClientError, TimeoutError):
                    pass
                await asyncio.sleep(1.0 * (attempt + 1))
    except (ImportError, OSError, TimeoutError):
        return False
    return False


async def _bg_miniapp_probe(settings: Settings, logger) -> None:
    if not settings.miniapp_url:
        return
    try:
        local_ok = await _probe_url("http://127.0.0.1:8000/miniapp/", attempts=2)
        public_ok = await _probe_url(settings.miniapp_url, attempts=2)
    except Exception as exc:
        logger.warning(
            "miniapp_probe_failed",
            error_category=type(exc).__name__,
        )
        return
    if public_ok:
        logger.info("miniapp_public_ok")
    elif local_ok:
        logger.warning(
            "miniapp_public_unreachable_keeping_url",
            hint="local Mini App route is healthy; Web App buttons remain configured",
        )
    else:
        logger.warning("miniapp_unreachable_keeping_url")


async def _bg_clear_stale_cards(logger) -> None:
    try:
        from app.bot.handlers.checks import clear_stale_check_card_keys

        redis = await get_redis()
        removed = await clear_stale_check_card_keys(redis)
        if removed:
            logger.info("check_card_cache_cleared", removed=removed, keep="v6")
    except Exception as exc:
        logger.warning(
            "check_card_cache_clear_failed",
            error_category=type(exc).__name__,
        )


async def _shutdown_polling_worker(
    identity: WorkerProcessIdentity,
    *,
    lease_acquired: bool,
    logger,
) -> None:
    if lease_acquired:
        try:
            await _record_polling_status(identity, state="stopping")
        except Exception as exc:
            logger.error(
                "telegram_polling_stopping_status_failed",
                error_category=type(exc).__name__,
            )
    try:
        async with SessionLocal() as session:
            async with session.begin():
                if lease_acquired:
                    await record_treasury_worker_status(
                        session,
                        worker_name=POLLING_WORKER_NAME,
                        state="stopped",
                        identity=identity,
                    )
                    released = await release_worker_lease(
                        session,
                        worker_name=POLLING_WORKER_NAME,
                        identity=identity,
                    )
                    if not released:
                        logger.warning("telegram_polling_lease_release_not_confirmed")
                else:
                    await record_worker_instance_heartbeat(
                        session,
                        worker_name=POLLING_WORKER_NAME,
                        state="stopped",
                        identity=identity,
                    )
    except Exception as exc:
        logger.error(
            "telegram_polling_shutdown_status_failed",
            error_category=type(exc).__name__,
        )


async def _run_bot() -> None:
    get_settings.cache_clear()
    settings = get_settings()
    setup_logging(settings.log_level)
    logger = get_logger("bot")
    if settings.network_mode == "mainnet":
        logger.warning("mainnet_mode_enabled")
    else:
        logger.info("testnet_mode")

    bot = create_bot(settings)
    dispatcher = create_dispatcher(settings)
    identity: WorkerProcessIdentity | None = None
    lease_acquired = False
    background_tasks: list[asyncio.Task[None]] = []
    try:
        await _check_infrastructure(settings)
        await verify_bot_identity(bot, settings)
        await setup_bot_chrome(bot, settings)

        emoji_ids = await ensure_emoji_pack(bot, settings)
        if emoji_ids:
            patch_settings_from_ids(settings, emoji_ids)
            logger.info("custom_emoji_ready", count=len(emoji_ids))
        else:
            logger.info("custom_emoji_fallback_unicode")

        if settings.miniapp_url:
            logger.info("miniapp_enabled")
        else:
            logger.warning("miniapp_url_missing")

        identity, lease_acquired = await _register_polling_worker(logger)
        if not lease_acquired:
            return

        await _record_polling_status(
            identity,
            state="healthy",
            successful_run=True,
        )
        await _remove_webhook_preserving_updates(bot)
        logger.info("bot_starting", brand="NoriX")
        background_tasks = [
            asyncio.create_task(_bg_miniapp_probe(settings, logger)),
            asyncio.create_task(_bg_clear_stale_cards(logger)),
        ]
        stop_event = asyncio.Event()
        lease_lost_event = asyncio.Event()
        heartbeat_task = asyncio.create_task(
            _maintain_polling_lease(
                dispatcher,
                identity,
                stop_event,
                lease_lost_event,
                logger,
            )
        )
        try:
            await dispatcher.start_polling(
                bot,
                close_bot_session=False,
            )
            if lease_lost_event.is_set():
                raise TelegramStartupError(
                    "Telegram polling stopped after the worker lease was lost.",
                    error_category="LeaseLost",
                )
        finally:
            stop_event.set()
            heartbeat_task.cancel()
            await asyncio.gather(heartbeat_task, return_exceptions=True)
    except TelegramStartupError as exc:
        logger.error(
            "telegram_bot_startup_failed",
            error_category=exc.error_category,
        )
        raise
    finally:
        for task in background_tasks:
            task.cancel()
        if background_tasks:
            await asyncio.gather(*background_tasks, return_exceptions=True)
        if identity is not None:
            await _shutdown_polling_worker(
                identity,
                lease_acquired=lease_acquired,
                logger=logger,
            )
        try:
            await bot.session.close()
        except Exception as exc:
            logger.error(
                "telegram_bot_session_close_failed",
                error_category=type(exc).__name__,
            )
        try:
            await dispatcher.storage.close()
        except Exception as exc:
            logger.error(
                "telegram_bot_fsm_storage_close_failed",
                error_category=type(exc).__name__,
            )
        try:
            await close_redis()
        except Exception as exc:
            logger.error(
                "telegram_bot_redis_close_failed",
                error_category=type(exc).__name__,
            )
        try:
            await engine.dispose()
        except Exception as exc:
            logger.error(
                "telegram_bot_database_close_failed",
                error_category=type(exc).__name__,
            )


async def _healthcheck() -> int:
    settings = get_settings()
    now = datetime.now(UTC)
    host_identity = (
        os.environ.get("HOSTNAME")
        or os.environ.get("COMPUTERNAME")
        or socket.gethostname()
    )[:255]
    try:
        async with asyncio.timeout(5):
            async with SessionLocal() as session:
                lease = await session.get(
                    OperationalWorkerLease,
                    POLLING_WORKER_NAME,
                )
                if (
                    lease is None
                    or lease.released_at is not None
                    or lease.expires_at <= now
                ):
                    return 1
                instance = await session.get(
                    OperationalWorkerInstance,
                    lease.instance_id,
                )
                if (
                    instance is None
                    or instance.worker_name != POLLING_WORKER_NAME
                    or instance.host_identity != host_identity
                    or instance.state != "healthy"
                    or now - instance.last_heartbeat_at
                    > timedelta(
                        seconds=min(
                            settings.treasury_worker_health_max_age_seconds,
                            POLLING_LEASE_SECONDS,
                        )
                    )
                ):
                    return 1
    except (SQLAlchemyError, OSError, TimeoutError):
        return 1
    return 0


async def main() -> None:
    await _run_bot()


def cli_main() -> None:
    parser = argparse.ArgumentParser(description="Run the Nori Telegram bot")
    parser.add_argument(
        "--healthcheck",
        action="store_true",
        help="check the current container's worker heartbeat and lease",
    )
    arguments = parser.parse_args()
    if arguments.healthcheck:
        raise SystemExit(asyncio.run(_healthcheck()))
    asyncio.run(main())


if __name__ == "__main__":
    cli_main()
