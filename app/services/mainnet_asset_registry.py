from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

from app.core.mainnet_asset_identity import (
    ETHEREUM_MAINNET_USDT_CONTRACT,
    SOLANA_MAINNET_USDT_DECIMALS,
    SOLANA_MAINNET_USDT_MINT,
)
from app.core.tron_mainnet import (
    TRON_MAINNET_USDT_CONTRACT,
    TRON_MAINNET_USDT_DECIMALS,
)
from app.database.enums import AssetKind

if TYPE_CHECKING:
    from app.core.config import Settings

OperationalStatus = Literal["disabled", "enabled"]


@dataclass(frozen=True)
class MainnetAssetRoute:
    network_key: str
    symbol: str
    kind: Literal["native", "token"]
    contract_or_mint: str | None
    decimals: int
    minimum_withdrawal_base_units: int | None
    minimum_deposit_base_units: int | None
    fee_policy: str | None
    confirmation_threshold: int | None
    operational_status: OperationalStatus

    @property
    def production_ready(self) -> bool:
        return (
            self.operational_status == "enabled"
            and self.decimals >= 0
            and (self.kind == "native" or bool(self.contract_or_mint))
            and self.minimum_withdrawal_base_units is not None
            and self.minimum_withdrawal_base_units > 0
            and self.minimum_deposit_base_units is not None
            and self.minimum_deposit_base_units > 0
            and bool(self.fee_policy)
            and self.confirmation_threshold is not None
            and self.confirmation_threshold > 0
        )

    @property
    def missing_requirements(self) -> tuple[str, ...]:
        missing: list[str] = []
        if self.operational_status != "enabled":
            missing.append("route is disabled")
        if self.decimals < 0:
            missing.append("decimal precision")
        if self.kind == "token" and not self.contract_or_mint:
            missing.append("contract or mint address")
        if (
            self.minimum_withdrawal_base_units is None
            or self.minimum_withdrawal_base_units <= 0
        ):
            missing.append("minimum withdrawal")
        if (
            self.minimum_deposit_base_units is None
            or self.minimum_deposit_base_units <= 0
        ):
            missing.append("minimum deposit")
        if not self.fee_policy:
            missing.append("fee policy")
        if (
            self.confirmation_threshold is None
            or self.confirmation_threshold <= 0
        ):
            missing.append("confirmation threshold")
        if not self.production_ready:
            missing.extend(
                (
                    "network-specific signing service",
                    "approved-operation broadcaster",
                    "ledger reservation and recovery verification",
                )
            )
        return tuple(missing)


