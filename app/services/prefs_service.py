"""User prefs in Redis (privacy, filters, onboarding)."""

from __future__ import annotations

from redis.asyncio import Redis


class PrefsService:
    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    def _key(self, telegram_id: int) -> str:
        return f"prefs:{telegram_id}"

    async def get(self, telegram_id: int) -> dict:
        raw = await self.redis.hgetall(self._key(telegram_id))
        # redis may return bytes
        data = {
            (k.decode() if isinstance(k, bytes) else k): (
                v.decode() if isinstance(v, bytes) else v
            )
            for k, v in (raw or {}).items()
        }
        return {
            "hide_balance": data.get("hide_balance", "0") == "1",
            "hide_zero": data.get("hide_zero", "1") == "1",
            "onboarded": data.get("onboarded", "0") == "1",
            "currency": data.get("currency", "USD"),
        }

    async def set_flag(self, telegram_id: int, field: str, value: bool) -> dict:
        await self.redis.hset(self._key(telegram_id), field, "1" if value else "0")
        return await self.get(telegram_id)

    async def toggle(self, telegram_id: int, field: str) -> dict:
        prefs = await self.get(telegram_id)
        current = bool(prefs.get(field))
        return await self.set_flag(telegram_id, field, not current)
