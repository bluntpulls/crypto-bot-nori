from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import base58
import pytest

from app.blockchain.adapters.base import TxInfo
from app.blockchain.adapters.solana import SolanaAdapter
from app.database.enums import TxDirection, TxStatus
from app.database.models import Transaction
from app.services.watcher_service import WatcherService


@pytest.mark.asyncio
async def test_missing_solana_transaction_is_reported_as_pending() -> None:
    adapter = SolanaAdapter("https://api.devnet.solana.com")
    adapter._verify_cluster = AsyncMock()
    adapter._rpc = AsyncMock(return_value=None)

    transaction = await adapter.get_transaction("signature")

    assert transaction is not None
    assert transaction.status == "pending"
    assert transaction.block_number is None
    assert transaction.network_fee is None


@pytest.mark.asyncio
async def test_solana_transaction_exposes_rpc_reported_network_fee() -> None:
    adapter = SolanaAdapter("https://api.devnet.solana.com")
    adapter._verify_cluster = AsyncMock()
    adapter._rpc = AsyncMock(
        return_value={"meta": {"err": None, "fee": 5000}, "slot": 10}
    )

    transaction = await adapter.get_transaction("signature")

    assert transaction is not None
    assert transaction.status == "success"
    assert transaction.network_fee == Decimal("0.000005")
    assert transaction.finalized is True
    assert adapter._rpc.await_args.args[1][-1]["commitment"] == "finalized"


@pytest.mark.asyncio
async def test_incomplete_solana_transaction_metadata_is_not_success() -> None:
    adapter = SolanaAdapter("https://api.devnet.solana.com")
    adapter._verify_cluster = AsyncMock()
    adapter._rpc = AsyncMock(return_value={"meta": None, "slot": 10})

    with pytest.raises(RuntimeError, match="metadata is incomplete"):
        await adapter.get_transaction("signature")


