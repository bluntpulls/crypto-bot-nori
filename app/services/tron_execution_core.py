from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Literal, Protocol, TypeVar
from uuid import UUID

from app.blockchain.adapters.tron_mainnet_readonly import (
    TronBlock,
    TronMainnetProviderPair,
    TronProviderDisagreement,
    TronTransactionInfo,
)
from app.core.tron_mainnet import (
    TRON_MAINNET_NETWORK_KEY,
    TRON_MAINNET_USDT_CONTRACT,
)
from app.core.tron_trc20 import TRC20_TRANSFER_TOPIC, TronTransferEvent
from app.services.tron_withdrawal import TronNativeCall, TronTransferCall


@dataclass(frozen=True)
class CustomerWithdrawalSource:
    intent_id: UUID


@dataclass(frozen=True)
class TreasuryPayoutSource:
    fee_payout_id: UUID


TronExecutionSource = CustomerWithdrawalSource | TreasuryPayoutSource
PersistedT = TypeVar("PersistedT")


@dataclass(frozen=True)
class TronExecutionParameters:
    source: TronExecutionSource
    fingerprint: str
    network_key: str
    contract_address: str
    sender_address: str
    recipient_address: str
    amount_base_units: int
    call: TronTransferCall
    maximum_fee_sun: int
    source_fingerprint: str | None = None


@dataclass(frozen=True)
class TronSigningAuthorization:
    source: TronExecutionSource
    intent_id: UUID
    intent_fingerprint: str
    unsigned_transaction_hash: str
    network_key: str
    contract_address: str
    sender_address: str
    recipient_address: str
    amount_base_units: int
    call: TronTransferCall
    maximum_fee_sun: int


@dataclass(frozen=True)
class TronSigningRequest:
    authorization: TronSigningAuthorization
    unsigned_transaction: Mapping[str, object]
    call: TronTransferCall
    maximum_fee_sun: int
    now_ms: int | None = None


@dataclass(frozen=True)
class TronSignedPayload:
    signer_id: str
    signed_transaction_hex: str


@dataclass(frozen=True)
class VerifiedTronSignedTransaction:
    transaction_id: str
    unsigned_transaction_hash: str
    signed_transaction_hash: str
    signer_address: str
    signed_transaction_hex: str


class TronWithdrawalSigner(Protocol):
    @property
    def signer_id(self) -> str: ...

    async def sign_transaction(
        self,
        *,
        authorization: TronSigningAuthorization,
        unsigned_transaction: Mapping[str, object],
    ) -> TronSignedPayload: ...


@dataclass(frozen=True)
class TronBroadcastResult:
    accepted: bool
    transaction_id: str | None
    response_evidence: str
    outcome: Literal["accepted", "rejected", "uncertain"] | None = None

    def __post_init__(self) -> None:
        if self.outcome is None:
            object.__setattr__(
                self,
                "outcome",
                "accepted" if self.accepted else "uncertain",
            )


@dataclass(frozen=True)
class TronBroadcastAttempt:
    source: TronExecutionSource
    transaction_id: str
    request_hash: str


class TronBroadcastClient(Protocol):
    async def broadcast_transaction(
        self,
        *,
        signed_transaction_hex: str,
        network_key: str,
        transaction_id: str,
        idempotency_key: str,
        request_fingerprint: str,
    ) -> TronBroadcastResult: ...


class TronTransactionVerifier(Protocol):
    def verify(
        self,
        *,
        signed_transaction_hex: str,
        owner_address: str,
        call: TronTransferCall,
        maximum_fee_sun: int,
        expected_unsigned_transaction_hash: str | None = None,
        now_ms: int | None = None,
    ) -> VerifiedTronSignedTransaction: ...


class TronTransferEventParser(Protocol):
    def transfer_events(
        self,
        transaction_info: TronTransactionInfo,
        *,
        block_id: str,
        expected_recipient: str | None = None,
    ) -> tuple[TronTransferEvent, ...]: ...


class TronSolidifiedProvider(Protocol):
    @property
    def primary(self) -> TronTransferEventParser: ...

    async def get_head(self, *, solidified: bool) -> TronBlock: ...

    async def get_block(
        self,
        number: int,
        *,
        solidified: bool = False,
    ) -> TronBlock: ...

    async def get_transaction_info_if_present(
        self,
        transaction_hash: str,
        *,
        solidified: bool = False,
    ) -> TronTransactionInfo | None: ...


