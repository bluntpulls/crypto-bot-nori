from __future__ import annotations

import asyncio
import json
from decimal import Decimal

import httpx
import pytest
from web3 import Web3

from app.blockchain.adapters.ethereum_mainnet import (
    EthereumMainnetDataError,
    EthereumMainnetProvider,
)
from app.blockchain.adapters.evm_token_metadata import decode_erc20_symbol
from app.blockchain.adapters.mainnet_readonly_rpc import (
    MainnetReadOnlyRpcPool,
    MainnetRpcError,
)
from app.core.config import Settings
from app.core.mainnet_asset_identity import ETHEREUM_MAINNET_USDT_CONTRACT
from app.services.mainnet_asset_registry import assets_for_network

_OWNER = "0x" + "22" * 20
_RECIPIENT = "0x" + "33" * 20
_CONTRACT = Web3.to_checksum_address(ETHEREUM_MAINNET_USDT_CONTRACT)


def _word(value: int) -> str:
    return "0x" + format(value, "064x")


def _abi_string(value: str) -> str:
    encoded = value.encode("ascii")
    padded = encoded + b"\x00" * ((-len(encoded)) % 32)
    return (
        "0x"
        + (32).to_bytes(32, "big").hex()
        + len(encoded).to_bytes(32, "big").hex()
        + padded.hex()
    )


def _rpc_response(request: httpx.Request, result: object) -> httpx.Response:
    payload = json.loads(request.content)
    return httpx.Response(
        200,
        json={"jsonrpc": "2.0", "id": payload["id"], "result": result},
    )


