from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from tronpy.keys import to_base58check_address, to_raw_address

from app.blockchain.adapters.tron_mainnet_readonly import (
    TronMainnetProviderPair,
    TronMainnetReadOnlyProvider,
)
from app.blockchain.adapters.tron_treasury_liquidity import (
    TronMainnetTreasuryLiquidityProvider,
    TronTreasuryLiquidityProviderError,
)
from app.core.config import Settings
from app.core.tron_mainnet import TRON_MAINNET_USDT_CONTRACT

_MAINNET_ENDPOINT = "https://api.trongrid.io"
_ADDRESS = to_base58check_address(b"\x41" + b"\x17" * 20)
_BLOCK_ID = "a" * 64


def _encoded(value: int) -> str:
    return f"{value:064x}"


def _provider(
    *,
    provider_id: str,
    endpoint: str,
    balance: int = 65_000_000,
    trx_balance: int = 800_000_000,
    decimals: int = 6,
    account_address: str = _ADDRESS,
    change_head: bool = False,
) -> TronMainnetReadOnlyProvider:
    head_count = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal head_count
        path = request.url.path
        body = json.loads(request.read())
        if path == "/walletsolidity/getnowblock":
            head_count += 1
            changed = change_head and head_count > 1
            return httpx.Response(
                200,
                json={
                    "blockID": "b" * 64 if changed else _BLOCK_ID,
                    "block_header": {
                        "raw_data": {
                            "number": 102 if changed else 101,
                            "parentHash": "0" * 64,
                        }
                    },
                    "transactions": [],
                },
            )
        if path == "/walletsolidity/getaccount":
            return httpx.Response(
                200,
                json={"address": account_address, "balance": trx_balance},
            )
        if path == "/walletsolidity/triggerconstantcontract":
            assert body["contract_address"] == TRON_MAINNET_USDT_CONTRACT
            selector = body["function_selector"]
            value = balance if selector == "balanceOf(address)" else decimals
            if selector == "balanceOf(address)":
                expected_parameter = to_raw_address(_ADDRESS)[1:].hex().rjust(64, "0")
                assert body["parameter"] == expected_parameter
            return httpx.Response(
                200,
                json={
                    "result": {"result": True},
                    "constant_result": [_encoded(value)],
                },
            )
        raise AssertionError(f"Unexpected read-only RPC path {path}")

    return TronMainnetReadOnlyProvider(
        provider_id=provider_id,
        endpoint=endpoint,
        max_retries=0,
        transport=httpx.MockTransport(handler),
    )


def _provider_pair(
    *,
    primary_balance: int = 65_000_000,
    secondary_balance: int = 65_000_000,
    primary_decimals: int = 6,
    secondary_decimals: int = 6,
    primary_account: str = _ADDRESS,
    secondary_account: str = _ADDRESS,
    primary_changes_head: bool = False,
    secondary_changes_head: bool = False,
) -> TronMainnetProviderPair:
    return TronMainnetProviderPair(
        _provider(
            provider_id="official-trongrid",
            endpoint=_MAINNET_ENDPOINT,
            balance=primary_balance,
            decimals=primary_decimals,
            account_address=primary_account,
            change_head=primary_changes_head,
        ),
        _provider(
            provider_id="independent-node",
            endpoint="https://tron-secondary.example",
            balance=secondary_balance,
            decimals=secondary_decimals,
            account_address=secondary_account,
            change_head=secondary_changes_head,
        ),
    )


def test_dual_provider_snapshot_is_bound_to_matching_solidified_state() -> None:
    evidence = asyncio.run(
        TronMainnetTreasuryLiquidityProvider(_provider_pair()).observe(
            treasury_address=_ADDRESS
        )
    )

    assert evidence.network_key == "tron_mainnet"
    assert evidence.treasury_address == _ADDRESS
    assert evidence.contract_address == TRON_MAINNET_USDT_CONTRACT
    assert evidence.token_decimals == 6
    assert evidence.usdt_balance_base_units == 65_000_000
    assert evidence.trx_balance_sun == 800_000_000
    assert evidence.solidified_block_number == 101
    assert evidence.solidified_block_id == _BLOCK_ID
    assert evidence.primary_provider_id == "official-trongrid"
    assert evidence.secondary_provider_id == "independent-node"
    assert evidence.observed_at.tzinfo is not None


def test_provider_pair_rejects_balance_disagreement() -> None:
    provider = TronMainnetTreasuryLiquidityProvider(
        _provider_pair(primary_balance=65_000_000, secondary_balance=65_000_001)
    )
    with pytest.raises(TronTreasuryLiquidityProviderError, match="disagree"):
        asyncio.run(provider.observe(treasury_address=_ADDRESS))


def test_provider_rejects_wrong_treasury_account_and_token_decimals() -> None:
    wrong_address = to_base58check_address(b"\x41" + b"\x18" * 20)
    wrong_account = TronMainnetTreasuryLiquidityProvider(
        _provider_pair(primary_account=wrong_address)
    )
    with pytest.raises(TronTreasuryLiquidityProviderError, match="another Treasury"):
        asyncio.run(wrong_account.observe(treasury_address=_ADDRESS))

    wrong_decimals = TronMainnetTreasuryLiquidityProvider(
        _provider_pair(primary_decimals=18, secondary_decimals=18)
    )
    with pytest.raises(TronTreasuryLiquidityProviderError, match="decimals"):
        asyncio.run(wrong_decimals.observe(treasury_address=_ADDRESS))


def test_provider_rejects_a_moving_solidified_head() -> None:
    provider = TronMainnetTreasuryLiquidityProvider(
        _provider_pair(
            primary_changes_head=True,
            secondary_changes_head=True,
        )
    )
    with pytest.raises(TronTreasuryLiquidityProviderError, match="Solidified"):
        asyncio.run(provider.observe(treasury_address=_ADDRESS))


def test_liquidity_provider_requires_official_mainnet_identity_anchor() -> None:
    settings = Settings(
        TELEGRAM_BOT_TOKEN="123456789:test",
        TRON_MAINNET_RPC_URL="https://wrong-network.example",
        TRON_MAINNET_SECONDARY_RPC_URL="https://another-node.example",
    )
    with pytest.raises(ValueError, match="official TronGrid Mainnet"):
        TronMainnetTreasuryLiquidityProvider.from_settings(settings)
