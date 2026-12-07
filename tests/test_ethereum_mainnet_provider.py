from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.blockchain.adapters.ethereum_mainnet import (
    EthereumMainnetDataError,
    EthereumMainnetProvider,
)
from app.blockchain.adapters.mainnet_readonly_rpc import (
    MainnetReadOnlyRpcPool,
    MainnetRpcError,
)
from app.core.config import Settings
from app.services.mainnet_asset_registry import assets_for_network

_OWNER = "0x" + "22" * 20
_RECIPIENT = "0x" + "33" * 20
_CONTRACT = "0x" + "11" * 20


def _word(value: int) -> str:
    return "0x" + format(value, "064x")


def _rpc_response(request: httpx.Request, result: object) -> httpx.Response:
    payload = json.loads(request.content)
    return httpx.Response(
        200,
        json={"jsonrpc": "2.0", "id": payload["id"], "result": result},
    )


def _provider(handler, settings: Settings | None = None) -> EthereumMainnetProvider:
    assets = (
        assets_for_network("ethereum", settings)
        if settings is not None
        else None
    )
    return EthereumMainnetProvider(
        MainnetReadOnlyRpcPool(
            network_key="ethereum",
            endpoints=("https://rpc-primary.example/rpc",),
            max_retries=0,
            transport=httpx.MockTransport(handler),
        ),
        assets=assets,
    )


def test_native_balance_uses_chain_one_and_exact_wei_conversion() -> None:
    methods: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        methods.append(payload["method"])
        if payload["method"] == "eth_chainId":
            return _rpc_response(request, "0x1")
        if payload["method"] == "eth_getBalance":
            assert payload["params"] == [_OWNER, "latest"]
            return _rpc_response(request, "0xde0b6b3a7640000")
        raise AssertionError(f"Unexpected RPC method: {payload['method']}")

    provider = _provider(handler)

    assert asyncio.run(provider.get_native_balance(_OWNER)) == 1
    assert methods == ["eth_chainId", "eth_getBalance"]


def test_pending_nonce_is_read_from_mainnet_provider() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if payload["method"] == "eth_chainId":
            return _rpc_response(request, "0x1")
        if payload["method"] == "eth_getTransactionCount":
            assert payload["params"] == [_OWNER, "pending"]
            return _rpc_response(request, "0xa")
        raise AssertionError(f"Unexpected RPC method: {payload['method']}")

    assert asyncio.run(_provider(handler).get_transaction_count(_OWNER)) == 10


def test_erc20_balance_requires_code_and_expected_decimals() -> None:
    call_data: list[str] = []
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ETHEREUM_MAINNET_USDT_CONTRACT=_CONTRACT,
    )
    usdt = next(
        asset for asset in assets_for_network("ethereum", settings)
        if asset.symbol == "USDT"
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        method = payload["method"]
        if method == "eth_chainId":
            return _rpc_response(request, "0x1")
        if method == "eth_getCode":
            assert payload["params"] == [_CONTRACT, "latest"]
            return _rpc_response(request, "0x60006000")
        if method == "eth_call":
            call = payload["params"][0]
            assert call["to"] == _CONTRACT
            call_data.append(call["data"])
            if call["data"] == "0x313ce567":
                return _rpc_response(request, _word(6))
            return _rpc_response(request, _word(1_234_567))
        raise AssertionError(f"Unexpected RPC method: {method}")

    provider = _provider(handler, settings)
    amount = asyncio.run(
        provider.get_asset_balance(_OWNER, usdt)
    )

    assert amount == 1_234_567
    assert call_data == [
        "0x313ce567",
        "0x70a08231" + _OWNER[2:].rjust(64, "0"),
    ]


def test_unconfigured_asset_and_wrong_token_decimals_fail_closed() -> None:
    settings = Settings(_env_file=None, TELEGRAM_BOT_TOKEN="123456789:test")
    usdt = next(
        asset for asset in assets_for_network("ethereum", settings)
        if asset.symbol == "USDT"
    )
    contacted: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        contacted.append(payload["method"])
        if payload["method"] == "eth_chainId":
            return _rpc_response(request, "0x1")
        if payload["method"] == "eth_getCode":
            return _rpc_response(request, "0x6000")
        if payload["method"] == "eth_call":
            return _rpc_response(request, _word(18))
        raise AssertionError(f"Unexpected RPC method: {payload['method']}")

    provider = _provider(handler)

    with pytest.raises(EthereumMainnetDataError, match="not explicitly configured"):
        asyncio.run(provider.get_asset_balance(_OWNER, usdt))
    assert contacted == []

    configured_usdt = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ETHEREUM_MAINNET_USDT_CONTRACT=_CONTRACT,
    )
    route = next(
        asset for asset in assets_for_network("ethereum", configured_usdt)
        if asset.symbol == "USDT"
    )
    configured_provider = _provider(handler, configured_usdt)
    with pytest.raises(EthereumMainnetDataError, match="decimals"):
        asyncio.run(configured_provider.get_asset_balance(_OWNER, route))