def _provider(
    handler,
    settings: Settings | None = None,
    *,
    network_key: str = "ethereum",
) -> EthereumMainnetProvider:
    assets = (
        assets_for_network(network_key, settings)
        if settings is not None
        else None
    )
    return EthereumMainnetProvider(
        MainnetReadOnlyRpcPool(
            network_key=network_key,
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
            if call["data"] == "0x95d89b41":
                return _rpc_response(request, _abi_string("USDT"))
            return _rpc_response(request, _word(1_234_567))
        raise AssertionError(f"Unexpected RPC method: {method}")

    provider = _provider(handler, settings)
    amount = asyncio.run(
        provider.get_asset_balance(_OWNER, usdt)
    )

    assert amount == 1_234_567
    assert call_data == [
        "0x313ce567",
        "0x95d89b41",
        "0x70a08231" + _OWNER[2:].rjust(64, "0"),
    ]


def test_erc20_balance_rejects_contract_with_unexpected_symbol() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ETHEREUM_MAINNET_USDT_CONTRACT=_CONTRACT,
    )
    usdt = next(
        asset for asset in assets_for_network("ethereum", settings)
        if asset.symbol == "USDT"
    )
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        method = payload["method"]
        calls.append(method)
        if method == "eth_chainId":
            return _rpc_response(request, "0x1")
        if method == "eth_getCode":
            return _rpc_response(request, "0x6000")
        if method == "eth_call":
            call_data = payload["params"][0]["data"]
            if call_data == "0x313ce567":
                return _rpc_response(request, _word(6))
            if call_data == "0x95d89b41":
                return _rpc_response(request, _abi_string("NOT-USDT"))
            raise AssertionError(f"Unexpected token call: {call_data}")
        raise AssertionError(f"Unexpected RPC method: {method}")

    with pytest.raises(EthereumMainnetDataError, match="symbol"):
        asyncio.run(_provider(handler, settings).get_asset_balance(_OWNER, usdt))
    assert "eth_getBalance" not in calls


def test_erc20_symbol_decoder_supports_dynamic_and_bytes32_metadata() -> None:
    bytes32_symbol = "0x" + b"USDT".ljust(32, b"\x00").hex()

    assert decode_erc20_symbol(_abi_string("USDT")) == "USDT"
    assert decode_erc20_symbol(bytes32_symbol) == "USDT"


def test_unconfigured_asset_and_wrong_token_decimals_fail_closed() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ETHEREUM_MAINNET_USDC_CONTRACT="",
    )
    usdc = next(
        asset for asset in assets_for_network("ethereum", settings)
        if asset.symbol == "USDC"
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

    provider = _provider(handler, settings)

    with pytest.raises(EthereumMainnetDataError, match="not explicitly configured"):
        asyncio.run(provider.get_asset_balance(_OWNER, usdc))
    assert contacted == []

    configured_usdt = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ETHEREUM_MAINNET_USDT_CONTRACT=ETHEREUM_MAINNET_USDT_CONTRACT,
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


@pytest.mark.parametrize(
    (
        "network_key",
        "chain_id",
        "native_symbol",
        "fee_model",
        "expected_max_fee",
    ),
    (
        ("bsc", "0x38", "BNB", "legacy", 1_000),
        ("polygon", "0x89", "POL", "eip1559", 205),
    ),
)
def test_bsc_and_polygon_fee_estimation_uses_chain_specific_identity_and_model(
    network_key: str,
    chain_id: str,
    native_symbol: str,
    fee_model: str,
    expected_max_fee: int,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        method = payload["method"]
        if method == "eth_chainId":
            return _rpc_response(request, chain_id)
        if method == "eth_estimateGas":
            return _rpc_response(request, "0x5208")
        if method == "eth_getBlockByNumber":
            block = {
                "number": "0x20",
                "hash": "0x" + "cc" * 32,
            }
            if network_key == "polygon":
                block["baseFeePerGas"] = "0x64"
            return _rpc_response(request, block)
        if method == "eth_maxPriorityFeePerGas":
            return _rpc_response(request, "0x5")
        if method == "eth_gasPrice":
            return _rpc_response(request, "0x3e8")
        raise AssertionError(f"Unexpected RPC method: {method}")

    asset = next(
        asset
        for asset in assets_for_network(network_key)
        if asset.symbol == native_symbol
    )
    estimate = asyncio.run(
        _provider(handler, network_key=network_key).estimate_transfer_fee(
            from_address=_OWNER,
            to_address=_RECIPIENT,
            amount_base_units=1,
            asset=asset,
        )
    )

    assert estimate.fee_model == fee_model
    assert estimate.max_fee_per_gas_wei == expected_max_fee
    assert estimate.maximum_fee_wei == 21_000 * expected_max_fee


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
            call_data = payload["params"][0]["data"]
            if call_data == "0x313ce567":
                return _rpc_response(request, _word(6))
            if call_data == "0x95d89b41":
                return _rpc_response(request, _abi_string("USDT"))
            raise AssertionError(f"Unexpected token call: {call_data}")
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


def test_transaction_info_checks_canonical_receipt_and_counts_confirmations() -> None:
    transaction_hash = "0x" + "aa" * 32
    block_hash = "0x" + "cc" * 32

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        method = payload["method"]
        if method == "eth_chainId":
            return _rpc_response(request, "0x1")
        if method == "eth_getTransactionByHash":
            return _rpc_response(
                request,
                {
                    "hash": transaction_hash,
                    "chainId": "0x1",
                    "from": _OWNER,
                    "to": _RECIPIENT,
                    "value": "0xde0b6b3a7640000",
                    "blockNumber": "0x10",
                },
            )
        if method == "eth_getTransactionReceipt":
            return _rpc_response(
                request,
                {
                    "transactionHash": transaction_hash,
                    "status": "0x1",
                    "blockNumber": "0x10",
                    "blockHash": block_hash,
                    "gasUsed": "0x5208",
                    "effectiveGasPrice": "0x3e8",
                },
            )
        if method == "eth_getBlockByNumber":
            return _rpc_response(
                request,
                {"number": "0x10", "hash": block_hash},
            )
        if method == "eth_blockNumber":
            return _rpc_response(request, "0x20")
        raise AssertionError(f"Unexpected RPC method: {method}")

    info = asyncio.run(
        _provider(handler).get_transaction_info(transaction_hash)
    )

    assert info is not None
    assert info.status == "success"
    assert info.block_number == 16
    assert info.confirmations == 17
    assert info.from_address == _OWNER
    assert info.to_address == _RECIPIENT
    assert info.value_wei == 10**18
    assert info.network_fee == Decimal("0.000000000021")
    assert info.block_hash == "cc" * 32


def test_transaction_info_keeps_noncanonical_receipt_uncertain() -> None:
    transaction_hash = "0x" + "aa" * 32

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        method = payload["method"]
        if method == "eth_chainId":
            return _rpc_response(request, "0x1")
        if method == "eth_getTransactionByHash":
            return _rpc_response(
                request,
                {
                    "hash": transaction_hash,
                    "chainId": "0x1",
                    "from": _OWNER,
                    "to": _RECIPIENT,
                    "value": "0x1",
                    "blockNumber": "0x10",
                },
            )
        if method == "eth_getTransactionReceipt":
            return _rpc_response(
                request,
                {
                    "transactionHash": transaction_hash,
                    "status": "0x1",
                    "blockNumber": "0x10",
                    "blockHash": "0x" + "cc" * 32,
                },
            )
        if method == "eth_getBlockByNumber":
            return _rpc_response(
                request,
                {"number": "0x10", "hash": "0x" + "dd" * 32},
            )
        raise AssertionError(f"Unexpected RPC method: {method}")

    info = asyncio.run(
        _provider(handler).get_transaction_info(transaction_hash)
    )

    assert info is not None
    assert info.status == "pending"
    assert info.block_number is None
    assert info.confirmations == 0


def test_native_deposit_scan_validates_transaction_and_block_identity() -> None:
    block_hash = "0x" + "cc" * 32
    transaction_hash = "0x" + "aa" * 32

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if payload["method"] == "eth_chainId":
            return _rpc_response(request, "0x1")
        if payload["method"] == "eth_getBlockByNumber":
            assert payload["params"] == ["0x10", True]
            return _rpc_response(
                request,
                {
                    "number": "0x10",
                    "hash": block_hash,
                    "transactions": [
                        {
                            "hash": transaction_hash,
                            "from": _RECIPIENT,
                            "to": _OWNER,
                            "value": "0xde0b6b3a7640000",
                            "blockNumber": "0x10",
                            "blockHash": block_hash,
                        },
                        {
                            "hash": "0x" + "bb" * 32,
                            "from": _OWNER,
                            "to": _RECIPIENT,
                            "value": "0x1",
                            "blockNumber": "0x10",
                            "blockHash": block_hash,
                        },
                    ],
                },
            )
        raise AssertionError(f"Unexpected RPC method: {payload['method']}")

    deposits = asyncio.run(
        _provider(handler).get_native_incoming(_OWNER, 16, 16)
    )

    assert deposits == [
        {
            "tx_hash": transaction_hash,
            "from": _RECIPIENT,
            "to": _OWNER,
            "value_wei": 10**18,
            "block_number": 16,
            "block_hash": "cc" * 32,
            "event_index": -1,
        }
    ]


def test_erc20_deposit_scan_filters_and_validates_transfer_logs() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ETHEREUM_MAINNET_USDT_CONTRACT=_CONTRACT,
    )
    transfer_topic = Web3.keccak(
        text="Transfer(address,address,uint256)"
    ).hex()
    sender_topic = "0x" + _RECIPIENT[2:].lower().rjust(64, "0")
    recipient_topic = "0x" + _OWNER[2:].lower().rjust(64, "0")
    block_hash = "0x" + "cc" * 32
    transaction_hash = "0x" + "aa" * 32
    methods: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        method = payload["method"]
        methods.append(method)
        if method == "eth_chainId":
            return _rpc_response(request, "0x1")
        if method == "eth_getCode":
            return _rpc_response(request, "0x6000")
        if method == "eth_call":
            call_data = payload["params"][0]["data"]
            if call_data == "0x313ce567":
                return _rpc_response(request, _word(6))
            if call_data == "0x95d89b41":
                return _rpc_response(request, _abi_string("USDT"))
            raise AssertionError(f"Unexpected token call: {call_data}")
        if method == "eth_getLogs":
            log_filter = payload["params"][0]
            assert log_filter == {
                "fromBlock": "0x10",
                "toBlock": "0x10",
                "address": _CONTRACT,
                "topics": [transfer_topic, None, recipient_topic],
            }
            return _rpc_response(
                request,
                [
                    {
                        "address": _CONTRACT,
                        "topics": [transfer_topic, sender_topic, recipient_topic],
                        "data": _word(1_234_567),
                        "blockNumber": "0x10",
                        "blockHash": block_hash,
                        "transactionHash": transaction_hash,
                        "logIndex": "0x2",
                        "removed": False,
                    }
                ],
            )
        raise AssertionError(f"Unexpected RPC method: {method}")

    deposits = asyncio.run(
        _provider(handler, settings).get_token_transfers(
            _OWNER,
            _CONTRACT,
            16,
            16,
        )
    )

    assert deposits == [
        {
            "tx_hash": transaction_hash,
            "from": _RECIPIENT,
            "to": _OWNER,
            "value": 1_234_567,
            "block_number": 16,
            "block_hash": "cc" * 32,
            "event_index": 2,
            "contract_address": _CONTRACT,
        }
    ]
    assert methods == [
        "eth_chainId",
        "eth_getCode",
        "eth_chainId",
        "eth_call",
        "eth_chainId",
        "eth_call",
        "eth_chainId",
        "eth_getLogs",
    ]


def test_token_deposit_confirmation_matches_persisted_receipt_log() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ETHEREUM_MAINNET_USDT_CONTRACT=_CONTRACT,
    )
    transaction_hash = "0x" + "aa" * 32
    block_hash = "0x" + "cc" * 32
    transfer_topic = Web3.keccak(
        text="Transfer(address,address,uint256)"
    ).hex()
    sender_topic = "0x" + _RECIPIENT[2:].lower().rjust(64, "0")
    recipient_topic = "0x" + _OWNER[2:].lower().rjust(64, "0")

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if payload["method"] == "eth_chainId":
            return _rpc_response(request, "0x1")
        if payload["method"] == "eth_getCode":
            return _rpc_response(request, "0x6000")
        if payload["method"] == "eth_call":
            call_data = payload["params"][0]["data"]
            if call_data == "0x313ce567":
                return _rpc_response(request, _word(6))
            if call_data == "0x95d89b41":
                return _rpc_response(request, _abi_string("USDT"))
            raise AssertionError(f"Unexpected token call: {call_data}")
        if payload["method"] == "eth_getTransactionReceipt":
            return _rpc_response(
                request,
                {
                    "transactionHash": transaction_hash,
                    "status": "0x1",
                    "blockNumber": "0x10",
                    "blockHash": block_hash,
                    "logs": [
                        {
                            "address": _CONTRACT,
                            "topics": [
                                transfer_topic,
                                sender_topic,
                                recipient_topic,
                            ],
                            "data": _word(1_234_567),
                            "blockNumber": "0x10",
                            "blockHash": block_hash,
                            "transactionHash": transaction_hash,
                            "logIndex": "0x2",
                        }
                    ],
                },
            )
        if payload["method"] == "eth_getBlockByNumber":
            return _rpc_response(
                request,
                {"number": "0x10", "hash": block_hash},
            )
        raise AssertionError(f"Unexpected RPC method: {payload['method']}")

    provider = _provider(handler, settings)
    assert asyncio.run(
        provider.verify_token_transfer_event(
            transaction_hash=transaction_hash,
            event_index=2,
            recipient=_OWNER,
            contract=_CONTRACT,
            amount_base_units=1_234_567,
            expected_block_hash="cc" * 32,
        )
    )
    assert not asyncio.run(
        provider.verify_token_transfer_event(
            transaction_hash=transaction_hash,
            event_index=2,
            recipient=_OWNER,
            contract=_CONTRACT,
            amount_base_units=1_234_568,
            expected_block_hash="cc" * 32,
        )
    )


