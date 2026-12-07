from __future__ import annotations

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
    assert len(token_routes) == 1
    assert token_routes[0].network_key == "tron_mainnet"
    assert token_routes[0].contract_or_mint == TRON_MAINNET_USDT_CONTRACT
    assert token_routes[0].decimals == TRON_MAINNET_USDT_DECIMALS


def test_asset_lookup_does_not_expose_assets_for_an_unknown_network() -> None:
    assert assets_for_network("solana")[0].symbol == "SOL"
    assert assets_for_network("unknown") == ()