def test_transfer_fee_prefers_eip1559_and_uses_integer_math() -> None:
    methods: list[str] = []
    eth = next(asset for asset in assets_for_network("ethereum") if asset.symbol == "ETH")

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        method = payload["method"]
        methods.append(method)
        if method == "eth_chainId":
            return _rpc_response(request, "0x1")
        if method == "eth_estimateGas":
            assert payload["params"][0]["value"] == "0x1"
            return _rpc_response(request, "0x5208")
        if method == "eth_getBlockByNumber":
            return _rpc_response(
                request,
                {
                    "number": "0x20",
                    "hash": "0x" + "cc" * 32,
                    "baseFeePerGas": "0x64",
                },
            )
        if method == "eth_maxPriorityFeePerGas":
            return _rpc_response(request, "0x5")
        raise AssertionError(f"Unexpected RPC method: {method}")

    quote = asyncio.run(
        _provider(handler).estimate_transfer_fee(
            from_address=_OWNER,
            to_address=_RECIPIENT,
            amount_base_units=1,
            asset=eth,
        )
    )

    assert quote.fee_model == "eip1559"
    assert quote.gas_limit == 21_000
    assert quote.max_fee_per_gas_wei == 205
    assert quote.max_priority_fee_per_gas_wei == 5
    assert quote.maximum_fee_wei == 4_305_000
    assert methods.count("eth_maxPriorityFeePerGas") == 1


def test_legacy_fee_fallback_is_used_when_latest_block_has_no_base_fee() -> None:
    eth = next(asset for asset in assets_for_network("ethereum") if asset.symbol == "ETH")
    methods: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        method = payload["method"]
        methods.append(method)
        if method == "eth_chainId":
            return _rpc_response(request, "0x1")
        if method == "eth_estimateGas":
            return _rpc_response(request, "0x5208")
        if method == "eth_getBlockByNumber":
            return _rpc_response(
                request,
                {"number": "0x20", "hash": "0x" + "cc" * 32},
            )
        if method == "eth_gasPrice":
            return _rpc_response(request, "0x3e8")
        raise AssertionError(f"Unexpected RPC method: {method}")

    quote = asyncio.run(
        _provider(handler).estimate_transfer_fee(
            from_address=_OWNER,
            to_address=_RECIPIENT,
            amount_base_units=1,
            asset=eth,
        )
    )

    assert quote.fee_model == "legacy"
    assert quote.max_fee_per_gas_wei == 1_000
    assert quote.max_priority_fee_per_gas_wei == 0
    assert quote.maximum_fee_wei == 21_000_000
    assert "eth_maxPriorityFeePerGas" not in methods


