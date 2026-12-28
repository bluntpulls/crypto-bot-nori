from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import base58
import httpx
import pytest
from tronpy.proto.transaction import calculate_txid_from_raw_data

from app.core.config import Settings
from app.core.tron_mainnet import TRON_MAINNET_NATIVE_CONTRACT_MARKER
from app.services.tron_execution_core import (
    CustomerWithdrawalSource,
    TreasuryPayoutSource,
    TronSigningAuthorization,
)
from app.services.tron_production_integrations import (
    HttpProductionBroadcasterTransport,
    HttpProductionSignerTransport,
    ProductionBroadcastRequest,
    ProductionSigningRequest,
    ProductionSigningResponse,
    TronProductionTransportUncertain,
    TreasuryProductionBroadcaster,
    TreasuryProductionSigner,
)
from app.services.tron_wallet import generate_tron_keypair
from app.services.tron_withdrawal import TronNativeCall
from app.services.tron_withdrawal_broadcaster import TronWithdrawalBroadcaster
from app.services.tron_withdrawal_signing import TronWithdrawalSigningService


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        TREASURY_SIGNER_ENDPOINT="https://signer.example.net",
        TREASURY_SIGNER_CREDENTIALS_REF="env://NORI_TEST_SIGNER_TOKEN",
        TREASURY_SIGNER_PROVIDER_ID="test-signer-provider",
        TREASURY_SIGNER_ID="test-signer",
        TREASURY_BROADCASTER_ENDPOINT="https://broadcaster.example.net",
        TREASURY_BROADCASTER_CREDENTIALS_REF="env://NORI_TEST_BROADCASTER_TOKEN",
        TREASURY_BROADCASTER_PROVIDER_ID="test-broadcaster",
    )


def _signing_request() -> ProductionSigningRequest:
    return ProductionSigningRequest(
        provider_id="test-signer-provider",
        signer_id="test-signer",
        network_key="tron_mainnet",
        treasury_address="T" + "1" * 33,
        intent_id=uuid4(),
        intent_fingerprint="a" * 64,
        transaction_fingerprint="b" * 64,
        idempotency_key="c" * 64,
        recipient_address="T" + "2" * 33,
        amount_base_units=1_000_000,
        maximum_fee_sun=5_000_000,
        unsigned_transaction={"raw_data": {"fee_limit": 5_000_000}},
        requested_at=datetime.now(UTC),
    )


def test_http_signer_uses_secret_reference_and_idempotent_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_token = "unit-test-" + "signer-token"
    monkeypatch.setenv("NORI_TEST_SIGNER_TOKEN", test_token)
    request_data = _signing_request()
    signed_bytes = bytes.fromhex("ab")
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = json.loads(request.content)
        assert body["schema"] == "nori.tron.sign-request.v1"
        assert body["intent_id"] == str(request_data.intent_id)
        assert body["idempotency_key"] == request_data.idempotency_key
        assert test_token not in request.content.decode()
        return httpx.Response(
            200,
            json={
                "provider_id": request_data.provider_id,
                "signer_id": request_data.signer_id,
                "network_key": request_data.network_key,
                "treasury_address": request_data.treasury_address,
                "transaction_id": request_data.transaction_fingerprint,
                "transaction_fingerprint": request_data.transaction_fingerprint,
                "idempotency_key": request_data.idempotency_key,
                "signed_transaction_hex": signed_bytes.hex(),
                "signed_payload_fingerprint": hashlib.sha256(
                    signed_bytes
                ).hexdigest(),
            },
        )

    signer = HttpProductionSignerTransport(
        _settings(),
        transport=httpx.MockTransport(handler),
    )
    response = asyncio.run(signer.sign_once(request_data))

    assert response.signer_id == request_data.signer_id
    assert seen[0].headers["Authorization"] == f"Bearer {test_token}"
    assert seen[0].headers["Idempotency-Key"] == request_data.idempotency_key
    assert seen[0].headers["X-NORI-Protocol-Version"] == "1"


