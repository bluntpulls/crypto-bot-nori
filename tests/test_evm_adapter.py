from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from web3.exceptions import TransactionNotFound

from app.blockchain.adapters.evm import EvmAdapter


@pytest.mark.asyncio
async def test_evm_timestamp_lookup_uses_binary_search() -> None:
    adapter = EvmAdapter.__new__(EvmAdapter)
    timestamps = {block: 1_000 + block * 12 for block in range(101)}
    adapter.get_latest_block = AsyncMock(return_value=100)
    adapter._w3 = SimpleNamespace(eth=SimpleNamespace(get_block=MagicMock()))

    async def get_block(_func, block_number: int):
        return {"timestamp": timestamps[block_number]}

    adapter._run = AsyncMock(side_effect=get_block)

    assert await adapter.get_block_number_at_or_before(1_510) == 42
    assert adapter._run.await_count < 20


@pytest.mark.asyncio
async def test_evm_timestamp_lookup_handles_chain_bounds() -> None:
    adapter = EvmAdapter.__new__(EvmAdapter)
    adapter.get_latest_block = AsyncMock(return_value=10)
    adapter._w3 = SimpleNamespace(eth=SimpleNamespace(get_block=MagicMock()))

    async def get_block(_func, block_number: int):
        return {"timestamp": 1_000 + block_number * 12}

    adapter._run = AsyncMock(side_effect=get_block)

    assert await adapter.get_block_number_at_or_before(999) == 0
    assert await adapter.get_block_number_at_or_before(2_000) == 10


@pytest.mark.asyncio
async def test_evm_timestamp_lookup_rejects_invalid_timestamp() -> None:
    adapter = EvmAdapter.__new__(EvmAdapter)

    with pytest.raises(ValueError, match="timestamp"):
        await adapter.get_block_number_at_or_before(True)


@pytest.mark.asyncio
async def test_evm_get_transaction_distinguishes_not_found_from_rpc_failure() -> None:
    get_transaction = MagicMock()
    get_receipt = MagicMock()
    adapter = EvmAdapter.__new__(EvmAdapter)
    adapter._w3 = SimpleNamespace(
        eth=SimpleNamespace(
            get_transaction=get_transaction,
            get_transaction_receipt=get_receipt,
        )
    )
    adapter._run = AsyncMock(side_effect=TransactionNotFound("not found"))

    assert await adapter.get_transaction("0x" + "a" * 64) is None

    adapter._run = AsyncMock(side_effect=RuntimeError("RPC unavailable"))
    with pytest.raises(RuntimeError, match="RPC unavailable"):
        await adapter.get_transaction("0x" + "a" * 64)


@pytest.mark.asyncio
async def test_evm_get_transaction_treats_missing_receipt_as_pending_and_surfaces_rpc_error(
) -> None:
    tx_hash = "0x" + "a" * 64
    transaction = {
        "blockNumber": 5,
        "from": "0x" + "1" * 40,
        "to": "0x" + "2" * 40,
        "value": 10,
    }
    adapter = EvmAdapter.__new__(EvmAdapter)
    adapter._w3 = SimpleNamespace(
        eth=SimpleNamespace(
            get_transaction=MagicMock(),
            get_transaction_receipt=MagicMock(),
        )
    )
    adapter._run = AsyncMock(
        side_effect=[
            transaction,
            TransactionNotFound("receipt not found"),
        ]
    )
    adapter.get_latest_block = AsyncMock(return_value=7)

    result = await adapter.get_transaction(tx_hash)

    assert result is not None
    assert result.status == "pending"
    assert result.block_number == 5
    assert result.confirmations == 3

    adapter._run = AsyncMock(
        side_effect=[transaction, RuntimeError("RPC unavailable")]
    )
    with pytest.raises(RuntimeError, match="RPC unavailable"):
        await adapter.get_transaction(tx_hash)


@pytest.mark.asyncio
async def test_evm_fee_estimate_uses_eip1559_when_base_fee_is_available() -> None:
    adapter = EvmAdapter.__new__(EvmAdapter)
    adapter.native_symbol = "ETH"
    adapter._w3 = SimpleNamespace(
        eth=SimpleNamespace(
            get_block=MagicMock(),
            max_priority_fee=MagicMock(),
            estimate_gas=MagicMock(),
        )
    )
    adapter._run = AsyncMock(side_effect=[{"baseFeePerGas": 100}, 5, 21_000])

    estimate = await adapter.estimate_fee(
        from_address="0x" + "1" * 40,
        to_address="0x" + "2" * 40,
        value=Decimal("0.1"),
    )

    assert estimate.fee_model == "eip1559"
    assert estimate.max_fee_per_gas_wei == 205
    assert estimate.max_priority_fee_per_gas_wei == 5
    assert EvmAdapter._transaction_fee_fields(estimate) == {
        "maxFeePerGas": 205,
        "maxPriorityFeePerGas": 5,
        "type": 2,
    }


@pytest.mark.asyncio
async def test_evm_fee_estimate_uses_legacy_gas_price_without_base_fee() -> None:
    adapter = EvmAdapter.__new__(EvmAdapter)
    adapter.native_symbol = "BNB"
    adapter._w3 = SimpleNamespace(
        eth=SimpleNamespace(
            get_block=MagicMock(),
            gas_price=MagicMock(),
            max_priority_fee=MagicMock(),
            estimate_gas=MagicMock(),
        )
    )
    adapter._run = AsyncMock(side_effect=[{}, 50, 21_000])

    estimate = await adapter.estimate_fee(
        from_address="0x" + "1" * 40,
        to_address="0x" + "2" * 40,
        value=Decimal("0.1"),
    )

    assert estimate.fee_model == "legacy"
    assert estimate.max_fee_per_gas_wei == 50
    assert estimate.max_priority_fee_per_gas_wei == 0
    assert EvmAdapter._transaction_fee_fields(estimate) == {"gasPrice": 50}
    adapter._w3.eth.max_priority_fee.assert_not_called()