class TronExecutionAdapter(Protocol):
    async def load_operation(
        self,
        source: TronExecutionSource,
    ) -> TronExecutionParameters: ...

    def immutable_fingerprint(self, operation: TronExecutionParameters) -> str: ...

    async def validate_authorization(
        self,
        operation: TronExecutionParameters,
    ) -> None: ...

    async def validate_financial_reservation_or_approval(
        self,
        operation: TronExecutionParameters,
    ) -> None: ...

    async def validate_reconciliation_identity(
        self,
        operation: TronExecutionParameters,
    ) -> None: ...

    async def record_signing_state(
        self,
        operation: TronExecutionParameters,
        authorization: TronSigningAuthorization,
    ) -> None: ...

    async def signed_transaction(
        self,
        operation: TronExecutionParameters,
    ) -> tuple[str, str, str]: ...

    async def persist_signed_transaction(
        self,
        operation: TronExecutionParameters,
        authorization: TronSigningAuthorization,
        payload: TronSignedPayload,
        verified: VerifiedTronSignedTransaction,
    ) -> object: ...

    async def record_signing_uncertain(
        self,
        operation: TronExecutionParameters,
        evidence_hash: str,
    ) -> None: ...

    async def record_broadcast_attempt(
        self,
        operation: TronExecutionParameters,
        transaction_id: str,
        request_hash: str,
    ) -> TronBroadcastAttempt: ...

    async def record_broadcast_result(
        self,
        operation: TronExecutionParameters,
        attempt: TronBroadcastAttempt,
        result: TronBroadcastResult | None,
        *,
        uncertain: bool,
        error_code: str | None,
    ) -> None: ...

    async def apply_settlement(
        self,
        operation: TronExecutionParameters,
        transaction_id: str,
        evidence: TronSolidifiedTransfer,
    ) -> None: ...

    async def record_reconciliation_pending(
        self,
        operation: TronExecutionParameters,
        transaction_id: str,
    ) -> None: ...

    async def record_manual_review(
        self,
        operation: TronExecutionParameters,
        reason_hash: str,
    ) -> None: ...


class TronExecutionError(RuntimeError):
    pass


class TronExecutionUncertain(TronExecutionError):
    pass


@dataclass(frozen=True)
class TronSolidifiedTransfer:
    outcome: Literal["pending", "failed", "confirmed"]
    transaction_info: TronTransactionInfo | None
    block: TronBlock | None
    solidified_head: TronBlock
    transfer_event: TronTransferEvent | None


def require_exact_transfer_event(
    events: tuple[TronTransferEvent, ...],
    *,
    transaction_id: str,
    block_number: int,
    block_id: str,
    sender_address: str,
    recipient_address: str,
    amount_base_units: int,
) -> TronTransferEvent:
    if (
        len(events) != 1
        or events[0].transaction_hash.lower() != transaction_id.lower()
        or events[0].block_number != block_number
        or events[0].block_id != block_id
        or events[0].event_topic.lower() != TRC20_TRANSFER_TOPIC.lower()
        or events[0].sender != sender_address
        or events[0].recipient != recipient_address
        or events[0].amount_base_units != amount_base_units
    ):
        raise TronExecutionError(
            "Solidified transaction does not contain the exact authorized Transfer event"
        )
    return events[0]


