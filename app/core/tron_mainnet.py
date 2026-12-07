from __future__ import annotations

from app.services.tron_wallet import validate_tron_address

TRON_MAINNET_NETWORK_KEY = "tron_mainnet"
TRON_MAINNET_USDT_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
TRON_MAINNET_USDT_DECIMALS = 6
TRON_MAINNET_TRX_DECIMALS = 6
TRON_MAINNET_NATIVE_CONTRACT_MARKER = "native"
TRON_MAINNET_NATIVE_EVENT_MARKER = "native-transfer"


class TronMainnetIdentityError(ValueError):
    """Raised when a TRON Mainnet token identity does not match the allowlist."""


def validate_mainnet_usdt_asset_identity(
    *,
    network_key: str,
    network_family: str,
    chain_id: int | None,
    is_testnet: bool,
    token_symbol: str,
    token_kind: str,
    token_contract_address: str,
    token_decimals: int,
) -> None:
    if (
        network_key != TRON_MAINNET_NETWORK_KEY
        or network_family != "tron"
        or chain_id is not None
        or is_testnet
    ):
        raise TronMainnetIdentityError("Expected the configured TRON Mainnet network")
    if (
        token_symbol != "USDT"
        or token_kind != "trc20"
        or token_contract_address != TRON_MAINNET_USDT_CONTRACT
    ):
        raise TronMainnetIdentityError("Token contract is not the configured Mainnet USDT")
    if token_decimals != TRON_MAINNET_USDT_DECIMALS:
        raise TronMainnetIdentityError("Token decimals do not match configured Mainnet USDT")
    try:
        validate_tron_address(token_contract_address)
    except ValueError as exc:
        raise TronMainnetIdentityError(
            "Configured token contract is not a valid TRON address"
        ) from exc


def validate_mainnet_usdt_identity(
    *,
    network_key: str,
    network_family: str,
    chain_id: int | None,
    is_testnet: bool,
    network_active: bool,
    token_symbol: str,
    token_kind: str,
    token_contract_address: str,
    token_decimals: int,
    token_active: bool,
) -> None:
    validate_mainnet_usdt_asset_identity(
        network_key=network_key,
        network_family=network_family,
        chain_id=chain_id,
        is_testnet=is_testnet,
        token_symbol=token_symbol,
        token_kind=token_kind,
        token_contract_address=token_contract_address,
        token_decimals=token_decimals,
    )
    if network_active or token_active:
        raise TronMainnetIdentityError("TRON Mainnet execution and monitoring remain disabled")


def validate_mainnet_trx_identity(
    *,
    network_key: str,
    network_family: str,
    chain_id: int | None,
    is_testnet: bool,
    network_active: bool,
    token_symbol: str,
    token_kind: str,
    token_contract_address: str | None,
    token_decimals: int,
    token_active: bool,
) -> None:
    validate_mainnet_trx_asset_identity(
        network_key=network_key,
        network_family=network_family,
        chain_id=chain_id,
        is_testnet=is_testnet,
        token_symbol=token_symbol,
        token_kind=token_kind,
        token_contract_address=token_contract_address,
        token_decimals=token_decimals,
    )
    if network_active or token_active:
        raise TronMainnetIdentityError("TRON Mainnet execution and monitoring remain disabled")


def validate_mainnet_trx_asset_identity(
    *,
    network_key: str,
    network_family: str,
    chain_id: int | None,
    is_testnet: bool,
    token_symbol: str,
    token_kind: str,
    token_contract_address: str | None,
    token_decimals: int,
) -> None:
    if (
        network_key != TRON_MAINNET_NETWORK_KEY
        or network_family != "tron"
        or chain_id is not None
        or is_testnet
    ):
        raise TronMainnetIdentityError("Expected the configured TRON Mainnet network")
    if (
        token_symbol != "TRX"
        or token_kind != "native"
        or token_contract_address is not None
        or token_decimals != TRON_MAINNET_TRX_DECIMALS
    ):
        raise TronMainnetIdentityError("Token identity is not native TRX")


def is_tron_mainnet_network(network: object) -> bool:
    return (
        getattr(network, "key", None) == TRON_MAINNET_NETWORK_KEY
        and getattr(network, "network_family", None) == "tron"
        and getattr(network, "chain_id", None) is None
        and getattr(network, "native_symbol", "").upper() == "TRX"
        and getattr(network, "is_testnet", True) is False
    )
