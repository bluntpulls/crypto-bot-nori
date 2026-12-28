from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import base58
import httpx
import pytest
from solders.hash import Hash

from app.blockchain.adapters.mainnet_readonly_rpc import (
    MainnetReadOnlyRpcPool,
    MainnetRpcError,
)
from app.blockchain.adapters.solana import TOKEN_PROGRAM
from app.blockchain.adapters.solana_mainnet import (
    SYSTEM_PROGRAM_ID,
    SolanaMainnetAdapter,
)
from app.blockchain.services.registry import AdapterRegistry
from app.core import financial_execution
from app.core.config import Settings
from app.core.financial_execution import FinancialExecutionDisabledError


def _address(seed: int) -> str:
    return base58.b58encode(bytes([seed]) * 32).decode()


def _signature(seed: int) -> str:
    return base58.b58encode(bytes([seed]) * 64).decode()


def _adapter() -> SolanaMainnetAdapter:
    adapter = SolanaMainnetAdapter(
        SimpleNamespace(is_testnet=False),
        rpc_pool=AsyncMock(),
    )
    adapter._verify_cluster = AsyncMock()
    return adapter


@pytest.mark.asyncio
async def test_solana_mainnet_rejects_broadcast_unconditionally() -> None:
    adapter = _adapter()

    with pytest.raises(FinancialExecutionDisabledError):
        await adapter.send_transaction(private_key="not-used")


def test_solana_mainnet_broadcast_fails_closed_if_global_guard_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = _adapter()
    monkeypatch.setattr(
        financial_execution,
        "assert_financial_execution_allowed",
        lambda _: None,
    )
    pending = adapter.send_transaction(private_key="not-used")

    with pytest.raises(FinancialExecutionDisabledError):
        pending.send(None)


def test_solana_mainnet_fee_blockhash_uses_finalized_commitment() -> None:
    adapter = _adapter()
    blockhash = Hash.from_bytes(bytes([7]) * 32)
    adapter._rpc = AsyncMock(return_value={"value": {"blockhash": str(blockhash)}})
    pending = adapter._latest_blockhash()

    with pytest.raises(StopIteration) as result:
        pending.send(None)

    assert result.value.value == blockhash
    adapter._rpc.assert_awaited_once_with(
        "getLatestBlockhash",
        [{"commitment": "finalized"}],
    )


def test_solana_mainnet_fee_estimate_uses_rpc_message_fee() -> None:
    adapter = _adapter()
    blockhash = Hash.from_bytes(bytes([8]) * 32)

    async def rpc_result(method: str, params: list[object]) -> object:
        del params
        if method == "getLatestBlockhash":
            return {"value": {"blockhash": str(blockhash)}}
        if method == "getRecentPrioritizationFees":
            return []
        if method == "getFeeForMessage":
            return {"value": 5000}
        raise AssertionError(f"Unexpected RPC method: {method}")

    adapter._rpc = AsyncMock(side_effect=rpc_result)
    pending = adapter.estimate_fee(
        from_address=_address(1),
        to_address=_address(2),
        value=Decimal("1"),
    )

    with pytest.raises(StopIteration) as result:
        pending.send(None)

    assert result.value.value.estimated_fee_native == Decimal(5000).scaleb(-9)
    assert result.value.value.base_fee_lamports == 5000
    assert result.value.value.priority_fee_lamports == 0
    assert result.value.value.rent_reserve_lamports == 0
    assert adapter._rpc.await_args_list[0].args == (
        "getLatestBlockhash",
        [{"commitment": "finalized"}],
    )
    assert adapter._rpc.await_args_list[1].args[0] == "getRecentPrioritizationFees"
    assert adapter._rpc.await_args_list[2].args[0] == "getFeeForMessage"


