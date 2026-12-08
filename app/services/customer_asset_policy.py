from __future__ import annotations

from app.core.config import Settings
from app.core.mainnet_networks import (
    evm_mainnet_identity,
    is_evm_mainnet_network,
    is_solana_mainnet_network,
)
from app.core.tron_mainnet import (
    TRON_MAINNET_NETWORK_KEY,
    is_tron_mainnet_network,
)
from app.database.enums import AssetKind
from app.database.models import SupportedNetwork, SupportedToken
from app.services.mainnet_asset_registry import (
    asset_route_for,
    asset_route_identity_matches,
    asset_route_matches,
)


def is_supported_customer_usdt(
    network: SupportedNetwork,
    token: SupportedToken,
    settings: Settings,
) -> bool:
    if not is_customer_usdt_identity(network, token, settings):
        return False
    if network.is_testnet:
        return True

    registry_key = _mainnet_registry_key(network)
    if registry_key is None:
        return False
    return asset_route_matches(
        asset_route_for(registry_key, "USDT", settings),
        kind=token.kind,
        contract_address=token.contract_address,
        decimals=token.decimals,
    )


def is_customer_usdt_identity(
    network: SupportedNetwork,
    token: SupportedToken,
    settings: Settings,
) -> bool:
    if (
        not network.is_active
        or network.is_testnet != settings.is_testnet
        or token.network_id != network.id
        or not token.is_active
        or token.symbol.upper() != "USDT"
        or not 0 < token.decimals <= 18
    ):
        return False

    expected_kind = {
        "evm": AssetKind.ERC20,
        "tron": AssetKind.TRC20,
        "solana": AssetKind.SPL,
    }.get(network.network_family)
    if expected_kind != token.kind or not token.contract_address:
        return False

    if network.is_testnet:
        if network.network_family == "tron":
            return network.key == "tron_shasta"
        return network.network_family == "evm"

    registry_key = _mainnet_registry_key(network)
    if registry_key is None:
        return False

    return asset_route_identity_matches(
        asset_route_for(registry_key, "USDT", settings),
        kind=token.kind,
        contract_address=token.contract_address,
        decimals=token.decimals,
    )


def _mainnet_registry_key(network: SupportedNetwork) -> str | None:
    if network.network_family == "evm" and is_evm_mainnet_network(network):
        identity = evm_mainnet_identity(network.key)
        return identity[0] if identity is not None else None
    if network.network_family == "tron" and is_tron_mainnet_network(network):
        return TRON_MAINNET_NETWORK_KEY
    if network.network_family == "solana" and is_solana_mainnet_network(network):
        return network.key
    return None
