"""On-chain balance aggregation with in-memory soft TTL + Redis cache."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from decimal import Decimal

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.blockchain.services.registry import AdapterRegistry
from app.core.config import Settings
from app.database.enums import AssetKind
from app.database.models import SupportedNetwork, SupportedToken, Wallet
from app.database.repositories import NetworkRepository
from app.services.price_service import PriceService

# Soft in-process TTL — skip Solana/EVM RPC on button taps and /start.
_MEM: dict[str, tuple[float, Decimal]] = {}
_SOFT_TTL = 90.0


@dataclass
class BalanceLine:
    network_key: str
    network_name: str
    symbol: str
    amount: Decimal
    usd: Decimal | None
    token_id: int | None
    contract: str | None
    decimals: int


class BalanceService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        adapters: AdapterRegistry,
        prices: PriceService,
        redis: Redis,
    ) -> None:
        self.session = session
        self.settings = settings
        self.adapters = adapters
        self.prices = prices
        self.redis = redis
        self.networks = NetworkRepository(session)

    async def get_wallet_balances(self, wallet: Wallet) -> list[BalanceLine]:
        networks = await self.networks.list_active(self.settings.is_testnet)
        address_by_network = {addr.network_id: addr.address for addr in wallet.addresses}
        jobs: list[tuple[SupportedNetwork, SupportedToken, str]] = []
        for network in networks:
            address = address_by_network.get(network.id)
            if not address:
                continue
            for token in network.tokens:
                if token.is_active:
                    jobs.append((network, token, address))

        fetched = await asyncio.gather(
            *(self._amount(network, token, address) for network, token, address in jobs)
        )
        lines: list[BalanceLine] = []
        cg_ids: list[str] = []
        for (network, token, _address), amount in zip(jobs, fetched, strict=True):
            if token.coingecko_id:
                cg_ids.append(token.coingecko_id)
            lines.append(
                BalanceLine(
                    network_key=network.key,
                    network_name=network.name,
                    symbol=token.symbol,
                    amount=amount,
                    usd=None,
                    token_id=token.id,
                    contract=token.contract_address,
                    decimals=token.decimals,
                )
            )

        price_map = await self.prices.get_usd_prices(cg_ids)
        token_cg = {}
        for network in networks:
            for token in network.tokens:
                if token.coingecko_id:
                    token_cg[(network.key, token.symbol)] = token.coingecko_id
        for line in lines:
            cg = token_cg.get((line.network_key, line.symbol))
            if cg and cg in price_map:
                line.usd = (line.amount * price_map[cg]).quantize(Decimal("0.01"))
        return lines

    async def _amount(self, network: SupportedNetwork, token: SupportedToken, address: str) -> Decimal:
        cache_key = f"bal:{network.key}:{address}:{token.symbol}"
        now = time.monotonic()
        hit = _MEM.get(cache_key)
        if hit is not None and (now - hit[0]) < _SOFT_TTL:
            return hit[1]
        try:
            cached = await self.redis.get(cache_key)
        except Exception:
            cached = None
        if cached is not None:
            amount = Decimal(cached.decode() if isinstance(cached, bytes) else cached)
            _MEM[cache_key] = (now, amount)
            return amount
        adapter = self.adapters.get(network.key, network.chain_id, network.native_symbol)
        try:
            if token.kind == AssetKind.NATIVE:
                amount = await adapter.get_balance(address)
            elif token.contract_address:
                amount = await adapter.get_token_balance(
                    address, token.contract_address, token.decimals
                )
            else:
                amount = Decimal("0")
        except Exception:
            amount = Decimal("0")
        _MEM[cache_key] = (now, amount)
        ttl = max(120, int(self.settings.balance_cache_ttl_seconds))
        try:
            await self.redis.setex(cache_key, ttl, str(amount))
        except Exception:
            pass
        return amount
