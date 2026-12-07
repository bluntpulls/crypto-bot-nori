from __future__ import annotations

import pytest

from app.core.config import Settings
from app.core.tron_mainnet import (
    TRON_MAINNET_USDT_CONTRACT,
    TRON_MAINNET_USDT_DECIMALS,
)
from app.services.mainnet_asset_registry import (
    MAINNET_ASSET_REGISTRY,
    assets_for_network,
)


def test_mainnet_registry_contains_only_disabled_routes_without_invented_tokens() -> None:
    networks = {route.network_key for route in MAINNET_ASSET_REGISTRY}
    assert networks == {"ethereum", "bsc", "polygon", "tron_mainnet", "solana"}
    assert all(route.operational_status == "disabled" for route in MAINNET_ASSET_REGISTRY)
    assert all(not route.production_ready for route in MAINNET_ASSET_REGISTRY)
    assert all(route.minimum_withdrawal_base_units is None for route in MAINNET_ASSET_REGISTRY)
    assert all(route.minimum_deposit_base_units is None for route in MAINNET_ASSET_REGISTRY)
    assert all(route.fee_policy is None for route in MAINNET_ASSET_REGISTRY)
    assert all(route.confirmation_threshold is None for route in MAINNET_ASSET_REGISTRY)

    token_routes = [route for route in MAINNET_ASSET_REGISTRY if route.kind == "token"]
    assert len(token_routes) == 3
    tron_usdt = next(
        route for route in token_routes if route.network_key == "tron_mainnet"
    )
    assert tron_usdt.symbol == "USDT"
    assert tron_usdt.contract_or_mint == TRON_MAINNET_USDT_CONTRACT
    assert tron_usdt.decimals == TRON_MAINNET_USDT_DECIMALS
    ethereum_tokens = {
        route.symbol: route
        for route in token_routes
        if route.network_key == "ethereum"
    }
    assert set(ethereum_tokens) == {"USDT", "USDC"}
    assert all(route.contract_or_mint is None for route in ethereum_tokens.values())
    assert all(route.decimals == 6 for route in ethereum_tokens.values())


def test_ethereum_token_contracts_are_explicit_and_never_auto_enabled() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ETHEREUM_MAINNET_USDT_CONTRACT="0x" + "11" * 20,
        ETHEREUM_MAINNET_USDC_CONTRACT="0x" + "22" * 20,
    )

    routes = {
        route.symbol: route
        for route in assets_for_network("ethereum", settings)
    }

    assert routes["USDT"].contract_or_mint == "0x" + "11" * 20
    assert routes["USDC"].contract_or_mint == "0x" + "22" * 20
    assert all(route.operational_status == "disabled" for route in routes.values())
    assert all(not route.production_ready for route in routes.values())


def test_ethereum_token_contract_configuration_rejects_non_addresses() -> None:
    with pytest.raises(ValueError, match="must be EVM addresses"):
        Settings(
            _env_file=None,
            TELEGRAM_BOT_TOKEN="123456789:test",
            ETHEREUM_MAINNET_USDT_CONTRACT="not-an-address",
        )


def test_asset_lookup_does_not_expose_assets_for_an_unknown_network() -> None:
    assert assets_for_network("solana")[0].symbol == "SOL"
    assert assets_for_network("unknown") == ()
