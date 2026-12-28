from __future__ import annotations

import pytest

from app.core.config import Settings
from app.core.mainnet_asset_identity import (
    ETHEREUM_MAINNET_USDT_CONTRACT,
    SOLANA_MAINNET_USDT_DECIMALS,
    SOLANA_MAINNET_USDT_MINT,
)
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
    assert networks == {
        "ethereum",
        "bsc",
        "polygon",
        "arbitrum",
        "base",
        "tron_mainnet",
        "solana_mainnet",
    }
    assert all(route.operational_status == "disabled" for route in MAINNET_ASSET_REGISTRY)
    assert all(not route.production_ready for route in MAINNET_ASSET_REGISTRY)
    assert all(route.minimum_withdrawal_base_units is None for route in MAINNET_ASSET_REGISTRY)
    assert all(route.minimum_deposit_base_units is None for route in MAINNET_ASSET_REGISTRY)
    assert all(route.fee_policy is None for route in MAINNET_ASSET_REGISTRY)
    assert all(route.confirmation_threshold is None for route in MAINNET_ASSET_REGISTRY)

    token_routes = [route for route in MAINNET_ASSET_REGISTRY if route.kind == "token"]
    assert len(token_routes) == 12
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
    assert ethereum_tokens["USDT"].contract_or_mint == ETHEREUM_MAINNET_USDT_CONTRACT
    assert ethereum_tokens["USDC"].contract_or_mint == "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
    assert all(route.decimals == 6 for route in ethereum_tokens.values())
    assert {
        route.symbol: route.decimals
        for route in token_routes
        if route.network_key == "bsc"
    } == {"USDT": 18, "USDC": 18}
    assert {
        route.symbol: route.decimals
        for route in token_routes
        if route.network_key == "polygon"
    } == {"USDT": 6, "USDC": 6}
    assert {
        route.symbol: route.contract_or_mint
        for route in token_routes
        if route.network_key == "bsc"
    }["USDT"] == "0x55d398326f99059fF775485246999027B3197955"
    assert {
        route.symbol: route.contract_or_mint
        for route in token_routes
        if route.network_key == "polygon"
    } == {
        "USDT": "0xc2132D05D31c914a87C6611C10748AEb04B58e8F",
        "USDC": "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",
    }
    solana_tokens = {
        route.symbol: route
        for route in token_routes
        if route.network_key == "solana_mainnet"
    }
    assert set(solana_tokens) == {"USDT", "USDC"}
    assert solana_tokens["USDT"].contract_or_mint == SOLANA_MAINNET_USDT_MINT
    assert solana_tokens["USDT"].decimals == SOLANA_MAINNET_USDT_DECIMALS


def test_ethereum_token_contracts_are_explicit_and_never_auto_enabled() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ETHEREUM_MAINNET_USDT_CONTRACT=ETHEREUM_MAINNET_USDT_CONTRACT,
        ETHEREUM_MAINNET_USDC_CONTRACT="0x" + "22" * 20,
    )

    routes = {
        route.symbol: route
        for route in assets_for_network("ethereum", settings)
    }

    assert routes["USDT"].contract_or_mint == ETHEREUM_MAINNET_USDT_CONTRACT
    assert routes["USDC"].contract_or_mint == "0x" + "22" * 20
    assert all(route.operational_status == "disabled" for route in routes.values())
    assert all(not route.production_ready for route in routes.values())


def test_ethereum_usdt_route_identity_cannot_be_overridden_by_configuration() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ETHEREUM_MAINNET_USDT_CONTRACT="0x" + "11" * 20,
    )
    route = next(
        route
        for route in assets_for_network("ethereum", settings)
        if route.symbol == "USDT"
    )

    assert route.contract_or_mint == ETHEREUM_MAINNET_USDT_CONTRACT
    assert route.operational_status == "disabled"


def test_production_mainnet_rejects_an_unverified_ethereum_usdt_contract() -> None:
    with pytest.raises(ValueError, match="verified Tether contract"):
        Settings(
            _env_file=None,
            TELEGRAM_BOT_TOKEN="123456789:test",
            DEPLOYMENT_ENV="production",
            NETWORK_MODE="mainnet",
            ETHEREUM_MAINNET_USDT_CONTRACT="0x" + "11" * 20,
        )


def test_ethereum_usdt_contract_defaults_to_the_verified_tether_identity() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
    )

    assert settings.ethereum_mainnet_usdt_contract == ETHEREUM_MAINNET_USDT_CONTRACT


def test_ethereum_token_contract_configuration_rejects_non_addresses() -> None:
    with pytest.raises(ValueError, match="must be EVM addresses"):
        Settings(
            _env_file=None,
            TELEGRAM_BOT_TOKEN="123456789:test",
            ETHEREUM_MAINNET_USDT_CONTRACT="not-an-address",
        )


def test_bsc_and_polygon_contract_configuration_never_activates_token_routes() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        BSC_MAINNET_USDT_CONTRACT="0x" + "33" * 20,
        POLYGON_MAINNET_USDC_CONTRACT="0x" + "44" * 20,
    )

    bsc_usdt = next(
        route
        for route in assets_for_network("bsc", settings)
        if route.symbol == "USDT"
    )
    polygon_usdc = next(
        route
        for route in assets_for_network("polygon", settings)
        if route.symbol == "USDC"
    )

    assert bsc_usdt.contract_or_mint == "0x" + "33" * 20
    assert polygon_usdc.contract_or_mint == "0x" + "44" * 20
    assert not bsc_usdt.production_ready
    assert not polygon_usdc.production_ready


def test_bsc_token_contract_configuration_rejects_non_addresses() -> None:
    with pytest.raises(ValueError, match="must be EVM addresses"):
        Settings(
            _env_file=None,
            TELEGRAM_BOT_TOKEN="123456789:test",
            BSC_MAINNET_USDT_CONTRACT="not-an-address",
        )

def test_solana_spl_route_is_configured_but_never_auto_enabled() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        SOLANA_MAINNET_USDT_MINT=SOLANA_MAINNET_USDT_MINT,
        SOLANA_MAINNET_USDT_DECIMALS=SOLANA_MAINNET_USDT_DECIMALS,
    )
    route = next(
        route
        for route in assets_for_network("solana_mainnet", settings)
        if route.symbol == "USDT"
    )

    assert route.contract_or_mint == SOLANA_MAINNET_USDT_MINT
    assert route.decimals == SOLANA_MAINNET_USDT_DECIMALS
    assert route.operational_status == "disabled"
    assert not route.production_ready


def test_asset_lookup_does_not_expose_assets_for_an_unknown_network() -> None:
    assert assets_for_network("solana_mainnet")[0].symbol == "SOL"
    assert assets_for_network("unknown") == ()