async def verify_solidified_transfer(
    *,
    providers: TronSolidifiedProvider,
    transaction_id: str,
    sender_address: str,
    recipient_address: str,
    amount_base_units: int,
    solidified_head: TronBlock | None = None,
) -> TronSolidifiedTransfer:
    head = solidified_head or await providers.get_head(solidified=True)
    info = await providers.get_transaction_info_if_present(
        transaction_id,
        solidified=False,
    )
    if info is None:
        return TronSolidifiedTransfer("pending", None, None, head, None)

    block = await providers.get_block(info.block_number, solidified=False)
    transaction = next(
        (
            item
            for item in block.transactions
            if item.transaction_hash.lower() == transaction_id.lower()
        ),
        None,
    )
    if (
        info.transaction_hash.lower() != transaction_id.lower()
        or block.number != info.block_number
        or transaction is None
        or TRON_MAINNET_USDT_CONTRACT
        not in transaction.trigger_contract_addresses
        or info.contract_address != TRON_MAINNET_USDT_CONTRACT
    ):
        raise TronExecutionError(
            "Transaction inclusion or executed contract conflicts with the payout"
        )
    if info.block_number > head.number:
        return TronSolidifiedTransfer("pending", info, block, head, None)

    solidified_block = await providers.get_block(
        info.block_number,
        solidified=True,
    )
    solidified_info = await providers.get_transaction_info_if_present(
        transaction_id,
        solidified=True,
    )
    if (
        solidified_info is None
        or solidified_info != info
        or solidified_block.block_id != block.block_id
        or not any(
            item.transaction_hash.lower() == transaction_id.lower()
            and TRON_MAINNET_USDT_CONTRACT in item.trigger_contract_addresses
            for item in solidified_block.transactions
        )
    ):
        return TronSolidifiedTransfer("pending", info, block, head, None)
    if not info.succeeded:
        return TronSolidifiedTransfer("failed", info, block, head, None)

    events = providers.primary.transfer_events(
        info,
        block_id=block.block_id,
        expected_recipient=recipient_address,
    )
    event = require_exact_transfer_event(
        events,
        transaction_id=transaction_id,
        block_number=info.block_number,
        block_id=block.block_id,
        sender_address=sender_address,
        recipient_address=recipient_address,
        amount_base_units=amount_base_units,
    )
    return TronSolidifiedTransfer("confirmed", info, block, head, event)


async def verify_solidified_native_transfer(
    *,
    providers: TronSolidifiedProvider,
    transaction_id: str,
    sender_address: str,
    recipient_address: str,
    amount_base_units: int,
    solidified_head: TronBlock | None = None,
) -> TronSolidifiedTransfer:
    head = solidified_head or await providers.get_head(solidified=True)
    info = await providers.get_transaction_info_if_present(
        transaction_id,
        solidified=False,
    )
    if info is None:
        return TronSolidifiedTransfer("pending", None, None, head, None)
    block = await providers.get_block(info.block_number, solidified=False)
    transaction = next(
        (
            item
            for item in block.transactions
            if item.transaction_hash.lower() == transaction_id.lower()
        ),
        None,
    )
    if (
        info.transaction_hash.lower() != transaction_id.lower()
        or block.number != info.block_number
        or transaction is None
        or transaction.trigger_contract_addresses
        or len(transaction.native_transfers) != 1
        or info.contract_address is not None
        or info.fee_sun is None
        or type(info.fee_sun) is not int
        or info.fee_sun < 0
    ):
        raise TronExecutionError(
            "Transaction inclusion or native TRX transfer conflicts with the payout"
        )
    transfer = transaction.native_transfers[0]
    if (
        transfer.owner_address != sender_address
        or transfer.recipient_address != recipient_address
        or transfer.amount_sun != amount_base_units
    ):
        raise TronExecutionError(
            "Native TRX transfer does not match the authorized withdrawal"
        )
    if info.block_number > head.number:
        return TronSolidifiedTransfer("pending", info, block, head, None)

    solidified_block = await providers.get_block(
        info.block_number,
        solidified=True,
    )
    solidified_info = await providers.get_transaction_info_if_present(
        transaction_id,
        solidified=True,
    )
    solidified_transaction = next(
        (
            item
            for item in solidified_block.transactions
            if item.transaction_hash.lower() == transaction_id.lower()
        ),
        None,
    )
    if (
        solidified_info is None
        or solidified_info != info
        or solidified_block.block_id != block.block_id
        or solidified_transaction is None
        or solidified_transaction.trigger_contract_addresses
        or solidified_transaction.native_transfers != transaction.native_transfers
    ):
        return TronSolidifiedTransfer("pending", info, block, head, None)
    if not info.succeeded:
        return TronSolidifiedTransfer("failed", info, block, head, None)
    return TronSolidifiedTransfer("confirmed", info, block, head, None)


