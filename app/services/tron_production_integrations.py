from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import SecretStr
from tronpy.proto.transaction import calculate_txid_from_raw_data

from app.core.config import Settings
from app.core.treasury_infrastructure import (
    validate_treasury_production_configuration,
)
from app.core.tron_mainnet import (
    TRON_MAINNET_NATIVE_CONTRACT_MARKER,
    TRON_MAINNET_NETWORK_KEY,
    TRON_MAINNET_USDT_CONTRACT,
)
from app.services.tron_execution_core import (
    CustomerWithdrawalSource,
    TronBroadcastClient,
    TronBroadcastResult,
    TronSignedPayload,
    TronSigningAuthorization,
    TronWithdrawalSigner,
    signing_fingerprint,
)
from app.services.tron_wallet import validate_tron_address
from app.services.tron_withdrawal import (
    TronNativeCall,
    validate_unsigned_tron_transfer,
    TronWithdrawalError,
)
from app.services.tron_withdrawal_signing import TronSignerUnavailable

_HASH = re.compile(r"[0-9a-f]{64}\Z")
_SIGNED_HEX = re.compile(r"(?:[0-9a-fA-F]{2})+\Z")
_MAX_SIGNED_TRANSACTION_BYTES = 128 * 1024
_ENV_SECRET_NAME = re.compile(r"[A-Z_][A-Z0-9_]*\Z")


class TronProductionTransportError(RuntimeError):
    """A production signing or broadcast service returned no safe outcome."""


class TronProductionTransportUncertain(TronProductionTransportError):
    """A remote signing or broadcast request may have completed."""


SecretResolver = Callable[[str], SecretStr | str]


@dataclass(frozen=True)
class ProductionSigningRequest:
    provider_id: str
    signer_id: str
    network_key: str
    treasury_address: str
    intent_id: UUID
    intent_fingerprint: str
    transaction_fingerprint: str
    idempotency_key: str
    recipient_address: str
    amount_base_units: int
    maximum_fee_sun: int
    unsigned_transaction: Mapping[str, object]
    requested_at: datetime


@dataclass(frozen=True)
class ProductionSigningResponse:
    provider_id: str
    signer_id: str
    network_key: str
    treasury_address: str
    transaction_id: str
    transaction_fingerprint: str
    idempotency_key: str
    signed_transaction_hex: str
    signed_payload_fingerprint: str


class ProductionSignerTransport(Protocol):
    async def sign_once(
        self,
        request: ProductionSigningRequest,
    ) -> ProductionSigningResponse: ...


