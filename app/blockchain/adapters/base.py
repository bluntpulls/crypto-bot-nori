"""Blockchain adapter protocol and shared types."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol


@dataclass(frozen=True)
class FeeEstimate:
    gas_limit: int
    max_fee_per_gas_wei: int
    max_priority_fee_per_gas_wei: int
    estimated_fee_native: Decimal
    native_symbol: str


@dataclass(frozen=True)
class TxInfo:
    tx_hash: str
    status: str  # pending | success | failed
    block_number: int | None
    confirmations: int
    from_address: str | None
    to_address: str | None
    value_wei: int


@dataclass(frozen=True)
class BroadcastResult:
    tx_hash: str


class BlockchainAdapter(Protocol):
    network_key: str
    chain_id: int
    native_symbol: str

    def validate_address(self, address: str) -> str: ...

    async def get_balance(self, address: str) -> Decimal: ...

    async def get_token_balance(self, address: str, contract: str, decimals: int) -> Decimal: ...

    async def estimate_fee(
        self,
        *,
        from_address: str,
        to_address: str,
        value: Decimal,
        token_contract: str | None = None,
        token_decimals: int = 18,
    ) -> FeeEstimate: ...

    async def send_transaction(
        self,
        *,
        private_key: str,
        to_address: str,
        value: Decimal,
        token_contract: str | None = None,
        token_decimals: int = 18,
    ) -> BroadcastResult: ...

    async def get_transaction(self, tx_hash: str) -> TxInfo | None: ...

    async def get_transaction_status(self, tx_hash: str) -> str: ...

    async def get_latest_block(self) -> int: ...

    async def get_native_incoming(
        self, address: str, from_block: int, to_block: int
    ) -> list[dict]: ...

    async def get_token_transfers(
        self, address: str, contract: str, from_block: int, to_block: int
    ) -> list[dict]: ...
