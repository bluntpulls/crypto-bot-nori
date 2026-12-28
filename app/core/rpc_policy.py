"""Strict testnet-only RPC endpoint policy."""

from __future__ import annotations

from types import MappingProxyType
from urllib.parse import urlsplit

TESTNET_RPC_ENDPOINTS = MappingProxyType(
    {
        "ethereum": "https://ethereum-sepolia-rpc.publicnode.com",
        "bsc": "https://bsc-testnet-rpc.publicnode.com",
        "polygon": "https://polygon-amoy-bor-rpc.publicnode.com",
        "arbitrum": "https://arbitrum-sepolia-rpc.publicnode.com",
        "base": "https://base-sepolia-rpc.publicnode.com",
        "solana": "https://api.devnet.solana.com",
        "tron_shasta": "https://api.shasta.trongrid.io",
    }
)
TESTNET_CHAIN_IDS = MappingProxyType(
    {
        "ethereum": 11155111,
        "bsc": 97,
        "polygon": 80002,
        "arbitrum": 421614,
        "base": 84532,
        "solana": 103,
        "tron_shasta": None,
    }
)


def assert_testnet_rpc_endpoint(network_key: str, endpoint: str) -> None:
    expected = TESTNET_RPC_ENDPOINTS.get(network_key)
    if expected is None:
        raise ValueError(f"RPC access is not allowed for network '{network_key}'")
    if not isinstance(endpoint, str):
        raise ValueError(f"RPC endpoint for {network_key} is not an approved testnet")

    parsed = urlsplit(endpoint.strip())
    normalized = parsed.geturl().rstrip("/") if parsed.path in ("", "/") else parsed.geturl()
    if (
        parsed.scheme.lower() != "https"
        or parsed.hostname is None
        or parsed.port is not None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or normalized.lower() != expected.lower()
    ):
        raise ValueError(f"RPC endpoint for {network_key} is not an approved testnet")