class TreasuryProductionSigner(TronWithdrawalSigner):
    """Validated adapter contract; no private key or key-decryption API exists here."""

    def __init__(
        self,
        settings: Settings,
        transport: ProductionSignerTransport | None = None,
    ) -> None:
        self.settings = settings
        self.transport = transport

    @property
    def signer_id(self) -> str:
        return self.settings.treasury_signer_id or "unavailable"

    async def sign_transaction(
        self,
        *,
        authorization: TronSigningAuthorization,
        unsigned_transaction: Mapping[str, object],
    ) -> TronSignedPayload:
        if self.transport is None:
            raise TronSignerUnavailable(
                "No production Treasury signer transport is configured"
            )
        validate_treasury_production_configuration(self.settings)
        if not self.settings.treasury_signing_enabled:
            raise TronSignerUnavailable("Treasury signing remains disabled")

        self._validate_authorization(authorization)
        raw_data = unsigned_transaction.get("raw_data")
        if not isinstance(raw_data, dict):
            raise ValueError("Unsigned transaction has no valid raw transaction data")
        try:
            transaction_fingerprint = calculate_txid_from_raw_data(raw_data)
        except (TypeError, ValueError) as exc:
            raise ValueError("Unsigned transaction has no valid raw transaction data") from exc
        if transaction_fingerprint != authorization.unsigned_transaction_hash:
            raise ValueError("Unsigned transaction fingerprint differs from its authorization")
        try:
            validate_unsigned_tron_transfer(
                unsigned_transaction,
                owner_address=authorization.sender_address,
                call=authorization.call,
                maximum_fee_sun=authorization.maximum_fee_sun,
            )
        except (AttributeError, TronWithdrawalError) as exc:
            raise ValueError("Unsigned transaction failed local TRON validation") from exc

        idempotency_key = signing_fingerprint(authorization)
        request = ProductionSigningRequest(
            provider_id=self.settings.treasury_signer_provider_id,
            signer_id=self.settings.treasury_signer_id,
            network_key=authorization.network_key,
            treasury_address=authorization.sender_address,
            intent_id=authorization.intent_id,
            intent_fingerprint=authorization.intent_fingerprint,
            transaction_fingerprint=transaction_fingerprint,
            idempotency_key=idempotency_key,
            recipient_address=authorization.recipient_address,
            amount_base_units=authorization.amount_base_units,
            maximum_fee_sun=authorization.maximum_fee_sun,
            unsigned_transaction=unsigned_transaction,
            requested_at=datetime.now(UTC),
        )
        response = await self.transport.sign_once(request)
        self._validate_response(response, request)
        return TronSignedPayload(
            signer_id=response.signer_id,
            signed_transaction_hex=response.signed_transaction_hex,
        )

    @staticmethod
    def _validate_authorization(authorization: TronSigningAuthorization) -> None:
        native_transfer = isinstance(authorization.call, TronNativeCall)
        if (
            authorization.network_key != TRON_MAINNET_NETWORK_KEY
            or (
                native_transfer
                and not isinstance(authorization.source, CustomerWithdrawalSource)
            )
            or (
                isinstance(authorization.source, CustomerWithdrawalSource)
                and authorization.source.intent_id != authorization.intent_id
            )
            or authorization.contract_address
            != (
                TRON_MAINNET_NATIVE_CONTRACT_MARKER
                if native_transfer
                else TRON_MAINNET_USDT_CONTRACT
            )
            or authorization.call.contract_address != authorization.contract_address
            or authorization.call.network_key != authorization.network_key
            or authorization.call.recipient_address
            != authorization.recipient_address
            or authorization.call.amount_base_units
            != authorization.amount_base_units
            or authorization.call.intent_fingerprint
            != authorization.intent_fingerprint
            or not _HASH.fullmatch(authorization.intent_fingerprint)
            or not _HASH.fullmatch(authorization.unsigned_transaction_hash)
            or type(authorization.amount_base_units) is not int
            or authorization.amount_base_units <= 0
            or type(authorization.maximum_fee_sun) is not int
            or authorization.maximum_fee_sun <= 0
        ):
            raise ValueError(
                "Signing authorization does not identify an approved Mainnet TRX or USDT intent"
            )
        for address in (authorization.sender_address, authorization.recipient_address):
            if validate_tron_address(address) != address:
                raise ValueError("Signing authorization contains a noncanonical TRON address")
        if not native_transfer and validate_tron_address(
            authorization.contract_address
        ) != authorization.contract_address:
            raise ValueError("Signing authorization contains a noncanonical TRON contract")

    def _validate_response(
        self,
        response: ProductionSigningResponse,
        request: ProductionSigningRequest,
    ) -> None:
        if not isinstance(response, ProductionSigningResponse):
            raise ValueError("Signer returned an invalid response")
        if (
            response.provider_id != request.provider_id
            or response.signer_id != request.signer_id
            or response.network_key != request.network_key
            or response.treasury_address != request.treasury_address
            or response.transaction_id != request.transaction_fingerprint
            or response.transaction_fingerprint != request.transaction_fingerprint
            or response.idempotency_key != request.idempotency_key
            or not isinstance(response.signed_transaction_hex, str)
            or _SIGNED_HEX.fullmatch(response.signed_transaction_hex) is None
            or len(response.signed_transaction_hex) // 2 > _MAX_SIGNED_TRANSACTION_BYTES
            or not _HASH.fullmatch(response.signed_payload_fingerprint)
            or hashlib.sha256(bytes.fromhex(response.signed_transaction_hex)).hexdigest()
            != response.signed_payload_fingerprint
        ):
            raise ValueError("Signer response metadata does not match the authorized request")