def test_http_signer_marks_timeout_uncertain_without_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_token = "unit-test-" + "signer-token"
    monkeypatch.setenv("NORI_TEST_SIGNER_TOKEN", test_token)
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ReadTimeout("private endpoint detail", request=request)

    signer = HttpProductionSignerTransport(
        _settings(),
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(TronProductionTransportUncertain) as error:
        asyncio.run(signer.sign_once(_signing_request()))

    assert attempts == 1
    assert test_token not in str(error.value)
    assert "private endpoint detail" not in str(error.value)


def test_http_broadcaster_returns_only_typed_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_token = "unit-test-" + "broadcaster-token"
    monkeypatch.setenv("NORI_TEST_BROADCASTER_TOKEN", test_token)
    transaction_id = "d" * 64
    broadcast_request = ProductionBroadcastRequest(
        provider_id="test-broadcaster",
        network_key="tron_mainnet",
        transaction_id=transaction_id,
        idempotency_key=transaction_id,
        signed_transaction_hex="ab",
        signed_payload_fingerprint=hashlib.sha256(bytes.fromhex("ab")).hexdigest(),
    )
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = json.loads(request.content)
        assert body["schema"] == "nori.tron.broadcast-request.v1"
        assert body["transaction_id"] == transaction_id
        assert body["idempotency_key"] == transaction_id
        assert body["signed_transaction_hex"] == "ab"
        assert test_token not in request.content.decode()
        return httpx.Response(
            200,
            json={
                "provider_id": "test-broadcaster",
                "network_key": "tron_mainnet",
                "transaction_id": transaction_id,
                "outcome": "accepted",
                "response_fingerprint": "e" * 64,
            },
        )

    broadcaster = HttpProductionBroadcasterTransport(
        _settings(),
        transport=httpx.MockTransport(handler),
    )
    response = asyncio.run(broadcaster.broadcast_once(broadcast_request))

    assert response.outcome == "accepted"
    assert response.transaction_id == transaction_id
    assert seen[0].headers["Authorization"] == f"Bearer {test_token}"
    assert seen[0].headers["Idempotency-Key"] == transaction_id


def test_http_broadcaster_never_retries_inconclusive_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_token = "unit-test-" + "broadcaster-token"
    monkeypatch.setenv("NORI_TEST_BROADCASTER_TOKEN", test_token)
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        del request
        attempts += 1
        return httpx.Response(503)

    broadcaster = HttpProductionBroadcasterTransport(
        _settings(),
        transport=httpx.MockTransport(handler),
    )
    request = ProductionBroadcastRequest(
        provider_id="test-broadcaster",
        network_key="tron_mainnet",
        transaction_id="f" * 64,
        idempotency_key="f" * 64,
        signed_transaction_hex="ab",
        signed_payload_fingerprint=hashlib.sha256(bytes.fromhex("ab")).hexdigest(),
    )
    with pytest.raises(TronProductionTransportUncertain):
        asyncio.run(broadcaster.broadcast_once(request))

    assert attempts == 1


def test_withdrawal_services_wire_configured_transports_without_network_access() -> None:
    settings = _settings()
    signing = TronWithdrawalSigningService(session=None, settings=settings)  # type: ignore[arg-type]
    broadcaster = TronWithdrawalBroadcaster(session=None, settings=settings)  # type: ignore[arg-type]

    assert isinstance(signing.signer, TreasuryProductionSigner)
    assert isinstance(signing.signer.transport, HttpProductionSignerTransport)
    assert isinstance(broadcaster.client, TreasuryProductionBroadcaster)
    assert isinstance(
        broadcaster.client.transport,
        HttpProductionBroadcasterTransport,
    )


def test_treasury_signer_accepts_a_mocked_native_trx_authorization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings().model_copy(update={"treasury_signing_enabled": True})

    def allow_mock_validation(candidate: Settings) -> None:
        assert candidate is settings

    monkeypatch.setattr(
        "app.services.tron_production_integrations.validate_treasury_production_configuration",
        allow_mock_validation,
    )
    _, owner = generate_tron_keypair()
    _, recipient = generate_tron_keypair()
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    call = TronNativeCall(
        network_key="tron_mainnet",
        recipient_address=recipient,
        amount_base_units=1_000_000,
        intent_fingerprint="a" * 64,
    )
    unsigned_transaction = {
        "raw_data": {
            "ref_block_bytes": "00af",
            "ref_block_hash": "0123456789abcdef",
            "expiration": now_ms + 60_000,
            "timestamp": now_ms - 1_000,
            "contract": [
                {
                    "type": "TransferContract",
                    "parameter": {
                        "type_url": "type.googleapis.com/protocol.TransferContract",
                        "value": {
                            "owner_address": base58.b58decode(owner)[:-4].hex(),
                            "to_address": base58.b58decode(recipient)[:-4].hex(),
                            "amount": call.amount_base_units,
                        },
                    },
                }
            ],
        }
    }
    transaction_fingerprint = calculate_txid_from_raw_data(
        unsigned_transaction["raw_data"]
    )
    intent_id = uuid4()
    authorization = TronSigningAuthorization(
        source=CustomerWithdrawalSource(intent_id=intent_id),
        intent_id=intent_id,
        intent_fingerprint=call.intent_fingerprint,
        unsigned_transaction_hash=transaction_fingerprint,
        network_key="tron_mainnet",
        contract_address=TRON_MAINNET_NATIVE_CONTRACT_MARKER,
        sender_address=owner,
        recipient_address=recipient,
        amount_base_units=call.amount_base_units,
        call=call,
        maximum_fee_sun=100_000,
    )

    class MockTransport:
        async def sign_once(
            self,
            request: ProductionSigningRequest,
        ) -> ProductionSigningResponse:
            signed_bytes = bytes.fromhex("ab")
            return ProductionSigningResponse(
                provider_id=request.provider_id,
                signer_id=request.signer_id,
                network_key=request.network_key,
                treasury_address=request.treasury_address,
                transaction_id=request.transaction_fingerprint,
                transaction_fingerprint=request.transaction_fingerprint,
                idempotency_key=request.idempotency_key,
                signed_transaction_hex=signed_bytes.hex(),
                signed_payload_fingerprint=hashlib.sha256(signed_bytes).hexdigest(),
            )

    signer = TreasuryProductionSigner(settings, transport=MockTransport())
    result = asyncio.run(
        signer.sign_transaction(
            authorization=authorization,
            unsigned_transaction=unsigned_transaction,
        )
    )

    assert result.signed_transaction_hex == "ab"
    with pytest.raises(ValueError, match="approved Mainnet TRX or USDT intent"):
        TreasuryProductionSigner._validate_authorization(
            replace(
                authorization,
                source=TreasuryPayoutSource(fee_payout_id=uuid4()),
            )
        )
