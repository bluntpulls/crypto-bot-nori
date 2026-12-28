from __future__ import annotations

from app.blockchain.adapters.mainnet_readonly_rpc import (
    MainnetRpcHealth,
    MainnetRpcProviderHealth,
)
from app.core.config import Settings
from app.services.mainnet_readiness import build_mainnet_readiness_report


def test_readiness_report_covers_all_networks_without_exposing_provider_urls() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ETHEREUM_MAINNET_RPC_URL="https://primary.example/private-key",
        ETHEREUM_MAINNET_SECONDARY_RPC_URL="https://secondary.example/private-key",
    )

    report = build_mainnet_readiness_report(settings)
    networks = {network.network_key: network for network in report.networks}

    assert set(networks) == {
        "ethereum",
        "bsc",
        "polygon",
        "tron_mainnet",
        "solana_mainnet",
    }
    assert not report.execution_enabled
    assert networks["ethereum"].configured_rpc_provider_count == 2
    assert networks["ethereum"].rpc_status == "not_checked"
    assert networks["bsc"].rpc_status == "unconfigured"
    assert all(not network.production_ready for network in report.networks)
    assert all(not network.execution_permitted for network in report.networks)
    assert all(
        not asset.production_ready
        for network in report.networks
        for asset in network.assets
    )
    assert "private-key" not in repr(report.as_dict())


def test_partial_rpc_health_is_reported_but_does_not_make_routes_ready() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ETHEREUM_MAINNET_RPC_URL="https://primary.example/rpc",
        ETHEREUM_MAINNET_SECONDARY_RPC_URL="https://secondary.example/rpc",
    )
    health = MainnetRpcHealth(
        network_key="ethereum",
        providers=(
            MainnetRpcProviderHealth(
                provider_id="primary",
                healthy=True,
                chain_identity="1",
                head=100,
                error_category=None,
            ),
        ),
    )

    report = build_mainnet_readiness_report(
        settings,
        rpc_health={"ethereum": health},
    )
    ethereum = next(
        network for network in report.networks if network.network_key == "ethereum"
    )

    assert ethereum.rpc_status == "degraded"
    assert ethereum.rpc_identity_verified
    assert not ethereum.production_ready
    assert not ethereum.execution_permitted


def test_secondary_without_primary_is_reported_as_invalid_configuration() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        BSC_MAINNET_SECONDARY_RPC_URL="https://secondary.example/rpc",
    )

    report = build_mainnet_readiness_report(settings)
    bsc = next(network for network in report.networks if network.network_key == "bsc")

    assert not bsc.rpc_configuration_valid
    assert bsc.configured_rpc_provider_count == 0
    assert "Mainnet RPC provider configuration is invalid" in bsc.blockers


def test_solana_mainnet_readiness_uses_solana_rpc_identity_without_enabling_execution() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="mainnet",
        SOLANA_MAINNET_RPC_URL="https://solana-primary.example/rpc",
    )
    health = MainnetRpcHealth(
        network_key="solana",
        providers=(
            MainnetRpcProviderHealth(
                provider_id="primary",
                healthy=True,
                chain_identity="5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d",
                head=100,
                error_category=None,
            ),
        ),
    )

    report = build_mainnet_readiness_report(
        settings,
        rpc_health={"solana": health},
    )
    solana = next(
        network
        for network in report.networks
        if network.network_key == "solana_mainnet"
    )

    assert solana.rpc_status == "healthy"
    assert solana.rpc_identity_verified
    assert not report.execution_enabled
    assert not solana.production_ready
    assert not solana.execution_permitted
