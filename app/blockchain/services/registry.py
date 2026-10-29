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
from app.blockchain.adapters.solana import SolanaAdapter
from app.core.config import Settings

_EVM_TYPES: dict[str, type[EvmAdapter]] = {
    "ethereum": EthereumAdapter,
    "bsc": BscAdapter,
    "polygon": PolygonAdapter,
    "arbitrum": ArbitrumAdapter,
    "base": BaseAdapter,
}


def build_adapter(network_key: str, chain_id: int, native_symbol: str, settings: Settings) -> Any:
    rpc = settings.rpc_for(network_key)
    if network_key == "solana":
        return SolanaAdapter(rpc_url=rpc, chain_id=chain_id, native_symbol=native_symbol)
    cls = _EVM_TYPES.get(network_key)
    if cls is None:
        raise ValueError(f"No adapter registered for network '{network_key}'")
    return cls(rpc_url=rpc, chain_id=chain_id, native_symbol=native_symbol)


class AdapterRegistry:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._cache: dict[str, Any] = {}

    def get(self, network_key: str, chain_id: int, native_symbol: str) -> Any:
        cached = self._cache.get(network_key)
        if cached and getattr(cached, "chain_id", None) == chain_id:
            return cached
        adapter = build_adapter(network_key, chain_id, native_symbol, self.settings)
        self._cache[network_key] = adapter
        return adapter
