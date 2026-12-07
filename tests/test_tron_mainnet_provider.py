from __future__ import annotations

import asyncio

import httpx
import pytest
from tronpy.keys import to_base58check_address, to_raw_address

from app.blockchain.adapters.tron_mainnet_readonly import (
    TRC20_TRANSFER_TOPIC,
    TronMainnetProviderPair,
    TronMainnetReadOnlyProvider,
    TronProviderError,
)
from app.core.config import Settings
from app.core.tron_mainnet import TRON_MAINNET_USDT_CONTRACT

_ENDPOINT = "https://api.trongrid.io"


def _address(index: int) -> str:
    return to_base58check_address(b"\x41" + index.to_bytes(20, "big"))


def _topic_address(index: int) -> str:
    return "00" * 12 + index.to_bytes(20, "big").hex()


def _contract_hex(address: str) -> str:
    return to_raw_address(address).hex()


def _block(number: int = 12) -> dict[str, object]:
    return {
        "blockID": "a" * 64,
        "block_header": {
            "raw_data": {
                "number": number,
                "parentHash": "0" * 64,
            }
        },
        "transactions": [
            {
                "txID": "b" * 64,
                "raw_data": {
                    "contract": [
                        {
                            "type": "TriggerSmartContract",
                            "parameter": {
                                "value": {
                                    "contract_address": _contract_hex(
                                        TRON_MAINNET_USDT_CONTRACT
                                    )
                                }
                            },
                        }
                    ]
                },
            }
        ],
    }


def _receipt(*, recipient: int = 22, amount: int = 50_000_000) -> dict[str, object]:
    return {
        "id": "b" * 64,
        "blockNumber": 12,
        "contract_address": _contract_hex(TRON_MAINNET_USDT_CONTRACT),
        "result": "SUCESS",
        "receipt": {"result": "SUCCESS"},
        "fee": 1234,
        "log": [
            {
                "address": to_raw_address(TRON_MAINNET_USDT_CONTRACT)[1:].hex(),
                "topics": [
                    TRC20_TRANSFER_TOPIC,
                    _topic_address(11),
                    _topic_address(recipient),
                ],
                "data": amount.to_bytes(32, "big").hex(),
            }
        ],
    }


def test_settings_require_https_mainnet_endpoint_and_keep_api_key_secret() -> None:
    settings = Settings(
        TELEGRAM_BOT_TOKEN="123456789:test",
        TRON_MAINNET_RPC_URL=_ENDPOINT,
        TRON_MAINNET_API_KEY="provider-secret",
    )
    assert settings.tron_mainnet_rpc_url == _ENDPOINT
    assert "provider-secret" not in repr(settings.tron_mainnet_api_key)
    assert settings.tron_mainnet_api_key.get_secret_value() == "provider-secret"

    for endpoint in (
        "http://api.trongrid.io",
        "https://api.shasta.trongrid.io",
        "https://user:pass@api.trongrid.io",
        "https://api.trongrid.io?key=secret",
        "https://api.trongrid.io:8443",
    ):
        with pytest.raises(ValueError, match="HTTPS"):
            Settings(
                TELEGRAM_BOT_TOKEN="123456789:test",
                TRON_MAINNET_RPC_URL=endpoint,
            )


def test_provider_decodes_solidified_block_and_transfer_without_network_access() -> None:
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("getnowblock"):
            return httpx.Response(200, json=_block())
        if request.url.path.endswith("gettransactioninfobyid"):
            return httpx.Response(200, json=_receipt())
        raise AssertionError("Unexpected provider endpoint")

    provider = TronMainnetReadOnlyProvider(
        provider_id="test-provider",
        endpoint=_ENDPOINT,
        api_key="test-key",
        transport=httpx.MockTransport(handler),
    )

    async def run() -> None:
        head = await provider.get_head(solidified=True)
        assert head.number == 12
        assert head.block_id == "a" * 64
        assert head.parent_hash == "0" * 64
        assert head.transactions[0].transaction_hash == "b" * 64
        assert head.transactions[0].trigger_contract_addresses == (
            TRON_MAINNET_USDT_CONTRACT,
        )

        receipt = await provider.get_transaction_info("b" * 64, solidified=True)
        assert receipt.fee_sun == 1234
        events = provider.transfer_events(
            receipt,
            block_id=head.block_id,
            expected_recipient=_address(22),
        )
        assert len(events) == 1
        assert events[0].sender == _address(11)
        assert events[0].recipient == _address(22)
        assert events[0].amount_base_units == 50_000_000
        assert all(request.headers["TRON-PRO-API-KEY"] == "test-key" for request in seen)

    asyncio.run(run())


