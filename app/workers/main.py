"""Background worker entrypoint."""

from __future__ import annotations

import asyncio

from aiogram import Bot

from app.blockchain.services.registry import AdapterRegistry
from app.core.config import get_settings
from app.core.logging import get_logger, setup_logging
from app.database.seed import seed_networks
from app.database.session import SessionLocal
from app.services.balance_service import BalanceService
from app.services.check_service import CheckService
from app.services.price_service import PriceService
from app.services.transaction_service import TransactionService
from app.services.wallet_service import WalletService
from app.services.watcher_service import WatcherService
from app.core.redis import get_redis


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

    async with SessionLocal() as session:
        await seed_networks(session, settings)

    bot = Bot(token=settings.bot_token)
    adapters = AdapterRegistry(settings)
    watcher = WatcherService(settings, adapters, bot)
    logger.info("worker_starting")
    ticks = 0
    while True:
        try:
            await watcher.run_once()
            ticks += 1
            if ticks % 4 == 0:  # ~ every minute if sleep=15
                await _expire_checks(logger)
        except Exception as exc:
            logger.warning("worker_loop_error", error=str(exc))
        await asyncio.sleep(15)


if __name__ == "__main__":
    asyncio.run(main())
