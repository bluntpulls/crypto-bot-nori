"""On-chain balance aggregation with in-memory soft TTL + Redis cache."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.blockchain.adapters.ethereum_mainnet import EthereumMainnetProvider
from app.blockchain.services.registry import AdapterRegistry
from app.core.config import Settings
from app.core.mainnet_networks import EVM_MAINNET_CHAIN_IDS
from app.core.rpc_policy import TESTNET_CHAIN_IDS
from app.database.enums import AssetKind
from app.database.models import SupportedNetwork, SupportedToken, Wallet
from app.database.repositories import NetworkRepository
from app.services.mainnet_asset_registry import (
    MainnetAssetRoute,
    assets_for_network,
)
from app.services.price_service import PriceService

# Soft in-process TTL — skip Solana/EVM RPC on button taps and /start.
_MEM: dict[str, tuple[float, Decimal]] = {}
_SOFT_TTL = 90.0


class EthereumMainnetBalanceProvider(Protocol):
    async def get_asset_balance(
        self,
        address: str,
        asset: MainnetAssetRoute,
    ) -> int: ...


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
        ethereum_mainnet_provider: EthereumMainnetBalanceProvider | None = None,
    ) -> None:
        self.session = session
        self.settings = settings
        self.adapters = adapters
        self.prices = prices
        self.redis = redis
        self.networks = NetworkRepository(session)
        self.ethereum_mainnet_provider = ethereum_mainnet_provider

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

        mainnet_lines = await self._ethereum_mainnet_lines(wallet)
        lines.extend(mainnet_lines)
        mainnet_price_ids = {
            "ETH": "ethereum",
            "USDT": "tether",
            "USDC": "usd-coin",
        }
        cg_ids.extend(
            mainnet_price_ids[line.symbol]
            for line in mainnet_lines
            if line.symbol in mainnet_price_ids
        )
        price_map = await self.prices.get_usd_prices(cg_ids)
        token_cg = {}
        for network in networks:
            for token in network.tokens:
                if token.coingecko_id:
                    token_cg[(network.key, token.symbol)] = token.coingecko_id
        token_cg.update(
            {
                ("ethereum_mainnet", "ETH"): "ethereum",
                ("ethereum_mainnet", "USDT"): "tether",
                ("ethereum_mainnet", "USDC"): "usd-coin",
            }
        )
        for line in lines:
            cg = token_cg.get((line.network_key, line.symbol))
            if cg and cg in price_map:
                line.usd = (line.amount * price_map[cg]).quantize(Decimal("0.01"))
        return lines

    async def _ethereum_mainnet_lines(self, wallet: Wallet) -> list[BalanceLine]:
        if self.ethereum_mainnet_provider is None:
            rpc_setting = getattr(self.settings, "ethereum_mainnet_rpc_url", None)
            if rpc_setting is None:
                return []
            get_secret_value = getattr(rpc_setting, "get_secret_value", None)
            if not callable(get_secret_value):
                raise TypeError("Ethereum Mainnet RPC setting must be a SecretStr")
            if not get_secret_value().strip():
                return []
            self.ethereum_mainnet_provider = EthereumMainnetProvider.from_settings(
                self.settings
            )

        addresses = [
            address
            for address in wallet.addresses
            if wallet.network_id is None or address.network_id == wallet.network_id
        ]
        if not addresses:
            return []
        network_ids = {address.network_id for address in addresses}
        network_rows = await self.session.scalars(
            select(SupportedNetwork).where(SupportedNetwork.id.in_(network_ids))
        )
        network_by_id = {network.id: network for network in network_rows}
        eligible_addresses = []
        for address in addresses:
            network = network_by_id.get(address.network_id)
            if (
                network is None
                or network.key not in {"ethereum", "ethereum_mainnet"}
                or network.network_family != "evm"
            ):
                continue
            if network.key == "ethereum_mainnet":
                if (
                    network.is_testnet
                    or network.chain_id != EVM_MAINNET_CHAIN_IDS["ethereum"]
                ):
                    continue
            elif network.is_testnet:
                if network.chain_id != TESTNET_CHAIN_IDS["ethereum"]:
                    continue
            elif network.chain_id != EVM_MAINNET_CHAIN_IDS["ethereum"]:
                continue
            eligible_addresses.append(address)
        if not eligible_addresses:
            return []

        routes = assets_for_network("ethereum", self.settings)
        selected_token = None
        if wallet.asset_token_id is not None:
            selected_token = await self.session.get(
                SupportedToken,
                wallet.asset_token_id,
            )
            if selected_token is None:
                raise LookupError("Wallet references a missing Ethereum asset")
            routes = tuple(
                route
                for route in routes
                if route.symbol.upper() == selected_token.symbol.upper()
            )
            if not routes:
                raise ValueError("Wallet asset is not registered for Ethereum Mainnet")

        lines: list[BalanceLine] = []
        for address in eligible_addresses:
            network = network_by_id[address.network_id]
            for route in routes:
                if route.kind == "token" and not route.contract_or_mint:
                    continue
                if selected_token is not None:
                    if (
                        selected_token.network_id != network.id
                        or selected_token.symbol.upper() != route.symbol.upper()
                        or selected_token.decimals != route.decimals
                        or (
                            selected_token.kind == AssetKind.NATIVE
                        ) != (route.kind == "native")
                    ):
                        raise ValueError(
                            "Wallet asset identity does not match Ethereum Mainnet registry"
                        )
                    if (
                        not network.is_testnet
                        and selected_token.contract_address != route.contract_or_mint
                    ):
                        raise ValueError(
                            "Database token contract differs from Ethereum Mainnet configuration"
                        )
                amount = await self._ethereum_mainnet_amount(
                    self.ethereum_mainnet_provider,
                    address.address,
                    route,
                )
                lines.append(
                    BalanceLine(
                        network_key="ethereum_mainnet",
                        network_name="Ethereum Mainnet",
                        symbol=route.symbol,
                        amount=amount,
                        usd=None,
                        token_id=None,
                        contract=route.contract_or_mint,
                        decimals=route.decimals,
                    )
                )
        return lines

    async def _ethereum_mainnet_amount(
        self,
        provider: EthereumMainnetBalanceProvider,
        address: str,
        asset: MainnetAssetRoute,
    ) -> Decimal:
        asset_identity = asset.contract_or_mint or "native"
        cache_key = (
            f"bal:ethereum_mainnet:{address}:{asset.symbol}:{asset_identity.lower()}"
        )
        now = time.monotonic()
        hit = _MEM.get(cache_key)
        if hit is not None and now - hit[0] < _SOFT_TTL:
            return hit[1]
        try:
            cached = await self.redis.get(cache_key)
        except RedisError:
            cached = None
        if cached is not None:
            amount = Decimal(
                cached.decode() if isinstance(cached, bytes) else cached
            )
            if not amount.is_finite() or amount < 0:
                raise ValueError("Ethereum Mainnet balance cache contains invalid data")
            _MEM[cache_key] = (now, amount)
            return amount
        base_units = await provider.get_asset_balance(address, asset)
        if type(base_units) is not int or base_units < 0:
            raise ValueError("Ethereum Mainnet provider returned an invalid balance")
        amount = Decimal(base_units).scaleb(-asset.decimals)
        _MEM[cache_key] = (now, amount)
        ttl = max(120, int(self.settings.balance_cache_ttl_seconds))
        try:
            await self.redis.setex(cache_key, ttl, str(amount))
        except RedisError:
            pass
        return amount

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