def test_spl_fee_estimate_tracks_priority_and_separates_new_ata_rent() -> None:
    adapter = _adapter()
    blockhash = Hash.from_bytes(bytes([9]) * 32)
    mint = _address(3)
    adapter.validate_token_mint = AsyncMock(return_value=6)

    async def rpc_result(method: str, params: list[object]) -> object:
        del params
        if method == "getLatestBlockhash":
            return {"value": {"blockhash": str(blockhash)}}
        if method == "getRecentPrioritizationFees":
            return [
                {"prioritizationFee": amount}
                for amount in (1000, 2000, 3000, 4000)
            ]
        if method == "getFeeForMessage":
            return {"value": 5900}
        if method == "getAccountInfo":
            return {"value": None}
        if method == "getMinimumBalanceForRentExemption":
            return 2_039_280
        raise AssertionError(f"Unexpected RPC method: {method}")

    adapter._rpc = AsyncMock(side_effect=rpc_result)
    pending = adapter.estimate_fee(
        from_address=_address(1),
        to_address=_address(2),
        value=Decimal("1"),
        token_contract=mint,
        token_decimals=6,
    )

    with pytest.raises(StopIteration) as result:
        pending.send(None)

    estimate = result.value.value
    assert estimate.estimated_fee_native == Decimal(5_900).scaleb(-9)
    assert estimate.base_fee_lamports == 5000
    assert estimate.priority_fee_lamports == 900
    assert estimate.rent_reserve_lamports == 2_039_280
    assert estimate.compute_unit_limit == 300_000
    assert estimate.compute_unit_price_micro_lamports == 3000


def test_solana_mainnet_rejects_malformed_transaction_signature() -> None:
    with pytest.raises(RuntimeError, match="transaction inclusion is invalid"):
        SolanaMainnetAdapter._verified_transaction(
            {
                "slot": 700,
                "transaction": {"signatures": ["not-a-signature"]},
                "meta": {"err": None},
            },
            tx_hash="not-a-signature",
            expected_slot=700,
            from_slot=700,
            to_slot=700,
        )


@pytest.mark.asyncio
async def test_native_deposit_requires_finalized_included_transaction() -> None:
    adapter = _adapter()
    owner = _address(1)
    source = _address(2)
    signature = _signature(1)
    adapter._signatures_in_slot_range = AsyncMock(
        return_value=[
            {
                "signature": signature,
                "slot": 700,
                "confirmationStatus": "finalized",
            }
        ]
    )
    adapter._rpc = AsyncMock(
        return_value={
            "slot": 700,
            "transaction": {
                "signatures": [signature],
                "message": {
                    "instructions": [
                        {
                            "program": "system",
                            "programId": SYSTEM_PROGRAM_ID,
                            "parsed": {
                                "type": "transfer",
                                "info": {
                                    "source": source,
                                    "destination": owner,
                                    "lamports": 250_000_000,
                                },
                            },
                        }
                    ]
                },
            },
            "meta": {"err": None},
        }
    )

    transfers = await adapter.get_native_incoming(owner, 700, 700)

    assert transfers == [
        {
            "tx_hash": signature,
            "from": source,
            "to": owner,
            "value_wei": 250_000_000,
            "block_number": 700,
            "event_index": 0,
        }
    ]


@pytest.mark.asyncio
async def test_native_deposit_rejects_transaction_signature_mismatch() -> None:
    adapter = _adapter()
    owner = _address(1)
    listed_signature = _signature(2)
    transaction_signature = _signature(3)
    adapter._signatures_in_slot_range = AsyncMock(
        return_value=[
            {
                "signature": listed_signature,
                "slot": 700,
                "confirmationStatus": "finalized",
            }
        ]
    )
    adapter._rpc = AsyncMock(
        return_value={
            "slot": 700,
            "transaction": {
                "signatures": [transaction_signature],
                "message": {"instructions": []},
            },
            "meta": {"err": None},
        }
    )

    with pytest.raises(RuntimeError, match="transaction inclusion is invalid"):
        await adapter.get_native_incoming(owner, 700, 700)