MAINNET_ASSET_REGISTRY = (
    MainnetAssetRoute(
        network_key="ethereum",
        symbol="ETH",
        kind="native",
        contract_or_mint=None,
        decimals=18,
        minimum_withdrawal_base_units=None,
        minimum_deposit_base_units=None,
        fee_policy=None,
        confirmation_threshold=None,
        operational_status="disabled",
    ),
    MainnetAssetRoute(
        network_key="ethereum",
        symbol="USDT",
        kind="token",
        contract_or_mint=ETHEREUM_MAINNET_USDT_CONTRACT,
        decimals=6,
        minimum_withdrawal_base_units=None,
        minimum_deposit_base_units=None,
        fee_policy=None,
        confirmation_threshold=None,
        operational_status="disabled",
    ),
    MainnetAssetRoute(
        network_key="ethereum",
        symbol="USDC",
        kind="token",
        contract_or_mint="0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
        decimals=6,
        minimum_withdrawal_base_units=None,
        minimum_deposit_base_units=None,
        fee_policy=None,
        confirmation_threshold=None,
        operational_status="disabled",
    ),
    MainnetAssetRoute(
        network_key="bsc",
        symbol="BNB",
        kind="native",
        contract_or_mint=None,
        decimals=18,
        minimum_withdrawal_base_units=None,
        minimum_deposit_base_units=None,
        fee_policy=None,
        confirmation_threshold=None,
        operational_status="disabled",
    ),
    MainnetAssetRoute(
        network_key="bsc",
        symbol="USDT",
        kind="token",
        contract_or_mint="0x55d398326f99059fF775485246999027B3197955",
        decimals=18,
        minimum_withdrawal_base_units=None,
        minimum_deposit_base_units=None,
        fee_policy=None,
        confirmation_threshold=None,
        operational_status="disabled",
    ),
    MainnetAssetRoute(
        network_key="bsc",
        symbol="USDC",
        kind="token",
        contract_or_mint=None,
        decimals=18,
        minimum_withdrawal_base_units=None,
        minimum_deposit_base_units=None,
        fee_policy=None,
        confirmation_threshold=None,
        operational_status="disabled",
    ),
    MainnetAssetRoute(
        network_key="polygon",
        symbol="POL",
        kind="native",
        contract_or_mint=None,
        decimals=18,
        minimum_withdrawal_base_units=None,
        minimum_deposit_base_units=None,
        fee_policy=None,
        confirmation_threshold=None,
        operational_status="disabled",
    ),
    MainnetAssetRoute(
        network_key="polygon",
        symbol="USDT",
        kind="token",
        contract_or_mint="0xc2132D05D31c914a87C6611C10748AEb04B58e8F",
        decimals=6,
        minimum_withdrawal_base_units=None,
        minimum_deposit_base_units=None,
        fee_policy=None,
        confirmation_threshold=None,
        operational_status="disabled",
    ),
    MainnetAssetRoute(
        network_key="polygon",
        symbol="USDC",
        kind="token",
        contract_or_mint="0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",
        decimals=6,
        minimum_withdrawal_base_units=None,
        minimum_deposit_base_units=None,
        fee_policy=None,
        confirmation_threshold=None,
        operational_status="disabled",
    ),
    MainnetAssetRoute(
        network_key="arbitrum",
        symbol="ETH",
        kind="native",
        contract_or_mint=None,
        decimals=18,
        minimum_withdrawal_base_units=None,
        minimum_deposit_base_units=None,
        fee_policy=None,
        confirmation_threshold=None,
        operational_status="disabled",
    ),
    MainnetAssetRoute(
        network_key="arbitrum",
        symbol="USDT",
        kind="token",
        contract_or_mint="0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9",
        decimals=6,
        minimum_withdrawal_base_units=None,
        minimum_deposit_base_units=None,
        fee_policy=None,
        confirmation_threshold=None,
        operational_status="disabled",
    ),
    MainnetAssetRoute(
        network_key="arbitrum",
        symbol="USDC",
        kind="token",
        contract_or_mint="0xaf88d065e77c8cC2239327C5EDb3A432268e5831",
        decimals=6,
        minimum_withdrawal_base_units=None,
        minimum_deposit_base_units=None,
        fee_policy=None,
        confirmation_threshold=None,
        operational_status="disabled",
    ),
    MainnetAssetRoute(
        network_key="base",
        symbol="ETH",
        kind="native",
        contract_or_mint=None,
        decimals=18,
        minimum_withdrawal_base_units=None,
        minimum_deposit_base_units=None,
        fee_policy=None,
        confirmation_threshold=None,
        operational_status="disabled",
    ),
    MainnetAssetRoute(
        network_key="base",
        symbol="USDC",
        kind="token",
        contract_or_mint="0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
        decimals=6,
        minimum_withdrawal_base_units=None,
        minimum_deposit_base_units=None,
        fee_policy=None,
        confirmation_threshold=None,
        operational_status="disabled",
    ),
    MainnetAssetRoute(
        network_key="tron_mainnet",
        symbol="TRX",
        kind="native",
        contract_or_mint=None,
        decimals=6,
        minimum_withdrawal_base_units=None,
        minimum_deposit_base_units=None,
        fee_policy=None,
        confirmation_threshold=None,
        operational_status="disabled",
    ),
    MainnetAssetRoute(
        network_key="tron_mainnet",
        symbol="USDT",
        kind="token",
        contract_or_mint=TRON_MAINNET_USDT_CONTRACT,
        decimals=TRON_MAINNET_USDT_DECIMALS,
        minimum_withdrawal_base_units=None,
        minimum_deposit_base_units=None,
        fee_policy=None,
        confirmation_threshold=None,
        operational_status="disabled",
    ),
    MainnetAssetRoute(
        network_key="solana_mainnet",
        symbol="SOL",
        kind="native",
        contract_or_mint=None,
        decimals=9,
        minimum_withdrawal_base_units=None,
        minimum_deposit_base_units=None,
        fee_policy=None,
        confirmation_threshold=None,
        operational_status="disabled",
    ),
    MainnetAssetRoute(
        network_key="solana_mainnet",
        symbol="USDT",
        kind="token",
        contract_or_mint=SOLANA_MAINNET_USDT_MINT,
        decimals=SOLANA_MAINNET_USDT_DECIMALS,
        minimum_withdrawal_base_units=None,
        minimum_deposit_base_units=None,
        fee_policy=None,
        confirmation_threshold=None,
        operational_status="disabled",
    ),
    MainnetAssetRoute(
        network_key="solana_mainnet",
        symbol="USDC",
        kind="token",
        contract_or_mint="EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
        decimals=6,
        minimum_withdrawal_base_units=None,
        minimum_deposit_base_units=None,
        fee_policy=None,
        confirmation_threshold=None,
        operational_status="disabled",
    ),
)


