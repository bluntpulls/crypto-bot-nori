from __future__ import annotations

from types import MappingProxyType
from typing import Final

EVM_MAINNET_CHAIN_IDS: Final = MappingProxyType(
    {
        "ethereum": 1,
        "bsc": 56,
        "polygon": 137,
    }
)
SOLANA_MAINNET_GENESIS_HASH: Final = "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