class TronExecutionCore:
    """Source-agnostic signing and one-shot submission orchestration."""

    def __init__(
        self,
        adapter: TronExecutionAdapter,
        *,
        verifier: TronTransactionVerifier,
    ) -> None:
        self.adapter: TronExecutionAdapter = adapter
        self.verifier: TronTransactionVerifier = verifier

    async def authorize(self, source: TronExecutionSource) -> TronExecutionParameters:
        operation = await self._load_and_validate_identity(source)
        await self.adapter.validate_authorization(operation)
        await self.adapter.validate_financial_reservation_or_approval(operation)
        return operation

    async def _load_and_validate_identity(
        self,
        source: TronExecutionSource,
    ) -> TronExecutionParameters:
        operation = await self.adapter.load_operation(source)
        if operation.source != source:
            raise TronExecutionError("Execution adapter returned a different source")
        if (
            operation.network_key != TRON_MAINNET_NETWORK_KEY
            or operation.contract_address != TRON_MAINNET_USDT_CONTRACT
            or operation.call.network_key != operation.network_key
            or operation.call.contract_address != operation.contract_address
            or operation.amount_base_units != operation.call.amount_base_units
            or operation.recipient_address != operation.call.recipient_address
            or type(operation.amount_base_units) is not int
            or operation.amount_base_units <= 0
        ):
            raise TronExecutionError("Execution parameters are not official Mainnet USDT")
        fingerprint = self.adapter.immutable_fingerprint(operation)
        if fingerprint != operation.fingerprint or len(fingerprint) != 64:
            raise TronExecutionError("Immutable execution fingerprint mismatch")
        return operation

    async def sign(
        self,
        *,
        source: TronExecutionSource,
        signer: TronWithdrawalSigner,
        request: TronSigningRequest,
    ) -> tuple[VerifiedTronSignedTransaction, object]:
        operation = await self.authorize(source)
        authorization = request.authorization
        if (
            authorization.source != source
            or authorization.intent_fingerprint != operation.fingerprint
            or authorization.network_key != operation.network_key
            or authorization.contract_address != operation.contract_address
            or authorization.sender_address != operation.sender_address
            or authorization.recipient_address != operation.recipient_address
            or authorization.amount_base_units != operation.amount_base_units
            or authorization.call != operation.call
            or authorization.maximum_fee_sun != operation.maximum_fee_sun
            or request.call != operation.call
            or request.maximum_fee_sun != operation.maximum_fee_sun
        ):
            raise TronExecutionError("Signing request differs from the authorized source")

        await self.adapter.record_signing_state(operation, authorization)

        async def persist(
            payload: TronSignedPayload,
            verified: VerifiedTronSignedTransaction,
        ) -> object:
            return await self.adapter.persist_signed_transaction(
                operation,
                authorization,
                payload,
                verified,
            )

        async def mark_uncertain() -> None:
            await self.adapter.record_signing_uncertain(
                operation,
                signing_fingerprint(authorization),
            )

        async def mark_manual_review() -> None:
            await self.adapter.record_manual_review(
                operation,
                self._reason_hash(
                    "signed_transaction_invalid",
                    signing_fingerprint(authorization),
                ),
            )

        return await self.sign_once(
            source=source,
            signer=signer,
            authorization=authorization,
            unsigned_transaction=request.unsigned_transaction,
            call=operation.call,
            sender_address=operation.sender_address,
            maximum_fee_sun=operation.maximum_fee_sun,
            verifier=self.verifier,
            persist=persist,
            mark_uncertain=mark_uncertain,
            mark_manual_review=mark_manual_review,
            now_ms=request.now_ms,
        )

    async def broadcast(
        self,
        *,
        source: TronExecutionSource,
        client: TronBroadcastClient,
    ) -> tuple[TronBroadcastResult, TronBroadcastAttempt]:
        operation = await self.authorize(source)
        transaction_id, signed_hash, signed_hex = await self.adapter.signed_transaction(
            operation
        )
        if (
            len(transaction_id) != 64
            or hashlib.sha256(bytes.fromhex(signed_hex)).hexdigest() != signed_hash
        ):
            raise TronExecutionError("Persisted signed transaction identity is invalid")

        async def record_attempt(request_hash: str) -> TronBroadcastAttempt:
            return await self.adapter.record_broadcast_attempt(
                operation,
                transaction_id,
                request_hash,
            )

        async def finish_attempt(
            attempt: TronBroadcastAttempt,
            result: TronBroadcastResult | None,
            uncertain: bool,
            error_code: str | None,
        ) -> None:
            await self.adapter.record_broadcast_result(
                operation,
                attempt,
                result,
                uncertain=uncertain,
                error_code=error_code,
            )

        return await self.broadcast_once(
            source=source,
            network_key=operation.network_key,
            transaction_id=transaction_id,
            signed_transaction_hex=signed_hex,
            client=client,
            record_attempt=record_attempt,
            finish_attempt=finish_attempt,
        )

    async def reconcile(
        self,
        *,
        source: TronExecutionSource,
        providers: TronMainnetProviderPair,
    ) -> str:
        operation = await self._load_and_validate_identity(source)
        await self.adapter.validate_reconciliation_identity(operation)
        transaction_id, signed_hash, signed_hex = await self.adapter.signed_transaction(
            operation
        )
        if (
            len(transaction_id) != 64
            or hashlib.sha256(bytes.fromhex(signed_hex)).hexdigest() != signed_hash
        ):
            raise TronExecutionError("Persisted transaction identity is invalid")
        try:
            proof = await verify_solidified_transfer(
                providers=providers,
                transaction_id=transaction_id,
                sender_address=operation.sender_address,
                recipient_address=operation.recipient_address,
                amount_base_units=operation.amount_base_units,
            )
        except TronProviderDisagreement as exc:
            await self.adapter.record_manual_review(
                operation,
                self._reason_hash("provider_disagreement", str(exc)),
            )
            return "manual_review"
        except TronExecutionError as exc:
            await self.adapter.record_manual_review(
                operation,
                self._reason_hash("chain_evidence_mismatch", str(exc)),
            )
            return "manual_review"
        if proof.outcome == "pending":
            await self.adapter.record_reconciliation_pending(
                operation,
                transaction_id,
            )
            return "pending"
        await self.adapter.apply_settlement(operation, transaction_id, proof)
        return proof.outcome

    @staticmethod
    def _reason_hash(reason: str, detail: str) -> str:
        return hashlib.sha256(f"{reason}:{detail}".encode()).hexdigest()

    @staticmethod
    async def sign_once(
        *,
        source: TronExecutionSource,
        signer: TronWithdrawalSigner,
        authorization: TronSigningAuthorization,
        unsigned_transaction: Mapping[str, object],
        call: TronTransferCall,
        sender_address: str,
        maximum_fee_sun: int,
        verifier: TronTransactionVerifier,
        persist: Callable[
            [TronSignedPayload, VerifiedTronSignedTransaction],
            Awaitable[PersistedT],
        ],
        mark_uncertain: Callable[[], Awaitable[None]],
        mark_manual_review: Callable[[], Awaitable[None]],
        now_ms: int | None = None,
    ) -> tuple[VerifiedTronSignedTransaction, PersistedT]:
        if (
            authorization.source != source
            or authorization.network_key != call.network_key
            or authorization.contract_address != call.contract_address
            or authorization.sender_address != sender_address
            or authorization.recipient_address != call.recipient_address
            or authorization.amount_base_units != call.amount_base_units
            or authorization.call != call
            or authorization.maximum_fee_sun != maximum_fee_sun
        ):
            raise TronExecutionError("Signing authorization does not match its typed source")
        try:
            payload = await signer.sign_transaction(
                authorization=authorization,
                unsigned_transaction=unsigned_transaction,
            )
        except (TimeoutError, OSError) as exc:
            await mark_uncertain()
            raise TronExecutionUncertain(
                "Signer outcome is uncertain; signing must not be repeated"
            ) from exc
        except Exception as exc:
            await mark_uncertain()
            raise TronExecutionUncertain(
                "Signer outcome is uncertain; signing must not be repeated"
            ) from exc

        try:
            verified = verifier.verify(
                signed_transaction_hex=payload.signed_transaction_hex,
                owner_address=sender_address,
                call=call,
                maximum_fee_sun=maximum_fee_sun,
                expected_unsigned_transaction_hash=authorization.unsigned_transaction_hash,
                now_ms=now_ms,
            )
            persisted = await persist(payload, verified)
        except Exception:
            await mark_manual_review()
            raise
        return verified, persisted

    @staticmethod
    async def broadcast_once(
        *,
        source: TronExecutionSource,
        network_key: str,
        transaction_id: str,
        signed_transaction_hex: str,
        client: TronBroadcastClient,
        record_attempt: Callable[[str], Awaitable[PersistedT]],
        finish_attempt: Callable[
            [PersistedT, TronBroadcastResult | None, bool, str | None],
            Awaitable[None],
        ],
    ) -> tuple[TronBroadcastResult, PersistedT]:
        if not isinstance(source, (CustomerWithdrawalSource, TreasuryPayoutSource)):
            raise TypeError("Unsupported TRON execution source")
        request_hash = hashlib.sha256(
            signed_transaction_hex.encode("ascii")
        ).hexdigest()
        attempt = await record_attempt(request_hash)
        try:
            result = await client.broadcast_transaction(
                signed_transaction_hex=signed_transaction_hex,
                network_key=network_key,
                transaction_id=transaction_id,
                idempotency_key=transaction_id,
                request_fingerprint=request_hash,
            )
        except (TimeoutError, OSError) as exc:
            await finish_attempt(attempt, None, True, "provider_timeout")
            raise TronExecutionUncertain(
                "Broadcast outcome is uncertain; it will not be resubmitted and "
                "must be reconciled by durable transaction identity"
            ) from exc
        except Exception as exc:
            await finish_attempt(attempt, None, True, "provider_error")
            raise TronExecutionUncertain(
                "Broadcast outcome is uncertain; it will not be resubmitted and "
                "must be reconciled by durable transaction identity"
            ) from exc

        if (
            not isinstance(result, TronBroadcastResult)
            or type(result.accepted) is not bool
            or not isinstance(result.response_evidence, str)
            or len(result.response_evidence) > 1024
            or result.outcome not in {"accepted", "rejected", "uncertain"}
            or result.accepted != (result.outcome == "accepted")
        ):
            await finish_attempt(attempt, None, True, "malformed_provider_response")
            raise TronExecutionUncertain("Malformed broadcast response requires reconciliation")
        accepted = result.outcome == "accepted"
        identity_matches = (
            result.transaction_id is not None
            and result.transaction_id.lower() == transaction_id
        )
        await finish_attempt(
            attempt,
            result,
            not accepted or not identity_matches,
            None
            if accepted and identity_matches
            else (
                "provider_rejected"
                if result.outcome == "rejected" and identity_matches
                else "provider_identity_mismatch"
            ),
        )
        if not accepted or not identity_matches:
            raise TronExecutionUncertain(
                "Broadcast was rejected or uncertain; reconcile the durable transaction "
                "identity before taking any further action"
            )
        return result, attempt


