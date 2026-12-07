from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import pytest
from tronpy.keys import to_base58check_address, to_raw_address

from app.blockchain.adapters.tron_mainnet_readonly import (
    TronBlock,
    TronMainnetProviderPair,
    TronMainnetReadOnlyProvider,
    TronProviderError,
)
from app.blockchain.adapters.tron_mainnet_wallet import TronMainnetWalletAdapter
from app.core.config import get_settings
from app.core.tron_mainnet import TRON_MAINNET_USDT_CONTRACT

_OWNER = to_base58check_address(b"\x41" + b"\x23" * 20)
_CONTRACT_HEX = to_raw_address(TRON_MAINNET_USDT_CONTRACT).hex()
_BLOCK_ID = "ab" * 32


def _word(value: int) -> str:
    return f"{value:064x}"


def _abi_string(value: str) -> str:
    encoded = value.encode("ascii")
    padded = encoded + b"\x00" * ((-len(encoded)) % 32)
    return (
        (32).to_bytes(32, "big").hex()
        + len(encoded).to_bytes(32, "big").hex()
        + padded.hex()
    )


def _provider(
    *,
    provider_id: str,
    endpoint: str,
    balance_sun: int = 9_500_000,
    token_balance: int = 12_345_678,
    symbol: str = "USDT",
    decimals: int = 6,
    block_id: str = _BLOCK_ID,
) -> TronMainnetReadOnlyProvider:
    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/walletsolidity/getnowblock":
            return httpx.Response(
                200,
                json={
                    "blockID": block_id,
                    "block_header": {
                        "raw_data": {
                            "number": 120,
                            "parentHash": "00" * 32,
                        }
                    },
                    "transactions": [],
                },
            )
        if path == "/walletsolidity/getaccount":
            return httpx.Response(
                200,
                json={"address": _OWNER, "balance": balance_sun},
            )
        if path == "/walletsolidity/getcontract":
            return httpx.Response(
                200,
                json={
                    "contract_address": _CONTRACT_HEX,
                    "bytecode": "60806040",
                },
            )
        if path == "/walletsolidity/triggerconstantcontract":
            call = json.loads(request.read())
            selector = call["function_selector"]
            result = (
                _word(decimals)
                if selector == "decimals()"
                else _abi_string(symbol)
                if selector == "symbol()"
                else _word(token_balance)
            )
            return httpx.Response(
                200,
                json={"result": {"result": True}, "constant_result": [result]},
            )
        raise AssertionError(f"Unexpected Mainnet RPC path: {path}")

    return TronMainnetReadOnlyProvider(
        provider_id=provider_id,
        endpoint=endpoint,
        max_retries=0,
        transport=httpx.MockTransport(handler),
    )


def _adapter(
    *,
    primary_balance: int = 9_500_000,
    secondary_balance: int = 9_500_000,
    primary_symbol: str = "USDT",
    secondary_symbol: str = "USDT",
    primary_decimals: int = 6,
    secondary_decimals: int = 6,
    secondary_block_id: str = _BLOCK_ID,
) -> TronMainnetWalletAdapter:
    return TronMainnetWalletAdapter(
        TronMainnetProviderPair(
            _provider(
                provider_id="official-trongrid",
                endpoint="https://api.trongrid.io",
                balance_sun=primary_balance,
                symbol=primary_symbol,
                decimals=primary_decimals,
            ),
            _provider(
                provider_id="independent-node",
                endpoint="https://tron-secondary.example",
                balance_sun=secondary_balance,
                symbol=secondary_symbol,
                decimals=secondary_decimals,
                block_id=secondary_block_id,
            ),
        )
    )


def test_mainnet_wallet_adapter_canonicalizes_provider_hex_addresses() -> None:
    assert (
        TronMainnetWalletAdapter._canonical_address(_CONTRACT_HEX)
        == TRON_MAINNET_USDT_CONTRACT
    )
    assert (
        TronMainnetWalletAdapter._canonical_address(TRON_MAINNET_USDT_CONTRACT)
        == TRON_MAINNET_USDT_CONTRACT
    )
    with pytest.raises(TronProviderError, match="address"):
        TronMainnetWalletAdapter._canonical_address("not-an-address")


def test_mainnet_wallet_adapter_observes_trx_and_verified_usdt_balances() -> None:
    adapter = _adapter()
    assert asyncio.run(adapter.get_balance(_OWNER)) == Decimal("9.5")
    assert asyncio.run(
        adapter.get_token_balance(_OWNER, TRON_MAINNET_USDT_CONTRACT, 6)
    ) == Decimal("12.345678")


def test_mainnet_wallet_adapter_rejects_contract_metadata_and_decimal_mismatch() -> None:
    with pytest.raises(TronProviderError, match="symbol"):
        asyncio.run(
            _adapter(primary_symbol="FAKE").get_token_balance(
                _OWNER,
                TRON_MAINNET_USDT_CONTRACT,
                6,
            )
        )
    with pytest.raises(TronProviderError, match="decimals"):
        asyncio.run(
            _adapter(primary_decimals=18, secondary_decimals=18).get_token_balance(
                _OWNER,
                TRON_MAINNET_USDT_CONTRACT,
                6,
            )
        )


def test_mainnet_wallet_adapter_rejects_provider_disagreement_and_stale_head() -> None:
    with pytest.raises(TronProviderError, match="disagree"):
        asyncio.run(
            _adapter(primary_balance=1, secondary_balance=2).get_balance(_OWNER)
        )
    adapter = _adapter()
    adapter.providers.get_head = AsyncMock(
        side_effect=[
            TronBlock(120, _BLOCK_ID, ()),
            TronBlock(121, "cd" * 32, ()),
        ]
    )
    with pytest.raises(TronProviderError, match="head changed"):
        asyncio.run(adapter.get_balance(_OWNER))


def test_mainnet_pair_requires_official_primary_identity_anchor() -> None:
    settings = get_settings().model_copy(
        update={
            "network_mode": "mainnet",
            "tron_mainnet_rpc_url": "https://custom-mainnet.example",
            "tron_mainnet_secondary_rpc_url": "https://secondary.example",
        }
    )
    with pytest.raises(ValueError, match="official TronGrid"):
        TronMainnetProviderPair.from_settings(settings)
