"""Factory that builds chain adapters from DB network rows + settings RPC URLs."""

from __future__ import annotations

from typing import Any

from app.blockchain.adapters.evm import (
    ArbitrumAdapter,
    BaseAdapter,
    BscAdapter,
    EthereumAdapter,
    EvmAdapter,
    PolygonAdapter,
)
from app.blockchain.adapters.ethereum_mainnet_withdrawal import (
    EthereumMainnetWithdrawalAdapter,
)
from app.blockchain.adapters.solana import SolanaAdapter
from app.blockchain.adapters.tron import TronAdapter
from app.core.config import Settings
from app.core.rpc_policy import TESTNET_CHAIN_IDS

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
    if network_key == "ethereum_mainnet":
        if chain_id != 1 or native_symbol.upper() != "ETH":
            raise ValueError("Invalid Ethereum Mainnet chain identity")
        return EthereumMainnetWithdrawalAdapter(settings)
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
        if network_key == "tron_shasta":
            if chain_id is not None or native_symbol.upper() != "TRX":
                raise ValueError("Invalid TRON Shasta network identity")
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