def test_native_deposit_confirmation_requires_successful_canonical_transfer() -> None:
    transaction_hash = "0x" + "aa" * 32
    block_hash = "0x" + "cc" * 32

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        method = payload["method"]
        if method == "eth_chainId":
            return _rpc_response(request, "0x1")
        if method == "eth_getTransactionByHash":
            return _rpc_response(
                request,
                {
                    "hash": transaction_hash,
                    "chainId": "0x1",
                    "from": _RECIPIENT,
                    "to": _OWNER,
                    "value": "0xde0b6b3a7640000",
                    "blockNumber": "0x10",
                },
            )
        if method == "eth_getTransactionReceipt":
            return _rpc_response(
                request,
                {
                    "transactionHash": transaction_hash,
                    "status": "0x1",
                    "blockNumber": "0x10",
                    "blockHash": block_hash,
                },
            )
        if method == "eth_getBlockByNumber":
            return _rpc_response(
                request,
                {"number": "0x10", "hash": block_hash},
            )
        raise AssertionError(f"Unexpected RPC method: {method}")

    provider = _provider(handler)
    assert asyncio.run(
        provider.verify_native_transfer_event(
            transaction_hash=transaction_hash,
            recipient=_OWNER,
            amount_wei=10**18,
            expected_block_hash="cc" * 32,
        )
    )
    assert not asyncio.run(
        provider.verify_native_transfer_event(
            transaction_hash=transaction_hash,
            recipient=_OWNER,
            amount_wei=10**18,
            expected_block_hash="dd" * 32,
        )
    )


