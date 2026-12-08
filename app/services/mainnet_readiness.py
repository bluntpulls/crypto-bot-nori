from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Literal

from app.blockchain.adapters.mainnet_readonly_rpc import (
    EVM_MAINNET_CHAIN_IDS,
    SOLANA_MAINNET_GENESIS_HASH,
    MainnetRpcHealth,
)
from app.core import financial_execution
from app.core.config import Settings
from app.services.mainnet_asset_registry import (
    MainnetAssetRoute,
    assets_for_network,
)

RpcStatus = Literal[
    "unconfigured",
    "not_checked",
    "healthy",
    "degraded",
    "unavailable",
]


@dataclass(frozen=True)
class MainnetAssetReadiness:
    symbol: str
    kind: str
    contract_or_mint_configured: bool
    decimals: int
    minimum_withdrawal_configured: bool
    minimum_deposit_configured: bool
    fee_policy_configured: bool
    confirmation_threshold_configured: bool
    operational_status: str
    production_ready: bool
    blockers: tuple[str, ...]


@dataclass(frozen=True)
class MainnetNetworkReadiness:
    network_key: str
    expected_identity: str
    rpc_configuration_valid: bool
    configured_rpc_provider_count: int
    rpc_status: RpcStatus
    rpc_identity_verified: bool | None
    signing_transport_available: bool
    broadcaster_available: bool
    confirmation_accounting_recovery_verified: bool
    assets: tuple[MainnetAssetReadiness, ...]
    production_ready: bool
    execution_permitted: bool
    blockers: tuple[str, ...]


@dataclass(frozen=True)
class MainnetReadinessReport:
    execution_enabled: bool
    networks: tuple[MainnetNetworkReadiness, ...]

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def build_mainnet_readiness_report(
    settings: Settings,
    *,
    rpc_health: Mapping[str, MainnetRpcHealth] | None = None,
) -> MainnetReadinessReport:
    health_by_network = rpc_health or {}
    networks = tuple(
        _network_readiness(settings, network_key, health_by_network)
        for network_key in (
            "ethereum",
            "bsc",
            "polygon",
            "tron_mainnet",
            "solana_mainnet",
        )
    )
    return MainnetReadinessReport(
        execution_enabled=financial_execution.FINANCIAL_EXECUTION_ENABLED,
        networks=networks,
    )


def _network_readiness(
    settings: Settings,
    network_key: str,
    rpc_health: Mapping[str, MainnetRpcHealth],
) -> MainnetNetworkReadiness:
    provider_count, configuration_valid = _configured_provider_count(
        settings,
        network_key,
    )
    rpc_network_key = "solana" if network_key == "solana_mainnet" else network_key
    observed_health = rpc_health.get(network_key) or rpc_health.get(rpc_network_key)
    if not configuration_valid or provider_count == 0:
        rpc_status: RpcStatus = "unconfigured"
        identity_verified: bool | None = None
    elif observed_health is None:
        rpc_status = "not_checked"
        identity_verified = None
    elif observed_health.network_key != rpc_network_key:
        rpc_status = "unavailable"
        identity_verified = False
    else:
        identity_verified = observed_health.available
        if not observed_health.available:
            rpc_status = "unavailable"
        elif (
            observed_health.healthy
            and len(observed_health.providers) == provider_count
        ):
            rpc_status = "healthy"
        else:
            rpc_status = "degraded"

    asset_reports = tuple(
        _asset_readiness(route)
        for route in assets_for_network(network_key, settings)
    )
    blockers = [
        "Mainnet signing transport is unavailable",
        "Mainnet broadcaster is unavailable",
        "confirmation, ledger settlement, and restart recovery are not verified",
        "financial execution is disabled",
    ]
    if not configuration_valid:
        blockers.append("Mainnet RPC provider configuration is invalid")
    elif provider_count == 0:
        blockers.append("no Mainnet RPC provider is configured")
    elif rpc_status != "healthy":
        blockers.append("Mainnet RPC provider health is not fully verified")
    if any(not asset.production_ready for asset in asset_reports):
        blockers.append("one or more Mainnet asset routes are disabled or incomplete")

    execution_enabled = financial_execution.FINANCIAL_EXECUTION_ENABLED
    production_ready = (
        rpc_status == "healthy"
        and bool(asset_reports)
        and all(asset.production_ready for asset in asset_reports)
        and execution_enabled
    )
    return MainnetNetworkReadiness(
        network_key=network_key,
        expected_identity=_expected_identity(network_key),
        rpc_configuration_valid=configuration_valid,
        configured_rpc_provider_count=provider_count,
        rpc_status=rpc_status,
        rpc_identity_verified=identity_verified,
        signing_transport_available=False,
        broadcaster_available=False,
        confirmation_accounting_recovery_verified=False,
        assets=asset_reports,
        production_ready=production_ready,
        execution_permitted=production_ready and execution_enabled,
        blockers=tuple(blockers),
    )


def _configured_provider_count(
    settings: Settings,
    network_key: str,
) -> tuple[int, bool]:
    if network_key == "tron_mainnet":
        primary = bool(settings.tron_mainnet_rpc_url.strip())
        secondary = bool(settings.tron_mainnet_secondary_rpc_url.strip())
        return sum(
            bool(endpoint.strip())
            for endpoint in (
                settings.tron_mainnet_rpc_url,
                settings.tron_mainnet_secondary_rpc_url,
            )
        ), not secondary or primary
    try:
        rpc_network_key = "solana" if network_key == "solana_mainnet" else network_key
        return len(settings.mainnet_rpc_urls_for(rpc_network_key)), True
    except ValueError:
        return 0, False


def _expected_identity(network_key: str) -> str:
    if network_key in {"solana", "solana_mainnet"}:
        return f"genesis_hash:{SOLANA_MAINNET_GENESIS_HASH}"
    if network_key == "tron_mainnet":
        return "network_key:tron_mainnet"
    return f"chain_id:{EVM_MAINNET_CHAIN_IDS[network_key]}"


def _asset_readiness(route: MainnetAssetRoute) -> MainnetAssetReadiness:
    return MainnetAssetReadiness(
        symbol=route.symbol,
        kind=route.kind,
        contract_or_mint_configured=(
            route.kind == "native" or bool(route.contract_or_mint)
        ),
        decimals=route.decimals,
        minimum_withdrawal_configured=(
            route.minimum_withdrawal_base_units is not None
            and route.minimum_withdrawal_base_units > 0
        ),
        minimum_deposit_configured=(
            route.minimum_deposit_base_units is not None
            and route.minimum_deposit_base_units > 0
        ),
        fee_policy_configured=bool(route.fee_policy),
        confirmation_threshold_configured=(
            route.confirmation_threshold is not None
            and route.confirmation_threshold > 0
        ),
        operational_status=route.operational_status,
        production_ready=route.production_ready,
        blockers=route.missing_requirements,
    )