@pytest.mark.asyncio
async def test_spl_deposit_scans_a_valid_non_associated_token_account() -> None:
    adapter = _adapter()
    owner = _address(1)
    source_owner = _address(2)
    mint = _address(3)
    source_token_account = _address(4)
    destination_token_account = _address(5)
    signature = _signature(4)
    adapter._mint_decimals[mint] = 6
    adapter.validate_token_mint = AsyncMock(return_value=6)
    adapter._signatures_in_slot_range = AsyncMock(
        return_value=[
            {
                "signature": signature,
                "slot": 701,
                "confirmationStatus": "finalized",
            }
        ]
    )
    transaction = {
        "slot": 701,
        "transaction": {
            "signatures": [signature],
            "message": {
                "accountKeys": [source_token_account, destination_token_account],
                "instructions": [
                    {
                        "program": "spl-token",
                        "programId": str(TOKEN_PROGRAM),
                        "parsed": {
                            "type": "transferChecked",
                            "info": {
                                "source": source_token_account,
                                "destination": destination_token_account,
                                "mint": mint,
                                "tokenAmount": {
                                    "amount": "1250000",
                                    "decimals": 6,
                                },
                            },
                        },
                    }
                ],
            },
        },
        "meta": {
            "err": None,
            "preTokenBalances": [
                {
                    "accountIndex": 0,
                    "mint": mint,
                    "owner": source_owner,
                    "uiTokenAmount": {"amount": "5000000", "decimals": 6},
                },
                {
                    "accountIndex": 1,
                    "mint": mint,
                    "owner": owner,
                    "uiTokenAmount": {"amount": "0", "decimals": 6},
                },
            ],
            "postTokenBalances": [
                {
                    "accountIndex": 0,
                    "mint": mint,
                    "owner": source_owner,
                    "uiTokenAmount": {"amount": "3750000", "decimals": 6},
                },
                {
                    "accountIndex": 1,
                    "mint": mint,
                    "owner": owner,
                    "uiTokenAmount": {"amount": "1250000", "decimals": 6},
                },
            ],
        },
    }

    async def rpc_result(method: str, params: list[object]) -> object:
        del params
        if method == "getTokenAccountsByOwner":
            return {
                "context": {"slot": 701},
                "value": [
                    {
                        "pubkey": destination_token_account,
                        "account": {
                            "owner": str(TOKEN_PROGRAM),
                            "data": {
                                "program": "spl-token",
                                "parsed": {
                                    "type": "account",
                                    "info": {
                                        "mint": mint,
                                        "owner": owner,
                                        "state": "initialized",
                                        "tokenAmount": {
                                            "amount": "1250000",
                                            "decimals": 6,
                                        },
                                    },
                                },
                            },
                        },
                    }
                ],
            }
        if method == "getTransaction":
            return transaction
        raise AssertionError(f"Unexpected RPC method: {method}")

    adapter._rpc = AsyncMock(side_effect=rpc_result)

    transfers = await adapter.get_token_transfers(owner, mint, 701, 701)

    assert transfers == [
        {
            "tx_hash": signature,
            "from": source_token_account,
            "to": owner,
            "value": 1_250_000,
            "block_number": 701,
            "event_index": 0,
            "contract_address": mint,
            "decimals": 6,
            "token_account_address": destination_token_account,
        }
    ]


@pytest.mark.asyncio
async def test_spl_token_account_discovery_rejects_an_account_owned_by_another_wallet() -> None:
    adapter = _adapter()
    owner = _address(1)
    mint = _address(2)
    adapter._mint_decimals[mint] = 6
    adapter.validate_token_mint = AsyncMock(return_value=6)
    adapter._rpc = AsyncMock(
        return_value={
            "value": [
                {
                    "pubkey": _address(3),
                    "account": {
                        "owner": str(TOKEN_PROGRAM),
                        "data": {
                            "program": "spl-token",
                            "parsed": {
                                "type": "account",
                                "info": {
                                    "mint": mint,
                                    "owner": _address(4),
                                    "state": "initialized",
                                    "tokenAmount": {
                                        "amount": "1",
                                        "decimals": 6,
                                    },
                                },
                            },
                        },
                    },
                }
            ]
        }
    )

    with pytest.raises(RuntimeError, match="token account failed validation"):
        await adapter.get_token_accounts_by_owner(owner, mint, 6)


