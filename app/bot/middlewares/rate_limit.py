"""Rate limiting middleware."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import TelegramObject, Update, User

from app.core.config import Settings
from app.core.redis import get_redis

_INCREMENT_WITH_EXPIRY = (
    "local count = redis.call('INCR', KEYS[1]); "
    "if count == 1 then redis.call('EXPIRE', KEYS[1], ARGV[1]); end; "
    "return count"
)


class RateLimitMiddleware(BaseMiddleware):
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        # Unanswered inline queries fall back to plain "@bot query" text in chats.
        if isinstance(event, Update) and (
            event.inline_query is not None or event.chosen_inline_result is not None
        ):
            return await handler(event, data)

        user: User | None = data.get("event_from_user")
        if user is None:
            return await handler(event, data)
        redis = await get_redis()
        key = f"rl:{user.id}"
        count = int(await redis.eval(_INCREMENT_WITH_EXPIRY, 1, key, 60))
        if count > self.settings.rate_limit_per_minute:
            return None
        return await handler(event, data)
