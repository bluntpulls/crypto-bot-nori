from __future__ import annotations

from types import MappingProxyType
from typing import Final

EVM_MAINNET_NETWORKS: Final = MappingProxyType(
    {
        "ethereum_mainnet": ("ethereum", 1, "ETH"),
        "bsc_mainnet": ("bsc", 56, "BNB"),
        "polygon_mainnet": ("polygon", 137, "POL"),
        "arbitrum_mainnet": ("arbitrum", 42161, "ETH"),
        "base_mainnet": ("base", 8453, "ETH"),
    }
)

EVM_MAINNET_CHAIN_IDS: Final = MappingProxyType(
    {
        "ethereum": 1,
        "bsc": 56,
        "polygon": 137,
    }
)
SOLANA_MAINNET_GENESIS_HASH: Final = "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d"
SOLANA_MAINNET_NETWORK_KEY: Final = "solana_mainnet"
SOLANA_MAINNET_CHAIN_ID: Final = 101


def evm_mainnet_identity(network_key: str) -> tuple[str, int, str] | None:
    return EVM_MAINNET_NETWORKS.get(network_key)


def is_evm_mainnet_network(network: object) -> bool:
    identity = evm_mainnet_identity(getattr(network, "key", ""))
    return (
        identity is not None
        and getattr(network, "network_family", None) == "evm"
        and getattr(network, "chain_id", None) == identity[1]
        and getattr(network, "native_symbol", "").upper() == identity[2]
        and getattr(network, "is_testnet", True) is False
    )


def is_solana_mainnet_network(network: object) -> bool:
    return (
        getattr(network, "key", "") == SOLANA_MAINNET_NETWORK_KEY
        and getattr(network, "network_family", None) == "solana"
        and getattr(network, "chain_id", None) == SOLANA_MAINNET_CHAIN_ID
        and getattr(network, "native_symbol", "").upper() == "SOL"
        and getattr(network, "is_testnet", True) is False
    )