@pytest.mark.asyncio
async def test_solana_signature_scan_paginates_and_honors_slot_range() -> None:
    adapter = SolanaAdapter("https://api.devnet.solana.com")
    first_page = [
        {"signature": f"sig-{index}", "slot": 400 - index // 5}
        for index in range(1000)
    ]
    second_page = [
        {"signature": "sig-boundary", "slot": 150},
        {"signature": "sig-too-old", "slot": 149},
    ]
    adapter._rpc = AsyncMock(side_effect=[first_page, second_page])

    signatures = await adapter._signatures_in_slot_range(
        "address",
        from_slot=150,
        to_slot=400,
    )

    assert len(signatures) == 1001
    assert all(item["slot"] >= 150 for item in signatures)
    calls = adapter._rpc.await_args_list
    assert calls[0].args[1] == ["address", {"limit": 1000}]
    assert calls[1].args[1] == [
        "address",
        {"limit": 1000, "before": "sig-999"},
    ]


@pytest.mark.asyncio
async def test_solana_native_deposits_preserve_each_transfer_instruction() -> None:
    adapter = SolanaAdapter("https://api.devnet.solana.com")
    owner = base58.b58encode(bytes(range(32))).decode()
    adapter._verify_cluster = AsyncMock()
    adapter._signatures_in_slot_range = AsyncMock(
        return_value=[{"signature": "sig", "slot": 500}]
    )
    adapter._rpc = AsyncMock(
        return_value={
            "slot": 500,
            "meta": {
                "err": None,
                "preBalances": [1_000, 0],
                "postBalances": [900, 0],
                "innerInstructions": [
                    {
                        "index": 0,
                        "instructions": [
                            {
                                "program": "system",
                                "parsed": {
                                    "type": "transfer",
                                    "info": {
                                        "source": "sender-3",
                                        "destination": owner,
                                        "lamports": 5,
                                    },
                                },
                            }
                        ],
                    }
                ],
            },
            "transaction": {
                "message": {
                    "instructions": [
                        {
                            "program": "system",
                            "parsed": {
                                "type": "transfer",
                                "info": {
                                    "source": "sender-1",
                                    "destination": owner,
                                    "lamports": 100,
                                },
                            },
                        },
                        {
                            "program": "system",
                            "parsed": {
                                "type": "transfer",
                                "info": {
                                    "source": owner,
                                    "destination": "recipient",
                                    "lamports": 200,
                                },
                            },
                        },
                        {
                            "program": "system",
                            "parsed": {
                                "type": "transfer",
                                "info": {
                                    "source": "sender-2",
                                    "destination": owner,
                                    "lamports": 20,
                                },
                            },
                        },
                    ]
                }
            },
        }
    )

    events = await adapter.get_native_incoming(owner, 490, 500)

    assert [
        (event["event_index"], event["from"], event["value_wei"])
        for event in events
    ] == [
        (0, "sender-1", 100),
        (1, "sender-3", 5),
        (3, "sender-2", 20),
    ]


@pytest.mark.asyncio
async def test_solana_block_hash_is_normalized_to_schema_compatible_hex() -> None:
    adapter = SolanaAdapter("https://api.devnet.solana.com")
    adapter._verify_cluster = AsyncMock()
    canonical_hash = base58.b58encode(bytes(range(32))).decode()
    adapter._rpc = AsyncMock(return_value={"blockhash": canonical_hash})

    block_hash = await adapter.get_block_hash(123)

    assert block_hash == bytes(range(32)).hex()
    assert adapter._rpc.await_args.args == (
        "getBlock",
        [
            123,
            {
                "commitment": "confirmed",
                "transactionDetails": "none",
                "rewards": False,
            },
        ],
    )


@pytest.mark.asyncio
async def test_solana_watcher_persists_canonical_block_hash_for_deposit() -> None:
    network = SimpleNamespace(
        id=1,
        key="solana",
        network_family="solana",
        chain_id=103,
        native_symbol="SOL",
        is_testnet=True,
        is_active=True,
        confirmations=2,
    )
    token = SimpleNamespace(id=7, decimals=9)
    address = SimpleNamespace(
        id=2,
        network_id=1,
        address="wallet-address",
        network=network,
        wallet=SimpleNamespace(id=3, user_id=4),
        last_scanned_block=100,
    )
    canonical_hash = "ab" * 32
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[token, None]),
        scalars=AsyncMock(return_value=[]),
        add=MagicMock(),
        flush=AsyncMock(),
    )
    adapter = SimpleNamespace(
        get_latest_block=AsyncMock(return_value=101),
        get_native_incoming=AsyncMock(
            return_value=[
                {
                    "tx_hash": "signature",
                    "block_number": 101,
                    "event_index": -1,
                    "from": "sender",
                    "to": "wallet-address",
                    "value_wei": 1_000_000_000,
                }
            ]
        ),
        get_block_hash=AsyncMock(return_value=canonical_hash),
        validate_address=lambda value: value,
    )
    watcher = WatcherService.__new__(WatcherService)
    watcher.adapters = MagicMock()
    watcher.adapters.get.return_value = adapter

    await watcher._scan_address(session, address)

    adapter.get_block_hash.assert_awaited_once_with(101)
    deposit_transaction = next(
        value
        for value in (call.args[0] for call in session.add.call_args_list)
        if isinstance(value, Transaction)
    )
    assert deposit_transaction.direction == TxDirection.DEPOSIT
    assert deposit_transaction.block_hash == canonical_hash


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("finalized", "confirmations", "expected_status"),
    [
        (False, 100, TxStatus.CONFIRMING),
        (True, 1, TxStatus.CONFIRMED),
    ],
)
async def test_solana_watcher_uses_finality_not_slot_distance(
    finalized: bool,
    confirmations: int,
    expected_status: TxStatus,
) -> None:
    network = SimpleNamespace(
        id=1,
        key="solana",
        network_family="solana",
        chain_id=103,
        native_symbol="SOL",
        confirmations=32,
    )
    transaction = SimpleNamespace(
        tx_hash="signature",
        tx_expiration_ms=None,
        network_id=network.id,
        transfer_quote_id=None,
        direction=TxDirection.DEPOSIT,
        status=TxStatus.CONFIRMING,
        confirmations=0,
        block_number=None,
        block_hash=None,
        fee_amount=None,
        network_fee_is_actual=False,
        network_fee_usd=None,
    )
    info = TxInfo(
        tx_hash="signature",
        status="success",
        block_number=123,
        confirmations=confirmations,
        from_address=None,
        to_address=None,
        value_wei=0,
        finalized=finalized,
    )
    adapter = SimpleNamespace(get_transaction=AsyncMock(return_value=info))
    session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[transaction], []]),
        get=AsyncMock(return_value=network),
    )
    watcher = WatcherService.__new__(WatcherService)
    watcher.adapters = MagicMock()
    watcher.adapters.get.return_value = adapter

    await watcher._update_pending(session)

    assert transaction.status == expected_status
