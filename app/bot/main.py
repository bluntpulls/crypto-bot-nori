"""Telegram bot entrypoint — NoriX chrome + custom emoji pack."""

from __future__ import annotations

import asyncio

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    BotCommandScopeDefault,
    MenuButtonDefault,
    MenuButtonWebApp,
    WebAppInfo,
)

from app.blockchain.services.registry import AdapterRegistry
from app.bot.emoji_pack import ensure_emoji_pack, patch_settings_from_ids
from app.bot.handlers import setup_routers
from app.bot.middlewares.rate_limit import RateLimitMiddleware
from app.bot.middlewares.services import ServicesMiddleware
from app.core.config import get_settings
from app.core.logging import get_logger, setup_logging
from app.database.seed import seed_networks
from app.database.session import SessionLocal


async def _probe_url(url: str, *, attempts: int = 3) -> bool:
    """Return True if URL responds with status < 500."""
    try:
        import aiohttp

        timeout = aiohttp.ClientTimeout(total=5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for attempt in range(attempts):
                try:
                    async with session.get(url) as resp:
                        if resp.status < 500:
                            return True
                except Exception:
                    pass
                await asyncio.sleep(1.0 * (attempt + 1))
    except Exception:
        return False
    return False


async def setup_bot_chrome(bot: Bot, settings) -> None:
    try:
        await bot.set_my_name(name="NoriX")
        await bot.set_my_description(
            description=(
                "NoriX — крипто-кошелёк в Telegram.\n"
                "Получай, отправляй и дари чеки — как CryptoBot, с ясностью xRocket."
            )
        )
        await bot.set_my_short_description(
            short_description="Кошелёк · чеки · переводы в Telegram"
        )
    except Exception:
        pass

    await bot.set_my_commands(
        [
            BotCommand(command="start", description="Кошелёк"),
            BotCommand(command="wallet", description="Баланс"),
            BotCommand(command="checks", description="Чеки"),
            BotCommand(command="help", description="Помощь"),
        ],
        scope=BotCommandScopeDefault(),
    )
    if settings.miniapp_url:
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(
                text="NoriX",
                web_app=WebAppInfo(url=settings.miniapp_url),
            )
        )
    else:
        await bot.set_chat_menu_button(menu_button=MenuButtonDefault())


async def main() -> None:
    get_settings.cache_clear()
    settings = get_settings()
    setup_logging(settings.log_level)
    logger = get_logger("bot")

    if settings.network_mode == "mainnet":
        logger.warning("mainnet_mode_enabled")
    else:
        logger.info("testnet_mode")

    # Keep Mini App URL at startup — probe in background so it never blocks handlers.
    if settings.miniapp_url and not settings.miniapp_url.startswith("https://"):
        logger.warning("miniapp_url_invalid", url=settings.miniapp_url)
        settings.miniapp_url = ""

    async with SessionLocal() as session:
        await seed_networks(session, settings)

    bot = Bot(token=settings.bot_token)
    try:
        me = await bot.get_me()
        if me.username:
            settings.bot_username = me.username
            logger.info("bot_username", username=me.username)
        settings.supports_inline_queries = bool(getattr(me, "supports_inline_queries", False))
        logger.debug(
            "inline_mode",
            enabled=settings.supports_inline_queries,
        )
    except Exception:
        logger.warning("bot_username_get_me_failed", fallback=settings.bot_username)
    await setup_bot_chrome(bot, settings)

    ids = await ensure_emoji_pack(bot, settings)
    if ids:
        patch_settings_from_ids(settings, ids)
        logger.info("custom_emoji_ready", count=len(ids))
    else:
        logger.warning("custom_emoji_fallback_unicode")

    if settings.miniapp_url:
        logger.info("miniapp_enabled", url=settings.miniapp_url)
    else:
        logger.warning("miniapp_url_missing")

    dp = Dispatcher(storage=MemoryStorage())
    adapters = AdapterRegistry(settings)
    dp.update.middleware(RateLimitMiddleware(settings))
    dp.update.middleware(ServicesMiddleware(settings, adapters))
    dp.include_router(setup_routers())
    logger.info("bot_starting", brand="NoriX")

    async def _bg_miniapp_probe() -> None:
        url = settings.miniapp_url
        if not url:
            return
        local_ok = await _probe_url("http://127.0.0.1:8000/miniapp/", attempts=2)
        public_ok = await _probe_url(url, attempts=2)
        if public_ok:
            logger.info("miniapp_public_ok", url=url)
        elif local_ok:
            logger.warning(
                "miniapp_public_unreachable_keeping_url",
                url=url,
                hint="local /miniapp/ is healthy; keeping WebApp buttons",
            )
        else:
            logger.warning("miniapp_unreachable_keeping_url", url=url)

    asyncio.create_task(_bg_miniapp_probe())

    async def _bg_clear_stale_cards() -> None:
        try:
            from app.bot.handlers.checks import clear_stale_check_card_keys
            from app.core.redis import get_redis

            redis = await get_redis()
            n = await clear_stale_check_card_keys(redis)
            if n:
                logger.info("check_card_cache_cleared", removed=n, keep="v6")
        except Exception as exc:
            logger.warning("check_card_cache_clear_failed", error=str(exc))

    asyncio.create_task(_bg_clear_stale_cards())
    # Drop backlog from downtime so stale callback queries don't expire mid-handler.
    await dp.start_polling(bot, drop_pending_updates=True)


if __name__ == "__main__":
    asyncio.run(main())
