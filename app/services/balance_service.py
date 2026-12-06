"""On-chain balance aggregation with in-memory soft TTL + Redis cache."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping, Sequence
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


def accounting_balance_total_usd(
    balances: Sequence[tuple[str, str, Decimal]],
    coingecko_ids: Mapping[tuple[str, str], str],
    prices: Mapping[str, Decimal],
) -> Decimal:
    total = Decimal("0")
    for network_key, symbol, amount in balances:
        coingecko_id = coingecko_ids.get((network_key, symbol.upper()))
        if coingecko_id is not None and coingecko_id in prices:
            total += amount * prices[coingecko_id]
    return total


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
            if wallet.network_id is not None and network.id != wallet.network_id:
                continue
            address = address_by_network.get(network.id)
            if not address:
                continue
            for token in network.tokens:
                if token.is_active and (
                    wallet.asset_token_id is None
                    or token.id == wallet.asset_token_id
                ):
                    jobs.append((network, token, address))

        fetched = await asyncio.gather(
            *(self._amount(network, token, address) for network, token, address in jobs)
        )
        lines: list[BalanceLine] = []
        cg_ids: list[str] = []
        for (network, token, _), amount in zip(jobs, fetched, strict=True):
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

    async def get_wallet_accounting_balances(
        self,
        wallet_id: int,
        *,
        catalog: Sequence[SupportedNetwork] | None = None,
    ) -> tuple[list[tuple[str, str, Decimal]], Decimal]:
        from app.services.financial_ledger_service import FinancialLedgerService

        balances = await FinancialLedgerService(
            self.session
        ).wallet_account_balances(wallet_id)
        if catalog is not None:
            networks = list(catalog)
        else:
            networks = await self.networks.list_active(self.settings.is_testnet)
        coingecko_ids = {
            (network.key, token.symbol.upper()): token.coingecko_id
            for network in networks
            for token in network.tokens
            if token.is_active and token.coingecko_id
        }
        price_ids = sorted(
            {
                coingecko_ids[(network_key, symbol.upper())]
                for network_key, symbol, _ in balances
                if (network_key, symbol.upper()) in coingecko_ids
            }
        )
        price_map = await self.prices.get_usd_prices(price_ids)
        return (
            balances,
            accounting_balance_total_usd(balances, coingecko_ids, price_map),
        )

    async def _amount(
        self,
        network: SupportedNetwork,
        token: SupportedToken,
        address: str,
    ) -> Decimal:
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
        if token.kind == AssetKind.NATIVE:
            amount = await adapter.get_balance(address)
        elif token.contract_address:
            amount = await adapter.get_token_balance(
                address, token.contract_address, token.decimals
            )
        else:
            raise ValueError("Token contract is not configured for this network")
        _MEM[cache_key] = (now, amount)
        ttl = max(120, int(self.settings.balance_cache_ttl_seconds))
        try:
            await self.redis.setex(cache_key, ttl, str(amount))
        except Exception:
            pass
        return amount
