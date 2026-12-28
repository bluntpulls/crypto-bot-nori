"""DB session middleware for aiogram handlers."""

from __future__ import annotations

import time
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import TelegramObject, Update

from app.blockchain.services.registry import AdapterRegistry
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.redis import get_redis
from app.database.session import SessionLocal
from app.services.balance_service import BalanceService
from app.services.price_service import PriceService
from app.services.transaction_service import TransactionService
from app.services.wallet_service import WalletService

logger = get_logger("handler")


def _update_kind(event: TelegramObject) -> str:
    if not isinstance(event, Update):
        return type(event).__name__
    for name in (
        "message",
        "callback_query",
        "inline_query",
        "chosen_inline_result",
        "edited_message",
    ):
        if getattr(event, name, None) is not None:
            return name
    return "update"


class ServicesMiddleware(BaseMiddleware):
    def __init__(self, settings: Settings, adapters: AdapterRegistry) -> None:
        self.settings = settings
        self.adapters = adapters

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        t0 = time.perf_counter()
        redis = await get_redis()
        async with SessionLocal() as session:
            prices = PriceService(self.settings, redis)
            data["session"] = session
            data["settings"] = self.settings
            data["adapters"] = self.adapters
            data["redis"] = redis
            data["wallet_service"] = WalletService(session, self.settings, self.adapters)
            data["balance_service"] = BalanceService(
                session, self.settings, self.adapters, prices, redis
            )
            data["tx_service"] = TransactionService(
                session, self.settings, self.adapters, prices
            )
            data["price_service"] = prices
            from app.services.check_service import CheckService

            data["check_service"] = CheckService(
                session,
                self.settings,
                data["wallet_service"],
                data["balance_service"],
                data["tx_service"],
            )
            from app.services.invoice_service import InvoiceService

            data["invoice_service"] = InvoiceService(
                session,
                data["wallet_service"],
                data["balance_service"],
                data["check_service"],
                self.settings,
            )
            from app.services.prefs_service import PrefsService

            data["prefs"] = PrefsService(redis)
            try:
                return await handler(event, data)
            finally:
                ms = int((time.perf_counter() - t0) * 1000)
                logger.info("handler_done", kind=_update_kind(event), ms=ms)