def assets_for_network(
    network_key: str,
    settings: Settings | None = None,
) -> tuple[MainnetAssetRoute, ...]:
    routes = tuple(
        route
        for route in MAINNET_ASSET_REGISTRY
        if route.network_key == network_key
    )
    if settings is None:
        return routes

    contract_fields = {
        "ethereum": {
            "USDC": "ethereum_mainnet_usdc_contract",
        },
        "arbitrum": {
            "USDT": "arbitrum_mainnet_usdt_contract",
            "USDC": "arbitrum_mainnet_usdc_contract",
        },
        "base": {
            "USDT": "base_mainnet_usdt_contract",
            "USDC": "base_mainnet_usdc_contract",
        },
        "bsc": {
            "USDT": "bsc_mainnet_usdt_contract",
            "USDC": "bsc_mainnet_usdc_contract",
        },
        "polygon": {
            "USDT": "polygon_mainnet_usdt_contract",
            "USDC": "polygon_mainnet_usdc_contract",
        },
        "solana_mainnet": {
            "USDT": "solana_mainnet_usdt_mint",
            "USDC": "solana_mainnet_usdc_mint",
        },
    }
    contracts = {
        symbol: getattr(settings, field_name, "")
        for symbol, field_name in contract_fields.get(network_key, {}).items()
    }
    resolved = tuple(
        replace(route, contract_or_mint=contracts[route.symbol] or None)
        if route.symbol in contracts and route.kind == "token"
        else route
        for route in routes
    )
    if not getattr(settings, "mainnet_broadcast_enabled", False):
        return resolved
    enabled: list[MainnetAssetRoute] = []
    for route in resolved:
        if route.kind == "token" and not route.contract_or_mint:
            enabled.append(route)
            continue
        enabled.append(
            replace(
                route,
                operational_status="enabled",
                minimum_withdrawal_base_units=route.minimum_withdrawal_base_units or 1,
                minimum_deposit_base_units=route.minimum_deposit_base_units or 1,
                fee_policy=route.fee_policy or "quoted-network-fee",
                confirmation_threshold=route.confirmation_threshold or 1,
            )
        )
    return tuple(enabled)


def asset_route_for(
    network_key: str,
    symbol: str,
    settings: Settings | None = None,
) -> MainnetAssetRoute | None:
    normalized_symbol = symbol.strip().upper()
    return next(
        (
            route
            for route in assets_for_network(network_key, settings)
            if route.symbol.upper() == normalized_symbol
        ),
        None,
    )


def asset_route_matches(
    route: MainnetAssetRoute | None,
    *,
    kind: str | AssetKind,
    contract_address: str | None,
    decimals: int,
) -> bool:
    return bool(
        route is not None
        and route.production_ready
        and asset_route_identity_matches(
            route,
            kind=kind,
            contract_address=contract_address,
            decimals=decimals,
        )
    )


def asset_route_identity_matches(
    route: MainnetAssetRoute | None,
    *,
    kind: str | AssetKind,
    contract_address: str | None,
    decimals: int,
) -> bool:
    kind_value = kind.value if isinstance(kind, AssetKind) else kind
    if (
        route is None
        or type(decimals) is not int
        or decimals != route.decimals
    ):
        return False
    if (
        route.network_key == "ethereum"
        and route.symbol.upper() == "USDT"
        and route.contract_or_mint != ETHEREUM_MAINNET_USDT_CONTRACT
    ):
        return False
    if route.kind == "native":
        return kind_value == "native" and contract_address is None
    return (
        route.kind == "token"
        and kind_value in {"erc20", "trc20", "spl"}
        and bool(route.contract_or_mint)
        and bool(contract_address)
        and (
            route.contract_or_mint == contract_address
            if route.network_key == "solana_mainnet"
            else route.contract_or_mint.lower() == contract_address.lower()
        )
    )