@dataclass(frozen=True)
class ProductionBroadcastRequest:
    provider_id: str
    network_key: str
    transaction_id: str
    idempotency_key: str
    signed_transaction_hex: str
    signed_payload_fingerprint: str


@dataclass(frozen=True)
class ProductionBroadcastResponse:
    provider_id: str
    network_key: str
    transaction_id: str
    outcome: Literal["accepted", "rejected", "uncertain"]
    response_fingerprint: str


class ProductionBroadcasterTransport(Protocol):
    async def broadcast_once(
        self,
        request: ProductionBroadcastRequest,
    ) -> ProductionBroadcastResponse: ...


def resolve_environment_secret(reference: str) -> SecretStr:
    if not isinstance(reference, str) or not reference.startswith("env://"):
        raise RuntimeError("Only env:// production secret references are supported")
    name = reference.removeprefix("env://")
    if _ENV_SECRET_NAME.fullmatch(name) is None:
        raise RuntimeError("Production secret reference is malformed")
    value = os.environ.get(name)
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError("Production secret reference is unavailable")
    return SecretStr(value)


class _AuthenticatedJsonTransport:
    def __init__(
        self,
        *,
        endpoint: str,
        credentials_reference: str,
        timeout_seconds: float,
        transport: httpx.AsyncBaseTransport | None,
        secret_resolver: SecretResolver,
    ) -> None:
        try:
            parsed = urlsplit(endpoint)
            valid_endpoint = (
                parsed.scheme.lower() == "https"
                and parsed.hostname is not None
                and parsed.port in (None, 443)
                and parsed.username is None
                and parsed.password is None
                and parsed.path in ("", "/")
                and not parsed.query
                and not parsed.fragment
            )
        except ValueError:
            valid_endpoint = False
        if not valid_endpoint:
            raise ValueError("Production endpoint must be an explicit HTTPS origin")
        if not 0.5 <= timeout_seconds <= 15:
            raise ValueError("Production request timeout is outside the safe bound")
        if not credentials_reference:
            raise ValueError("Production credentials reference is required")
        self.endpoint = endpoint.rstrip("/")
        self.credentials_reference = credentials_reference
        self.timeout_seconds = timeout_seconds
        self.transport = transport
        self.secret_resolver = secret_resolver

    async def _post_once(
        self,
        payload: dict[str, object],
        *,
        idempotency_key: str,
    ) -> dict[str, object]:
        try:
            credential = self.secret_resolver(self.credentials_reference)
            token = (
                credential.get_secret_value()
                if isinstance(credential, SecretStr)
                else credential
            )
        except Exception:
            raise TronProductionTransportError(
                "Production service credentials are unavailable"
            ) from None
        if not isinstance(token, str) or not token.strip():
            raise TronProductionTransportError(
                "Production service credentials are unavailable"
            )

        try:
            async with httpx.AsyncClient(
                timeout=self.timeout_seconds,
                follow_redirects=False,
                transport=self.transport,
            ) as client:
                response = await client.post(
                    self.endpoint,
                    json=payload,
                    headers={
                        "Accept": "application/json",
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                        "Idempotency-Key": idempotency_key,
                        "X-NORI-Protocol-Version": "1",
                    },
                )
        except (httpx.RequestError, TimeoutError):
            raise TronProductionTransportUncertain(
                "Production service request outcome is uncertain"
            ) from None

        if not response.is_success:
            raise TronProductionTransportUncertain(
                "Production service returned an inconclusive HTTP response"
            )
        try:
            data = response.json()
        except ValueError:
            raise TronProductionTransportUncertain(
                "Production service returned an invalid response"
            ) from None
        if not isinstance(data, dict):
            raise TronProductionTransportUncertain(
                "Production service returned an invalid response"
            )
        return data


