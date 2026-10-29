"""Fiat price lookups via CoinGecko with in-memory + Redis TTL cache."""

from __future__ import annotations

import time
from decimal import Decimal

import httpx
from redis.asyncio import Redis

from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)

# Process-local soft cache — skips Redis round-trips on hot home/check paths.
_MEM: dict[str, tuple[float, Decimal]] = {}
_MEM_TTL = 180.0  # seconds
_REDIS_TTL = 60  # seconds


class PriceService:
    def __init__(self, settings: Settings, redis: Redis) -> None:
        self.settings = settings
        self.redis = redis

    async def get_usd_prices(self, coingecko_ids: list[str]) -> dict[str, Decimal]:
        unique = sorted({item for item in coingecko_ids if item})
        if not unique:
            return {}
        now = time.monotonic()
        missing: list[str] = []
        prices: dict[str, Decimal] = {}
        for cg_id in unique:
            hit = _MEM.get(cg_id)
            if hit is not None and (now - hit[0]) < _MEM_TTL:
                prices[cg_id] = hit[1]
                continue
            try:
                cached = await self.redis.get(f"price:{cg_id}")
            except Exception:
                cached = None
            if cached is not None:
                value = Decimal(cached.decode() if isinstance(cached, bytes) else cached)
                prices[cg_id] = value
                _MEM[cg_id] = (now, value)
            else:
                missing.append(cg_id)
        if missing:
            fetched = await self._fetch(missing)
            for cg_id, value in fetched.items():
                prices[cg_id] = value
                _MEM[cg_id] = (now, value)
                try:
                    await self.redis.setex(f"price:{cg_id}", _REDIS_TTL, str(value))
                except Exception:
                    pass
        return prices

    async def _fetch(self, ids: list[str]) -> dict[str, Decimal]:
        params = {"ids": ",".join(ids), "vs_currencies": "usd"}
        headers = {}
        if self.settings.price_api_key:
            headers["x-cg-pro-api-key"] = self.settings.price_api_key
        url = f"{self.settings.price_api_url.rstrip('/')}/simple/price"
        try:
            async with httpx.AsyncClient(timeout=8) as client:
                response = await client.get(url, params=params, headers=headers)
                response.raise_for_status()
                payload = response.json()
        except Exception as exc:
            logger.warning("price_fetch_failed", error=str(exc))
            return {}
        result: dict[str, Decimal] = {}
        for cg_id in ids:
            usd = payload.get(cg_id, {}).get("usd")
            if usd is not None:
                result[cg_id] = Decimal(str(usd))
        return result
