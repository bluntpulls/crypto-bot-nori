"""Fiat price lookups via CoinGecko with in-memory + Redis TTL cache."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

import httpx
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)

# Process-local soft cache — skips Redis round-trips on hot home/check paths.
_MEM: dict[str, tuple[float, Decimal]] = {}
_VERIFIED_MEM: dict[str, tuple[float, VerifiedPrice]] = {}
_MEM_TTL = 180.0  # seconds
_REDIS_TTL = 60  # seconds
_VERIFIED_CACHE_PREFIX = "verified_price:"


@dataclass(frozen=True)
class VerifiedPrice:
    value_usd: Decimal
    source: str
    retrieved_at: datetime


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
                    await self.redis.setex(
                        f"price_ts:{cg_id}",
                        _REDIS_TTL,
                        str(time.time()),
                    )
                    await self.redis.setex(
                        f"price_source:{cg_id}",
                        _REDIS_TTL,
                        self._source_name(),
                    )
                except Exception:
                    pass
        return prices

    async def get_verified_usd_price(self, coingecko_id: str) -> Decimal | None:
        snapshot = await self.get_verified_usd_price_snapshot(coingecko_id)
        return snapshot.value_usd if snapshot is not None else None

    async def get_verified_usd_price_snapshot(
        self,
        coingecko_id: str,
    ) -> VerifiedPrice | None:
        if not coingecko_id:
            return None
        max_age_seconds = self.settings.price_max_age_seconds
        if max_age_seconds <= 0:
            return None

        now = datetime.now(UTC)
        now_monotonic = time.monotonic()
        cached_snapshot = _VERIFIED_MEM.get(coingecko_id)
        if cached_snapshot is not None:
            monotonic_at, snapshot = cached_snapshot
            age = now - snapshot.retrieved_at
            if (
                now_monotonic - monotonic_at < min(_MEM_TTL, max_age_seconds)
                and timedelta(0) <= age <= timedelta(seconds=max_age_seconds)
                and snapshot.source == self._source_name()
            ):
                return snapshot

        try:
            cached_snapshot = await self.redis.get(
                f"{_VERIFIED_CACHE_PREFIX}{coingecko_id}"
            )
        except RedisError as exc:
            logger.warning(
                "price_cache_read_failed",
                error_type=type(exc).__name__,
            )
            cached_snapshot = None

        if cached_snapshot is not None:
            try:
                cached_value = (
                    cached_snapshot.decode()
                    if isinstance(cached_snapshot, bytes)
                    else cached_snapshot
                )
                payload = json.loads(cached_value)
                price = Decimal(str(payload["value_usd"]))
                source_value = payload["source"]
                retrieved_at = datetime.fromisoformat(payload["retrieved_at"])
                if retrieved_at.tzinfo is None:
                    raise ValueError("Cached price timestamp is missing a timezone")
                retrieved_at = retrieved_at.astimezone(UTC)
                age = now - retrieved_at
                if (
                    self._is_valid_price(price)
                    and isinstance(source_value, str)
                    and source_value == self._source_name()
                    and timedelta(0) <= age <= timedelta(seconds=max_age_seconds)
                ):
                    snapshot = VerifiedPrice(
                        value_usd=price,
                        source=source_value,
                        retrieved_at=retrieved_at,
                    )
                else:
                    snapshot = None
            except (
                ArithmeticError,
                KeyError,
                TypeError,
                UnicodeError,
                ValueError,
            ):
                snapshot = None
            if snapshot is not None:
                _VERIFIED_MEM[coingecko_id] = (now_monotonic, snapshot)
                return snapshot

        prices = await self._fetch([coingecko_id])
        price = prices.get(coingecko_id)
        if price is None or not self._is_valid_price(price):
            return None

        retrieved_at = datetime.now(UTC)
        snapshot = VerifiedPrice(
            value_usd=price,
            source=self._source_name(),
            retrieved_at=retrieved_at,
        )
        _VERIFIED_MEM[coingecko_id] = (time.monotonic(), snapshot)
        timestamp = str(retrieved_at.timestamp())
        try:
            await self.redis.setex(
                f"{_VERIFIED_CACHE_PREFIX}{coingecko_id}",
                _REDIS_TTL,
                json.dumps(
                    {
                        "value_usd": str(price),
                        "source": snapshot.source,
                        "retrieved_at": retrieved_at.isoformat(),
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            )
            await self.redis.setex(
                f"price:{coingecko_id}",
                _REDIS_TTL,
                str(price),
            )
            await self.redis.setex(
                f"price_ts:{coingecko_id}",
                _REDIS_TTL,
                timestamp,
            )
            await self.redis.setex(
                f"price_source:{coingecko_id}",
                _REDIS_TTL,
                snapshot.source,
            )
        except RedisError as exc:
            logger.warning(
                "price_cache_write_failed",
                error_type=type(exc).__name__,
            )
        return snapshot

    @staticmethod
    def _is_valid_price(value: Decimal) -> bool:
        return (
            value.is_finite()
            and Decimal("0.00000001") <= value <= Decimal("100000000")
        )

    def _source_name(self) -> str:
        parsed = urlsplit(self.settings.price_api_url)
        if parsed.hostname is None:
            return "configured_price_api"
        authority = parsed.hostname
        if parsed.port is not None:
            authority = f"{authority}:{parsed.port}"
        path = parsed.path.rstrip("/")
        return f"{parsed.scheme.lower()}://{authority}{path}"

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
                payload = response.json(parse_float=Decimal)
        except Exception as exc:
            logger.warning("price_fetch_failed", error=str(exc))
            return {}
        if not isinstance(payload, dict):
            logger.warning("price_response_invalid", response_type=type(payload).__name__)
            return {}
        result: dict[str, Decimal] = {}
        for cg_id in ids:
            item = payload.get(cg_id)
            if not isinstance(item, dict):
                continue
            usd = item.get("usd")
            if usd is not None:
                try:
                    value = Decimal(str(usd))
                except (InvalidOperation, TypeError, ValueError):
                    logger.warning("price_value_invalid", asset_id=cg_id)
                    continue
                if self._is_valid_price(value):
                    result[cg_id] = value
        return result