def test_provider_rejects_non_evm_pool() -> None:
    rpc = MainnetReadOnlyRpcPool(
        network_key="solana",
        endpoints=("https://rpc-primary.example/rpc",),
    )

    with pytest.raises(ValueError, match="requires a supported EVM RPC"):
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


@pytest.mark.parametrize(
    ("network_key", "chain_id", "native_symbol"),
    (("bsc", "0x38", "BNB"), ("polygon", "0x89", "POL")),
)
def test_native_balance_uses_bsc_and_polygon_mainnet_identity(
    network_key: str,
    chain_id: str,
    native_symbol: str,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if payload["method"] == "eth_chainId":
            return _rpc_response(request, chain_id)
        if payload["method"] == "eth_getBalance":
            return _rpc_response(request, "0xde0b6b3a7640000")
        raise AssertionError(f"Unexpected RPC method: {payload['method']}")

    provider = _provider(handler, network_key=network_key)

    assert provider.native_symbol == native_symbol
    assert provider.chain_id == int(chain_id, 16)
    assert asyncio.run(provider.get_native_balance(_OWNER)) == 1


@pytest.mark.parametrize(
    ("network_key", "chain_id", "contract_setting", "decimals"),
    (
        ("bsc", "0x38", "BSC_MAINNET_USDT_CONTRACT", 18),
        ("polygon", "0x89", "POLYGON_MAINNET_USDC_CONTRACT", 6),
    ),
)
def test_configured_mainnet_token_balance_validates_chain_and_decimals(
    network_key: str,
    chain_id: str,
    contract_setting: str,
    decimals: int,
) -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        **{contract_setting: _CONTRACT},
    )
    symbol = "USDT" if network_key == "bsc" else "USDC"

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        method = payload["method"]
        if method == "eth_chainId":
            return _rpc_response(request, chain_id)
        if method == "eth_getCode":
            return _rpc_response(request, "0x60006000")
        if method == "eth_call":
            call_data = payload["params"][0]["data"]
            if call_data == "0x313ce567":
                return _rpc_response(request, _word(decimals))
            if call_data == "0x95d89b41":
                return _rpc_response(request, _abi_string(symbol))
            return _rpc_response(request, _word(123))
        raise AssertionError(f"Unexpected RPC method: {method}")

    provider = _provider(handler, settings, network_key=network_key)
    route = next(
        asset
        for asset in assets_for_network(network_key, settings)
        if asset.symbol == symbol
    )

    assert asyncio.run(provider.get_asset_balance(_OWNER, route)) == 123
