from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest

from app.core.config import Settings
from app.services.tron_production_integrations import (
    HttpProductionBroadcasterTransport,
    HttpProductionSignerTransport,
    ProductionBroadcastRequest,
    ProductionSigningRequest,
    TronProductionTransportUncertain,
    TreasuryProductionBroadcaster,
    TreasuryProductionSigner,
)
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