def signing_fingerprint(authorization: TronSigningAuthorization) -> str:
    source_type: str
    source_id: UUID
    if isinstance(authorization.source, CustomerWithdrawalSource):
        source_type = "customer_withdrawal"
        source_id = authorization.source.intent_id
    elif isinstance(authorization.source, TreasuryPayoutSource):
        source_type = "treasury_payout"
        source_id = authorization.source.fee_payout_id
    else:
        raise TypeError("Unsupported TRON execution source")
    value = {
        "source_type": source_type,
        "source_id": str(source_id),
        "intent_id": str(authorization.intent_id),
        "intent_fingerprint": authorization.intent_fingerprint,
        "unsigned_transaction_hash": authorization.unsigned_transaction_hash,
        "network_key": authorization.network_key,
        "contract_address": authorization.contract_address,
        "sender_address": authorization.sender_address,
        "recipient_address": authorization.recipient_address,
        "amount_base_units": authorization.amount_base_units,
        "call_payload_hash": hashlib.sha256(
            (
                authorization.call.calldata
                if not isinstance(authorization.call, TronNativeCall)
                else (
                    f"{authorization.call.recipient_address}:"
                    f"{authorization.call.amount_base_units}"
                )
            ).encode("ascii")
        ).hexdigest(),
        "maximum_fee_sun": authorization.maximum_fee_sun,
    }
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