def test_legacy_gas_price_fallback_handles_unsupported_priority_fee_rpc() -> None:
    eth = next(asset for asset in assets_for_network("ethereum") if asset.symbol == "ETH")

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        method = payload["method"]
        if method == "eth_chainId":
            return _rpc_response(request, "0x1")
        if method == "eth_estimateGas":
            return _rpc_response(request, "0x5208")
        if method == "eth_getBlockByNumber":
            return _rpc_response(
                request,
                {
                    "number": "0x20",
                    "hash": "0x" + "cc" * 32,
                    "baseFeePerGas": "0x64",
                },
            )
        if method == "eth_maxPriorityFeePerGas":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "error": {"code": -32601, "message": "Method not found"},
                },
            )
        if method == "eth_gasPrice":
            return _rpc_response(request, "0x3e8")
        raise AssertionError(f"Unexpected RPC method: {method}")

    quote = asyncio.run(
        _provider(handler).estimate_transfer_fee(
            from_address=_OWNER,
            to_address=_RECIPIENT,
            amount_base_units=1,
            asset=eth,
        )
    )

    assert quote.fee_model == "legacy"
    assert quote.max_fee_per_gas_wei == 1_000
    assert quote.maximum_fee_wei == 21_000_000


def test_erc20_transfer_fee_validates_contract_and_encodes_transfer() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ETHEREUM_MAINNET_USDT_CONTRACT=_CONTRACT,
    )
    usdt = next(
        asset for asset in assets_for_network("ethereum", settings)
        if asset.symbol == "USDT"
    )
    transfer_data = (
        "0xa9059cbb"
        + _RECIPIENT[2:].rjust(64, "0")
        + format(123_000_000, "064x")
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        method = payload["method"]
        if method == "eth_chainId":
            return _rpc_response(request, "0x1")
        if method == "eth_getCode":
            return _rpc_response(request, "0x6000")
        if method == "eth_call":
            assert payload["params"][0]["data"] == "0x313ce567"
            return _rpc_response(request, _word(6))
        if method == "eth_estimateGas":
            call = payload["params"][0]
            assert call["to"] == _CONTRACT
            assert call["value"] == "0x0"
            assert call["data"] == transfer_data
            return _rpc_response(request, "0x186a0")
        if method == "eth_getBlockByNumber":
            return _rpc_response(
                request,
                {
                    "number": "0x20",
                    "hash": "0x" + "cc" * 32,
                    "baseFeePerGas": "0x64",
                },
            )
        if method == "eth_maxPriorityFeePerGas":
            return _rpc_response(request, "0x5")
        raise AssertionError(f"Unexpected RPC method: {method}")

    quote = asyncio.run(
        _provider(handler, settings).estimate_transfer_fee(
            from_address=_OWNER,
            to_address=_RECIPIENT,
            amount_base_units=123_000_000,
            asset=usdt,
        )
    )

    assert quote.gas_limit == 100_000
    assert quote.fee_model == "eip1559"
    assert quote.maximum_fee_wei == 20_500_000


def test_transaction_receipt_rejects_hash_mismatch() -> None:
    query_hash = "0x" + "aa" * 32

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if payload["method"] == "eth_chainId":
            return _rpc_response(request, "0x1")
        if payload["method"] == "eth_getTransactionReceipt":
            return _rpc_response(
                request,
                {
                    "transactionHash": "0x" + "bb" * 32,
                    "status": "0x1",
                    "blockNumber": "0x10",
                    "blockHash": "0x" + "cc" * 32,
                },
            )
        raise AssertionError(f"Unexpected RPC method: {payload['method']}")

    with pytest.raises(EthereumMainnetDataError, match="does not match"):
        asyncio.run(_provider(handler).get_receipt(query_hash))


def test_provider_rejects_non_ethereum_pool() -> None:
    rpc = MainnetReadOnlyRpcPool(
        network_key="bsc",
        endpoints=("https://rpc-primary.example/rpc",),
    )

    with pytest.raises(ValueError, match="requires Ethereum RPC"):
        EthereumMainnetProvider(rpc)


def test_wrong_chain_is_rejected_before_balance_query() -> None:
    methods: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        methods.append(payload["method"])
        return _rpc_response(request, "0x38")

    with pytest.raises(MainnetRpcError) as error:
        asyncio.run(_provider(handler).get_native_balance(_OWNER))

    assert error.value.category == "network_mismatch"
    assert methods == ["eth_chainId"]