@pytest.mark.asyncio
async def test_spl_lifecycle_discovers_external_non_associated_account_creation() -> None:
    adapter = _adapter()
    owner = _address(1)
    mint = _address(2)
    token_account = _address(3)
    signature = _signature(5)
    adapter._mint_decimals[mint] = 6

    async def signature_index(
        indexed_address: str,
        from_slot: int,
        to_slot: int,
    ) -> list[dict[str, object]]:
        del from_slot, to_slot
        if indexed_address == mint:
            return [
                {
                    "signature": signature,
                    "slot": 702,
                    "confirmationStatus": "finalized",
                }
            ]
        return []

    adapter._signatures_in_slot_range = AsyncMock(side_effect=signature_index)
    adapter._rpc = AsyncMock(
        return_value={
            "slot": 702,
            "transaction": {
                "signatures": [signature],
                "message": {
                    "accountKeys": [token_account],
                    "instructions": [
                        {
                            "program": "spl-token",
                            "programId": str(TOKEN_PROGRAM),
                            "parsed": {
                                "type": "initializeAccount3",
                                "info": {
                                    "account": token_account,
                                    "mint": mint,
                                    "owner": owner,
                                },
                            },
                        }
                    ],
                },
            },
            "meta": {
                "err": None,
                "preTokenBalances": [],
                "postTokenBalances": [
                    {
                        "accountIndex": 0,
                        "mint": mint,
                        "owner": owner,
                        "uiTokenAmount": {"amount": "0", "decimals": 6},
                    }
                ],
            },
        }
    )

    events = await adapter.get_token_account_lifecycle_events(
        owner,
        mint,
        702,
        702,
    )

    assert adapter._signatures_in_slot_range.await_count == 2
    assert events == [
        {
            "tx_hash": signature,
            "event_index": 0,
            "token_account": token_account,
            "owner": owner,
            "mint": mint,
            "program_id": str(TOKEN_PROGRAM),
            "action": "open",
            "block_number": 702,
        }
    ]


def test_solana_mainnet_adapter_rejects_testnet_settings() -> None:
    with pytest.raises(ValueError, match="NETWORK_MODE=mainnet"):
        SolanaMainnetAdapter(SimpleNamespace(is_testnet=True))


@pytest.mark.asyncio
async def test_solana_mainnet_adapter_rejects_wrong_genesis_hash() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        result = (
            "EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG"
            if payload["method"] == "getGenesisHash"
            else 100
        )
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": result,
            },
        )

    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="mainnet",
        SOLANA_MAINNET_RPC_URL="https://solana-mainnet.example/rpc",
    )
    pool = MainnetReadOnlyRpcPool(
        network_key="solana",
        endpoints=("https://solana-mainnet.example/rpc",),
        max_retries=0,
        transport=httpx.MockTransport(handler),
    )
    adapter = SolanaMainnetAdapter(settings, rpc_pool=pool)

    with pytest.raises(MainnetRpcError) as error:
        await adapter.get_balance(_address(1))

    assert error.value.category == "mainnet_identity_unavailable"


def test_adapter_registry_builds_only_the_verified_solana_mainnet_identity() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="mainnet",
        SOLANA_MAINNET_RPC_URL="https://solana-mainnet.example/rpc",
    )

    adapter = AdapterRegistry(settings).get("solana_mainnet", 101, "SOL")

    assert isinstance(adapter, SolanaMainnetAdapter)
