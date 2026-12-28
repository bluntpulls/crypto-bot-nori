"""Factory that builds chain adapters from DB network rows + settings RPC URLs."""

from __future__ import annotations

from typing import Any

from app.blockchain.adapters.ethereum_mainnet_withdrawal import (
    EthereumMainnetWithdrawalAdapter,
)
from app.blockchain.adapters.evm import (
    ArbitrumAdapter,
    BaseAdapter,
    BscAdapter,
    EthereumAdapter,
    EvmAdapter,
    PolygonAdapter,
)
from app.blockchain.adapters.solana import SolanaAdapter
from app.blockchain.adapters.solana_mainnet import SolanaMainnetAdapter
from app.blockchain.adapters.tron import TronAdapter
from app.blockchain.adapters.tron_mainnet_wallet import TronMainnetWalletAdapter
from app.core.config import Settings
from app.core.mainnet_networks import (
    SOLANA_MAINNET_CHAIN_ID,
    evm_mainnet_identity,
)
from app.core.rpc_policy import TESTNET_CHAIN_IDS
from app.core.tron_mainnet import TRON_MAINNET_NETWORK_KEY

_EVM_TYPES: dict[str, type[EvmAdapter]] = {
    "ethereum": EthereumAdapter,
    "bsc": BscAdapter,
    "polygon": PolygonAdapter,
    "arbitrum": ArbitrumAdapter,
    "base": BaseAdapter,
}


def build_adapter(
    network_key: str,
    chain_id: int | None,
    native_symbol: str,
    settings: Settings,
) -> Any:
    mainnet_identity = evm_mainnet_identity(network_key)
    if mainnet_identity is not None:
        rpc_network_key, expected_chain_id, expected_native_symbol = mainnet_identity
        if (
            chain_id != expected_chain_id
            or native_symbol.upper() != expected_native_symbol
        ):
            raise ValueError(f"Invalid {network_key} chain identity")
        return EthereumMainnetWithdrawalAdapter(
            settings,
            network_key=rpc_network_key,
        )
    if network_key == TRON_MAINNET_NETWORK_KEY:
        if chain_id is not None or native_symbol.upper() != "TRX":
            raise ValueError("Invalid TRON Mainnet network identity")
        if settings.is_testnet:
            raise ValueError("TRON Mainnet adapter requires Mainnet mode")
        return TronMainnetWalletAdapter.from_settings(settings)
    if network_key == "solana_mainnet" and chain_id == SOLANA_MAINNET_CHAIN_ID:
        if native_symbol.upper() != "SOL":
            raise ValueError("Invalid Solana Mainnet network identity")
        if settings.is_testnet:
            raise ValueError("Solana Mainnet adapter requires Mainnet mode")
        return SolanaMainnetAdapter(settings)
    if network_key not in TESTNET_CHAIN_IDS or TESTNET_CHAIN_IDS[network_key] != chain_id:
        raise ValueError(f"Invalid testnet chain identity for '{network_key}'")
    rpc = settings.rpc_for(network_key)
    if network_key == "solana":
        if chain_id is None:
            raise ValueError("Solana requires a numeric chain ID")
        return SolanaAdapter(
            rpc_url=rpc,
            chain_id=chain_id,
            native_symbol=native_symbol,
            expected_testnet=settings.is_testnet,
        )
    if network_key == "tron_shasta":
        if chain_id is not None or native_symbol.upper() != "TRX":
            raise ValueError("Invalid TRON Shasta network identity")
        return TronAdapter(
            rpc_url=rpc,
            max_fee_sun=settings.tron_max_fee_sun,
        )
    cls = _EVM_TYPES.get(network_key)
    if cls is None:
        raise ValueError(f"No adapter registered for network '{network_key}'")
    if chain_id is None:
        raise ValueError(f"Network '{network_key}' requires a numeric chain ID")
    return cls(rpc_url=rpc, chain_id=chain_id, native_symbol=native_symbol)


class AdapterRegistry:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._cache: dict[str, Any] = {}

    def get(self, network_key: str, chain_id: int | None, native_symbol: str) -> Any:
        if network_key in {"tron_shasta", TRON_MAINNET_NETWORK_KEY}:
            if chain_id is not None or native_symbol.upper() != "TRX":
                raise ValueError(f"Invalid {network_key} network identity")
            if network_key == TRON_MAINNET_NETWORK_KEY and self.settings.is_testnet:
                raise ValueError("TRON Mainnet adapter requires Mainnet mode")
        elif chain_id is None:
            raise ValueError(f"Network '{network_key}' does not have a numeric chain ID")
        if chain_id is None:
            cached = self._cache.get(network_key)
            if cached is not None:
                return cached
            adapter = build_adapter(network_key, chain_id, native_symbol, self.settings)
            self._cache[network_key] = adapter
            return adapter
        cached = self._cache.get(network_key)
        if cached and getattr(cached, "chain_id", None) == chain_id:
            return cached
        adapter = build_adapter(network_key, chain_id, native_symbol, self.settings)
        self._cache[network_key] = adapter
        return adapter