def test_provider_decodes_native_trx_transfer_and_receipt_without_contract_address() -> None:
    sender = _address(11)
    recipient = _address(22)
    block = _block()
    block["transactions"] = [
        {
            "txID": "b" * 64,
            "raw_data": {
                "contract": [
                    {
                        "type": "TransferContract",
                        "parameter": {
                            "value": {
                                "owner_address": _contract_hex(sender),
                                "to_address": _contract_hex(recipient),
                                "amount": 1_250_000,
                            }
                        },
                    }
                ]
            },
        }
    ]
    receipt = {
        "id": "b" * 64,
        "blockNumber": 12,
        "result": "SUCESS",
        "receipt": {"result": "SUCCESS"},
        "fee": 268_000,
    }

    provider = TronMainnetReadOnlyProvider(
        provider_id="test-provider",
        endpoint=_ENDPOINT,
    )
    parsed_block = provider._parse_block(block, expected_number=12)
    transfer = parsed_block.transactions[0].native_transfers[0]
    assert transfer.contract_index == 0
    assert transfer.owner_address == sender
    assert transfer.recipient_address == recipient
    assert transfer.amount_sun == 1_250_000

    info = provider._parse_transaction_info(receipt, "b" * 64)
    assert info.contract_address is None
    assert info.succeeded
    assert info.fee_sun == 268_000
    assert provider.transfer_events(info, block_id=parsed_block.block_id) == ()


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"Error": "not found"},
        {"blockID": "bad", "block_header": {"raw_data": {"number": 12}}},
        {
            "blockID": "a" * 64,
            "block_header": {"raw_data": {"number": 12}},
        },
    ],
)
def test_provider_fails_closed_on_missing_or_malformed_block(response: dict[str, object]) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, json=response)

    provider = TronMainnetReadOnlyProvider(
        provider_id="test-provider",
        endpoint=_ENDPOINT,
        max_retries=0,
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(TronProviderError):
        asyncio.run(provider.get_block(12, solidified=True))


def test_provider_retries_only_within_the_configured_bound() -> None:
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        del request
        attempts += 1
        if attempts < 3:
            return httpx.Response(503)
        return httpx.Response(200, json=_block())

    provider = TronMainnetReadOnlyProvider(
        provider_id="test-provider",
        endpoint=_ENDPOINT,
        max_retries=2,
        transport=httpx.MockTransport(handler),
    )

    assert asyncio.run(provider.get_block(12)).number == 12
    assert attempts == 3


def test_provider_timeout_retries_only_within_the_configured_bound() -> None:
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ReadTimeout("mock timeout", request=request)

    provider = TronMainnetReadOnlyProvider(
        provider_id="test-provider",
        endpoint=_ENDPOINT,
        max_retries=2,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(TronProviderError, match="request failed"):
        asyncio.run(provider.get_block(12))
    assert attempts == 3


def test_provider_pair_rejects_conflicting_block_and_event_evidence() -> None:
    async def response_provider(
        endpoint: str,
        response_data: dict[str, object],
    ) -> TronMainnetReadOnlyProvider:
        async def handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(200, json=response_data)

        return TronMainnetReadOnlyProvider(
            provider_id=endpoint,
            endpoint=endpoint,
            max_retries=0,
            transport=httpx.MockTransport(handler),
        )

    async def run() -> None:
        primary = await response_provider(_ENDPOINT, _block())
        conflicting_block = _block()
        conflicting_block["blockID"] = "c" * 64
        secondary = await response_provider(
            "https://api.tronscan.org",
            conflicting_block,
        )
        pair = TronMainnetProviderPair(primary, secondary)
        with pytest.raises(TronProviderError, match="conflicting block"):
            await pair.get_block(12)

        primary = await response_provider(_ENDPOINT, _receipt(amount=50_000_000))
        secondary = await response_provider(
            "https://api.tronscan.org",
            _receipt(amount=50_000_001),
        )
        pair = TronMainnetProviderPair(primary, secondary)
        with pytest.raises(TronProviderError, match="conflicting transaction data"):
            await pair.get_transaction_info("b" * 64)

    asyncio.run(run())


def test_provider_rejects_failed_receipts_and_wrong_recipient() -> None:
    async def request_receipt(
        payload: dict[str, object],
    ) -> tuple[TronMainnetReadOnlyProvider, object]:
        async def handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(200, json=payload)

        provider = TronMainnetReadOnlyProvider(
            provider_id="test-provider",
            endpoint=_ENDPOINT,
            max_retries=0,
            transport=httpx.MockTransport(handler),
        )
        return provider, await provider.get_transaction_info("b" * 64, solidified=True)

    failed = _receipt()
    failed["receipt"] = {"result": "REVERT"}
    provider, info = asyncio.run(request_receipt(failed))
    assert provider.transfer_events(
        info,
        block_id="a" * 64,
        expected_recipient=_address(22),
    ) == ()

    provider, info = asyncio.run(request_receipt(_receipt(recipient=23)))
    with pytest.raises(TronProviderError):
        provider.transfer_events(
            info,
            block_id="a" * 64,
            expected_recipient=_address(22),
        )
