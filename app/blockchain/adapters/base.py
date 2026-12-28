"""Blockchain adapter protocol and shared types."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, Protocol

from app.core.config import Settings


@dataclass(frozen=True)
class FeeEstimate:
    gas_limit: int
    max_fee_per_gas_wei: int
    max_priority_fee_per_gas_wei: int
    estimated_fee_native: Decimal
    native_symbol: str
    fee_model: Literal["eip1559", "legacy"] | None = None
    estimated_fee_sun: int | None = None
    bandwidth_required: int | None = None
    bandwidth_available: int | None = None
    energy_required: int | None = None
    energy_available: int | None = None
    base_fee_lamports: int | None = None
    priority_fee_lamports: int | None = None
    rent_reserve_lamports: int | None = None
    compute_unit_limit: int | None = None
    compute_unit_price_micro_lamports: int | None = None


@dataclass(frozen=True)
class TxInfo:
    tx_hash: str
    status: str  # pending | success | failed | expired
    block_number: int | None
    confirmations: int
    from_address: str | None
    to_address: str | None
    value_wei: int
    network_fee: Decimal | None = None
    block_hash: str | None = None
    finalized: bool = False


@dataclass(frozen=True)
class BroadcastResult:
    tx_hash: str


class BlockchainAdapter(Protocol):
    network_key: str
    chain_id: int | None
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
        maximum_fee_native: Decimal | None = None,
        on_signed: Callable[[str, int | None], Awaitable[None]] | None = None,
        execution_settings: Settings | None = None,
    ) -> BroadcastResult: ...

    async def get_transaction(self, tx_hash: str) -> TxInfo | None: ...

    async def get_transaction_status(self, tx_hash: str) -> str: ...

    async def get_latest_block(self) -> int: ...

    async def get_block_hash(self, block_number: int) -> str: ...

    async def get_native_incoming(
        self, address: str, from_block: int, to_block: int
    ) -> list[dict]: ...

    async def get_token_transfers(
        self, address: str, contract: str, from_block: int, to_block: int
    ) -> list[dict]: ...