class HttpProductionSignerTransport(_AuthenticatedJsonTransport):
    """Authenticated, one-shot transport for the external TRON signer contract."""

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        secret_resolver: SecretResolver = resolve_environment_secret,
    ) -> None:
        super().__init__(
            endpoint=settings.treasury_signer_endpoint,
            credentials_reference=settings.treasury_signer_credentials_ref,
            timeout_seconds=settings.treasury_signer_request_timeout_seconds,
            transport=transport,
            secret_resolver=secret_resolver,
        )

    async def sign_once(
        self,
        request: ProductionSigningRequest,
    ) -> ProductionSigningResponse:
        data = await self._post_once(
            {
                "schema": "nori.tron.sign-request.v1",
                "provider_id": request.provider_id,
                "signer_id": request.signer_id,
                "network_key": request.network_key,
                "treasury_address": request.treasury_address,
                "intent_id": str(request.intent_id),
                "intent_fingerprint": request.intent_fingerprint,
                "transaction_fingerprint": request.transaction_fingerprint,
                "idempotency_key": request.idempotency_key,
                "recipient_address": request.recipient_address,
                "amount_base_units": request.amount_base_units,
                "maximum_fee_sun": request.maximum_fee_sun,
                "unsigned_transaction": dict(request.unsigned_transaction),
                "requested_at": request.requested_at.isoformat(),
            },
            idempotency_key=request.idempotency_key,
        )
        provider_id = data.get("provider_id")
        signer_id = data.get("signer_id")
        network_key = data.get("network_key")
        treasury_address = data.get("treasury_address")
        transaction_id = data.get("transaction_id")
        transaction_fingerprint = data.get("transaction_fingerprint")
        idempotency_key = data.get("idempotency_key")
        signed_transaction_hex = data.get("signed_transaction_hex")
        signed_payload_fingerprint = data.get("signed_payload_fingerprint")
        if not all(
            isinstance(value, str)
            for value in (
                provider_id,
                signer_id,
                network_key,
                treasury_address,
                transaction_id,
                transaction_fingerprint,
                idempotency_key,
                signed_transaction_hex,
                signed_payload_fingerprint,
            )
        ):
            raise TronProductionTransportUncertain(
                "External signer response is incomplete"
            )
        return ProductionSigningResponse(
            provider_id=provider_id,
            signer_id=signer_id,
            network_key=network_key,
            treasury_address=treasury_address,
            transaction_id=transaction_id,
            transaction_fingerprint=transaction_fingerprint,
            idempotency_key=idempotency_key,
            signed_transaction_hex=signed_transaction_hex,
            signed_payload_fingerprint=signed_payload_fingerprint,
        )


class HttpProductionBroadcasterTransport(_AuthenticatedJsonTransport):
    """Authenticated, single-attempt transport for a TRON broadcaster service."""

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        secret_resolver: SecretResolver = resolve_environment_secret,
    ) -> None:
        super().__init__(
            endpoint=settings.treasury_broadcaster_endpoint,
            credentials_reference=settings.treasury_broadcaster_credentials_ref,
            timeout_seconds=settings.treasury_broadcaster_request_timeout_seconds,
            transport=transport,
            secret_resolver=secret_resolver,
        )

    async def broadcast_once(
        self,
        request: ProductionBroadcastRequest,
    ) -> ProductionBroadcastResponse:
        data = await self._post_once(
            {
                "schema": "nori.tron.broadcast-request.v1",
                "provider_id": request.provider_id,
                "network_key": request.network_key,
                "transaction_id": request.transaction_id,
                "idempotency_key": request.idempotency_key,
                "signed_transaction_hex": request.signed_transaction_hex,
                "signed_payload_fingerprint": request.signed_payload_fingerprint,
            },
            idempotency_key=request.idempotency_key,
        )
        provider_id = data.get("provider_id")
        network_key = data.get("network_key")
        transaction_id = data.get("transaction_id")
        outcome = data.get("outcome")
        response_fingerprint = data.get("response_fingerprint")
        if (
            not isinstance(provider_id, str)
            or not isinstance(network_key, str)
            or not isinstance(transaction_id, str)
            or not isinstance(outcome, str)
            or outcome not in {"accepted", "rejected", "uncertain"}
            or not isinstance(response_fingerprint, str)
        ):
            raise TronProductionTransportUncertain(
                "Broadcaster response is incomplete"
            )
        return ProductionBroadcastResponse(
            provider_id=provider_id,
            network_key=network_key,
            transaction_id=transaction_id,
            outcome=outcome,
            response_fingerprint=response_fingerprint,
        )


class TreasuryProductionBroadcaster(TronBroadcastClient):
    """Single-call Mainnet adapter contract; transport retries are forbidden."""

    def __init__(
        self,
        settings: Settings,
        transport: ProductionBroadcasterTransport | None = None,
    ) -> None:
        self.settings = settings
        self.transport = transport

    async def broadcast_transaction(
        self,
        *,
        signed_transaction_hex: str,
        network_key: str,
        transaction_id: str,
        idempotency_key: str,
        request_fingerprint: str,
    ) -> TronBroadcastResult:
        if self.transport is None:
            raise RuntimeError("No production Treasury broadcaster transport is configured")
        validate_treasury_production_configuration(self.settings)
        if not self.settings.treasury_signing_enabled:
            raise RuntimeError("Treasury broadcast remains disabled")
        if (
            not isinstance(signed_transaction_hex, str)
            or _SIGNED_HEX.fullmatch(signed_transaction_hex) is None
            or len(signed_transaction_hex) // 2 > _MAX_SIGNED_TRANSACTION_BYTES
        ):
            raise ValueError("Signed transaction payload is malformed")
        try:
            from tronpy.proto import tron_pb2

            transaction = tron_pb2.Transaction()
            serialized = bytes.fromhex(signed_transaction_hex)
            transaction.ParseFromString(serialized)
            if transaction.SerializeToString() != serialized:
                raise ValueError("Signed transaction encoding is not canonical")
            calculated_transaction_id = calculate_txid_from_raw_data(
                transaction.raw_data
            )
        except (ValueError, TypeError) as exc:
            raise ValueError("Signed transaction identity cannot be established") from exc
        payload_fingerprint = hashlib.sha256(serialized).hexdigest()
        if (
            network_key != TRON_MAINNET_NETWORK_KEY
            or transaction_id != calculated_transaction_id
            or transaction_id != transaction_id.lower()
            or idempotency_key != transaction_id
            or request_fingerprint != hashlib.sha256(
                signed_transaction_hex.encode("ascii")
            ).hexdigest()
        ):
            raise ValueError("Broadcast request identity is invalid")
        request = ProductionBroadcastRequest(
            provider_id=self.settings.treasury_broadcaster_provider_id,
            network_key=network_key,
            transaction_id=transaction_id,
            idempotency_key=idempotency_key,
            signed_transaction_hex=signed_transaction_hex,
            signed_payload_fingerprint=payload_fingerprint,
        )
        response = await self.transport.broadcast_once(request)
        if (
            not isinstance(response, ProductionBroadcastResponse)
            or response.provider_id != request.provider_id
            or response.network_key != request.network_key
            or response.transaction_id != request.transaction_id
            or response.outcome not in {"accepted", "rejected", "uncertain"}
            or not _HASH.fullmatch(response.response_fingerprint)
        ):
            raise RuntimeError("Broadcaster response identity is malformed or contradictory")
        return TronBroadcastResult(
            accepted=response.outcome == "accepted",
            transaction_id=response.transaction_id,
            response_evidence=response.response_fingerprint,
            outcome=response.outcome,
        )
