from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from google.protobuf.message import DecodeError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tronpy.proto.transaction import calculate_txid_from_raw_data

from app.blockchain.adapters.tron_mainnet_readonly import TronMainnetProviderPair
from app.blockchain.adapters.tron_withdrawal_resources import (
    ReadOnlyTronResourceProvider,
)
from app.core import financial_execution
from app.core.config import Settings
from app.core.security import KeyVault
from app.core.treasury_infrastructure import approved_infrastructure_matches
from app.database.models import (
    BingxPayoutDestinationVersion,
    FeePayout,
    FeePayoutOutbox,
    SupportedNetwork,
    SupportedToken,
    TreasuryAccount,
    TreasuryAddressVerification,
    TreasuryCrossNetworkClearing,
    TreasuryCustodyRecord,
    TreasuryLiquidityReservation,
    TreasurySettlementIntent,
    TreasurySignerIdentity,
    TreasuryTronPayoutExecution,
    TreasuryTrxFeeReservation,
)
from app.services.bingx_destination_approval import (
    BingxDestinationApprovalService,
)
from app.services.financial_ledger_service import FinancialLedgerService
from app.services.treasury_intent_service import TreasuryIntentService
from app.services.treasury_liquidity import (
    TreasuryLiquidityError,
    TreasuryLiquidityService,
)
from app.services.tron_execution_core import (
    TreasuryPayoutSource,
    TronBroadcastAttempt,
    TronBroadcastClient,
    TronBroadcastResult,
    TronExecutionCore,
    TronExecutionError,
    TronExecutionParameters,
    TronExecutionSource,
    TronSignedPayload,
    TronSigningAuthorization,
    TronSigningRequest,
    TronSolidifiedTransfer,
    TronTransactionVerifier,
    VerifiedTronSignedTransaction,
    signing_fingerprint,
)
from app.services.tron_treasury_payout import (
    TreasuryTronPayoutError,
    TreasuryTronPayoutLifecycleService,
)
from app.services.tron_wallet import validate_tron_address
from app.services.tron_withdrawal import (
    TronResourceEstimate,
    TronTrc20Call,
    TronTrc20ResourceEstimator,
    TronTrc20TransactionBuilder,
    TronWithdrawalError,
)
from app.services.tron_withdrawal_broadcaster import (
    UnavailableTronBroadcastClient,
)
from app.services.tron_withdrawal_signing import (
    TronSignedTransactionVerifier,
    TronSignerUnavailable,
    TronUnsignedTransactionProvider,
    TronWithdrawalSigner,
    UnavailableTronWithdrawalSigner,
)


class TreasuryPayoutExecutionError(RuntimeError):
    """Treasury payout execution could not be authorized safely."""


@dataclass(frozen=True)
class _TreasuryContext:
    execution: TreasuryTronPayoutExecution
    payout: FeePayout
    outbox: FeePayoutOutbox
    intent: TreasurySettlementIntent
    destination: BingxPayoutDestinationVersion
    network: SupportedNetwork
    token: SupportedToken
    treasury: TreasuryAccount
    call_fingerprint: str


class TreasuryPayoutExecutionAdapter:
    """Treasury source adapter for the shared TRON execution core."""

    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        *,
        signer: TronWithdrawalSigner | None = None,
        unsigned_transaction_provider: TronUnsignedTransactionProvider | None = None,
        resource_provider: ReadOnlyTronResourceProvider | None = None,
        broadcast_client: TronBroadcastClient | None = None,
        verifier: TronTransactionVerifier | None = None,
        admin_ids: set[int] | frozenset[int] | None = None,
    ) -> None:
        self.session = session
        self.settings = settings
        self.signer = signer or UnavailableTronWithdrawalSigner()
        self.unsigned_transaction_provider = unsigned_transaction_provider
        self.resource_provider = resource_provider
        self.broadcast_client = broadcast_client or UnavailableTronBroadcastClient()
        self.verifier = verifier or TronSignedTransactionVerifier()
        self.lifecycle = TreasuryTronPayoutLifecycleService(
            session,
            admin_ids=admin_ids,
            settings=settings,
        )
        self.core = TronExecutionCore(self, verifier=self.verifier)

    async def sign(self, *, payout_id: UUID) -> TreasuryTronPayoutExecution:
        financial_execution.assert_financial_execution_allowed(
            "Treasury TRON payout signing"
        )
        if (
            not self.settings.treasury_signing_enabled
            or self.settings.treasury_signing_mode == "disabled"
            or isinstance(self.signer, UnavailableTronWithdrawalSigner)
        ):
            raise TronSignerUnavailable("Treasury TRON signing is disabled or unavailable")
        if self.resource_provider is None:
            raise TreasuryPayoutExecutionError(
                "Treasury TRON resource provider is not configured"
            )
        if self.unsigned_transaction_provider is None:
            raise TreasuryPayoutExecutionError(
                "Treasury unsigned transaction provider is not configured"
            )
        if self.settings.tron_withdrawal_max_fee_sun <= 0:
            raise TreasuryPayoutExecutionError(
                "Treasury TRON execution requires a positive fee cap"
            )

        source = TreasuryPayoutSource(fee_payout_id=payout_id)
        context = await self._load_context(
            source,
            require_current_approval=True,
            require_active_custody=True,
        )
        call = self._build_call(context)
        sender = self._sender(context)
        snapshot = await self.resource_provider.snapshot_for_transfer(
            call=call,
            sender_address=sender,
            maximum_fee_sun=self.settings.tron_withdrawal_max_fee_sun,
        )
        estimate = TronTrc20ResourceEstimator.estimate(
            snapshot,
            maximum_fee_sun=self.settings.tron_withdrawal_max_fee_sun,
            maximum_age_seconds=self.settings.tron_withdrawal_resource_max_age_seconds,
            now=datetime.now(UTC),
        )
        if (
            estimate.sender_trx_balance_sun is None
            or estimate.sender_trx_balance_sun < estimate.maximum_fee_sun
            or estimate.chain_parameters_hash is None
            or re.fullmatch(r"[0-9a-f]{64}", estimate.chain_parameters_hash) is None
        ):
            raise TreasuryPayoutExecutionError(
                "Treasury lacks verified TRX balance or chain-parameter evidence"
            )
        unsigned_transaction = (
            await self.unsigned_transaction_provider.unsigned_transaction_for_transfer(
                call=call,
                sender_address=sender,
                maximum_fee_sun=estimate.maximum_fee_sun,
            )
        )
        try:
            TronTrc20TransactionBuilder.validate_unsigned_transaction(
                unsigned_transaction,
                owner_address=sender,
                call=call,
                maximum_fee_sun=estimate.maximum_fee_sun,
            )
        except TronWithdrawalError as exc:
            raise TreasuryPayoutExecutionError(
                "Treasury unsigned transaction failed local validation"
            ) from exc
        unsigned_hash = calculate_txid_from_raw_data(
            unsigned_transaction["raw_data"]
        )
        operation = self._operation_from_context(
            context,
            maximum_fee_sun=estimate.maximum_fee_sun,
        )
        authorization = TronSigningAuthorization(
            source=source,
            intent_id=context.intent.id,
            intent_fingerprint=operation.fingerprint,
            unsigned_transaction_hash=unsigned_hash,
            network_key=operation.network_key,
            contract_address=operation.contract_address,
            sender_address=operation.sender_address,
            recipient_address=operation.recipient_address,
            amount_base_units=operation.amount_base_units,
            call=operation.call,
            maximum_fee_sun=estimate.maximum_fee_sun,
        )
        request = TronSigningRequest(
            authorization=authorization,
            unsigned_transaction=unsigned_transaction,
            call=operation.call,
            maximum_fee_sun=estimate.maximum_fee_sun,
        )
        await self._begin_destination_validation(
            context.execution.id,
            estimate,
            unsigned_hash,
        )
        await self.core.sign(
            source=source,
            signer=self.signer,
            request=request,
        )
        execution = await self.session.get(
            TreasuryTronPayoutExecution,
            context.execution.id,
        )
        if execution is None:
            raise LookupError("Treasury TRON payout execution disappeared after signing")
        return execution

    async def broadcast(self, *, payout_id: UUID) -> str:
        financial_execution.assert_financial_execution_allowed(
            "Treasury TRON payout broadcast"
        )
        if not self.settings.treasury_signing_enabled:
            raise TreasuryPayoutExecutionError(
                "Treasury TRON execution is disabled"
            )
        result, _ = await self.core.broadcast(
            source=TreasuryPayoutSource(fee_payout_id=payout_id),
            client=self.broadcast_client,
        )
        if result.transaction_id is None:
            raise TronExecutionError("Accepted broadcast has no transaction identity")
        return result.transaction_id

    async def reconcile(
        self,
        *,
        payout_id: UUID,
        providers: TronMainnetProviderPair,
    ) -> str:
        return await self.core.reconcile(
            source=TreasuryPayoutSource(fee_payout_id=payout_id),
            providers=providers,
        )

    async def load_operation(
        self,
        source: TronExecutionSource,
    ) -> TronExecutionParameters:
        if not isinstance(source, TreasuryPayoutSource):
            raise TreasuryPayoutExecutionError(
                "Treasury adapter requires TreasuryPayoutSource"
            )
        context = await self._load_context(source)
        estimate = context.execution.resource_estimate
        maximum_fee_sun = (
            estimate.get("maximum_fee_sun")
            if isinstance(estimate, dict)
            else None
        )
        if type(maximum_fee_sun) is not int or maximum_fee_sun <= 0:
            raise TreasuryPayoutExecutionError(
                "Treasury payout has no valid persisted fee estimate"
            )
        call = self._build_call(context)
        sender = self._sender(context)
        return TronExecutionParameters(
            source=source,
            fingerprint=self._execution_fingerprint(context),
            network_key=context.network.key,
            contract_address=self._contract_address(context),
            sender_address=sender,
            recipient_address=call.recipient_address,
            amount_base_units=call.amount_base_units,
            call=call,
            maximum_fee_sun=maximum_fee_sun,
            source_fingerprint=context.execution.source_fingerprint,
        )

    def immutable_fingerprint(self, operation: TronExecutionParameters) -> str:
        if (
            not isinstance(operation.source, TreasuryPayoutSource)
            or operation.source_fingerprint is None
        ):
            return ""
        return self._hash_execution_identity(
            operation.source_fingerprint,
            operation.sender_address,
        )

    async def validate_authorization(
        self,
        operation: TronExecutionParameters,
    ) -> None:
        await self._validate_bound_context(
            operation,
            require_current_approval=True,
            require_active_custody=False,
        )

    async def validate_financial_reservation_or_approval(
        self,
        operation: TronExecutionParameters,
    ) -> None:
        await self._validate_bound_context(
            operation,
            require_current_approval=True,
            require_active_custody=True,
        )
        context = await self._load_context(
            self._source(operation),
            require_current_approval=True,
            require_active_custody=True,
        )
        try:
            await TreasuryLiquidityService(self.session).require_reserved(
                execution_id=context.execution.id,
                treasury_account_id=context.treasury.id,
                network_id=context.network.id,
                asset_token_id=context.token.id,
                amount_base_units=operation.amount_base_units,
            )
        except TreasuryLiquidityError as exc:
            raise TreasuryPayoutExecutionError(str(exc)) from exc

    async def validate_reconciliation_identity(
        self,
        operation: TronExecutionParameters,
    ) -> None:
        await self._validate_bound_context(
            operation,
            require_current_approval=False,
            require_active_custody=False,
        )

    async def record_signing_state(
        self,
        operation: TronExecutionParameters,
        authorization: TronSigningAuthorization,
    ) -> None:
        context = await self._load_context(
            self._source(operation),
            require_current_approval=True,
            require_active_custody=True,
        )
        try:
            await TreasuryLiquidityService(self.session).require_reserved(
                execution_id=context.execution.id,
                treasury_account_id=context.treasury.id,
                network_id=context.network.id,
                asset_token_id=context.token.id,
                amount_base_units=operation.amount_base_units,
                lock=True,
            )
        except TreasuryLiquidityError as exc:
            raise TreasuryPayoutExecutionError(str(exc)) from exc
        if (
            authorization.intent_id != context.intent.id
            or authorization.intent_fingerprint != operation.fingerprint
        ):
            raise TreasuryPayoutExecutionError(
                "Treasury signing authorization does not match the approved intent"
            )
        async with self.session.begin_nested():
            execution = await self._lock_execution(context.execution.id)
            if execution.status != "destination_validating":
                raise TreasuryPayoutExecutionError(
                    "Treasury payout is not in destination validation"
                )
            execution.status = "signing"
            await self._audit_transition(
                execution,
                from_state="destination_validating",
                to_state="signing",
                event_type="destination_validated",
                evidence={
                    "intent_id": str(context.intent.id),
                    "signing_fingerprint": signing_fingerprint(authorization),
                },
                idempotency_key=f"sign-start:{execution.id}",
            )
            await self.session.commit()

    async def signed_transaction(
        self,
        operation: TronExecutionParameters,
    ) -> tuple[str, str, str]:
        context = await self._load_context(self._source(operation))
        execution = context.execution
        if (
            not execution.encrypted_signed_transaction
            or not execution.transaction_id
            or not execution.signed_transaction_hash
            or not execution.unsigned_transaction_hash
            or execution.signer_id is None
            or execution.signing_request_fingerprint is None
        ):
            raise TreasuryPayoutExecutionError(
                "Treasury payout has no complete durable signed transaction"
            )
        signed_hex = KeyVault(self.settings).decrypt(
            execution.encrypted_signed_transaction
        )
        verified = self._verify_persisted_transaction(
            context,
            signed_hex,
            execution.unsigned_transaction_hash,
        )
        if (
            verified.transaction_id != execution.transaction_id
            or verified.signed_transaction_hash != execution.signed_transaction_hash
            or verified.signer_address != self._sender(context)
        ):
            raise TreasuryPayoutExecutionError(
                "Persisted Treasury signed transaction identity is inconsistent"
            )
        return (
            verified.transaction_id,
            verified.signed_transaction_hash,
            verified.signed_transaction_hex,
        )

    async def persist_signed_transaction(
        self,
        operation: TronExecutionParameters,
        authorization: TronSigningAuthorization,
        payload: TronSignedPayload,
        verified: VerifiedTronSignedTransaction,
    ) -> TreasuryTronPayoutExecution:
        context = await self._load_context(
            self._source(operation),
            require_current_approval=True,
            require_active_custody=True,
        )
        signer_identity = await self._active_signer(context)
        if (
            payload.signer_id != signer_identity.external_signer_id
            or payload.signer_id != self.signer.signer_id
            or verified.signer_address != self._sender(context)
            or verified.unsigned_transaction_hash
            != authorization.unsigned_transaction_hash
            or authorization.intent_id != context.intent.id
            or authorization.intent_fingerprint != operation.fingerprint
            or not isinstance(context.execution.resource_estimate, dict)
            or context.execution.resource_estimate.get("transaction_fingerprint")
            != verified.unsigned_transaction_hash
        ):
            raise TreasuryPayoutExecutionError(
                "Signed Treasury transaction is not bound to the approved signer and payout"
            )
        ciphertext = KeyVault(self.settings).encrypt(
            verified.signed_transaction_hex
        )
        async with self.session.begin_nested():
            execution = await self._lock_execution(context.execution.id)
            if (
                execution.status != "signing"
                or execution.transaction_id is not None
                or execution.signed_transaction_hash is not None
                or execution.encrypted_signed_transaction is not None
            ):
                raise TreasuryPayoutExecutionError(
                    "Treasury payout has already been signed or left signing state"
                )
            execution.unsigned_transaction_hash = verified.unsigned_transaction_hash
            execution.transaction_id = verified.transaction_id
            execution.signed_transaction_hash = verified.signed_transaction_hash
            execution.signing_request_fingerprint = signing_fingerprint(authorization)
            execution.signer_id = payload.signer_id
            execution.encrypted_signed_transaction = ciphertext
            execution.status = "signed"
            await self._audit_transition(
                execution,
                from_state="signing",
                to_state="signed",
                event_type="signed",
                evidence={
                    "transaction_id": verified.transaction_id,
                    "signed_transaction_hash": verified.signed_transaction_hash,
                    "signer_id": payload.signer_id,
                },
                idempotency_key=f"signed:{execution.id}",
            )
            await self.session.commit()
        return execution

    async def record_signing_uncertain(
        self,
        operation: TronExecutionParameters,
        evidence_hash: str,
    ) -> None:
        await self._set_manual_state(
            operation,
            target_status="uncertain",
            event_type="signing_uncertain",
            evidence_hash=evidence_hash,
        )

    async def record_broadcast_attempt(
        self,
        operation: TronExecutionParameters,
        transaction_id: str,
        request_hash: str,
    ) -> TronBroadcastAttempt:
        context = await self._load_context(
            self._source(operation),
            require_current_approval=True,
            require_active_custody=True,
        )
        if (
            context.execution.transaction_id != transaction_id
            or re.fullmatch(r"[0-9a-f]{64}", request_hash) is None
        ):
            raise TreasuryPayoutExecutionError(
                "Treasury broadcast request does not match the persisted transaction"
            )
        async with self.session.begin_nested():
            execution = await self._lock_execution(context.execution.id)
            if execution.status != "signed" or execution.broadcast_attempt_count != 0:
                raise TreasuryPayoutExecutionError(
                    "Treasury payout already has a broadcast attempt"
                )
            execution.broadcast_attempt_count = 1
            execution.broadcast_status = "started"
            execution.broadcast_request_hash = request_hash
            execution.broadcast_started_at = datetime.now(UTC)
            execution.status = "submitted"
            await self._audit_transition(
                execution,
                from_state="signed",
                to_state="submitted",
                event_type="broadcast_started",
                evidence={
                    "transaction_id": transaction_id,
                    "request_hash": request_hash,
                },
                idempotency_key=f"broadcast-start:{execution.id}",
            )
            await self.session.commit()
        return TronBroadcastAttempt(
            source=operation.source,
            transaction_id=transaction_id,
            request_hash=request_hash,
        )

    async def record_broadcast_result(
        self,
        operation: TronExecutionParameters,
        attempt: TronBroadcastAttempt,
        result: TronBroadcastResult | None,
        *,
        uncertain: bool,
        error_code: str | None,
    ) -> None:
        if (
            attempt.source != operation.source
            or not isinstance(uncertain, bool)
            or (error_code is not None and not error_code.strip())
        ):
            raise TreasuryPayoutExecutionError(
                "Treasury broadcast result is not bound to its durable attempt"
            )
        response_hash = (
            hashlib.sha256(
                json.dumps(
                    {
                        "accepted": result.accepted,
                        "outcome": result.outcome,
                        "transaction_id": result.transaction_id,
                        "response_evidence": result.response_evidence,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            if result is not None
            else None
        )
        async with self.session.begin_nested():
            execution = await self._lock_execution_for_source(self._source(operation))
            if (
                execution.status != "submitted"
                or execution.broadcast_status != "started"
                or execution.broadcast_attempt_count != 1
                or execution.transaction_id != attempt.transaction_id
                or execution.broadcast_request_hash != attempt.request_hash
            ):
                raise TreasuryPayoutExecutionError(
                    "Treasury broadcast attempt changed unexpectedly"
                )
            previous = execution.status
            if result is not None and result.outcome == "rejected":
                execution.status = "uncertain"
                execution.broadcast_status = "rejected"
                event_type = "broadcast_uncertain"
                target_state = "uncertain"
            elif uncertain:
                execution.status = "uncertain"
                execution.broadcast_status = "uncertain"
                event_type = "broadcast_uncertain"
                target_state = "uncertain"
            else:
                execution.broadcast_status = "accepted"
                event_type = "broadcast_accepted"
                target_state = "submitted"
            execution.broadcast_response_hash = response_hash
            execution.broadcast_finished_at = datetime.now(UTC)
            await self._audit_transition(
                execution,
                from_state=previous,
                to_state=target_state,
                event_type=event_type,
                evidence={
                    "transaction_id": attempt.transaction_id,
                    "request_hash": attempt.request_hash,
                    "response_hash": response_hash,
                    "error_code": error_code,
                },
                idempotency_key=f"broadcast-result:{execution.id}",
            )
            await self.session.commit()

    async def apply_settlement(
        self,
        operation: TronExecutionParameters,
        transaction_id: str,
        evidence: TronSolidifiedTransfer,
    ) -> None:
        context = await self._load_context(self._source(operation))
        if (
            evidence.transaction_info is None
            or evidence.block is None
            or context.execution.transaction_id != transaction_id
        ):
            raise TreasuryPayoutExecutionError(
                "Solidified Treasury payout evidence is incomplete"
            )
        if evidence.outcome == "failed":
            await self._set_manual_state(
                operation,
                target_status="failed",
                event_type="execution_failed",
                evidence_hash=self._evidence_hash(
                    "failed",
                    transaction_id,
                    evidence.block.block_id,
                ),
            )
            return
        if evidence.outcome != "confirmed":
            raise TreasuryPayoutExecutionError(
                "Pending Treasury payout evidence cannot be settled"
            )
        actual_fee_sun = evidence.transaction_info.fee_sun
        if actual_fee_sun is None:
            await self.record_manual_review(
                operation,
                self._evidence_hash(
                    "missing-actual-network-fee",
                    transaction_id,
                    evidence.block.block_id,
                ),
            )
            return
        transfer = evidence.transfer_event
        if transfer is None:
            raise TreasuryPayoutExecutionError(
                "Solidified successful transaction has no Transfer event"
            )
        if (
            transfer.transaction_hash.lower() != transaction_id.lower()
            or transfer.sender != operation.sender_address
            or transfer.recipient != operation.recipient_address
            or transfer.amount_base_units != operation.amount_base_units
        ):
            raise TreasuryPayoutExecutionError(
                "Solidified Transfer event differs from the Treasury payout"
            )
        digest = self._evidence_hash(
            "confirmed",
            transaction_id,
            evidence.block.block_id,
            transfer.sender,
            transfer.recipient,
            str(transfer.amount_base_units),
            str(actual_fee_sun),
        )
        async with self.session.begin_nested():
            execution = await self._lock_execution_for_source(self._source(operation))
            if execution.status == "chain_confirmed":
                if execution.transaction_id != transaction_id:
                    raise TreasuryPayoutExecutionError(
                        "Treasury payout was confirmed with another transaction identity"
                    )
                await FinancialLedgerService(self.session).settle_treasury_fee_payout(
                    execution_id=execution.id,
                    transaction_id=transaction_id,
                    amount_base_units=operation.amount_base_units,
                    block_number=evidence.block.number,
                    block_id=evidence.block.block_id,
                    evidence_hash=digest,
                    actual_fee_sun=actual_fee_sun,
                    fee_evidence_hash=digest,
                )
                await self.session.commit()
                return
            if execution.status not in {"submitted", "uncertain"}:
                raise TreasuryPayoutExecutionError(
                    "Treasury payout is not eligible for chain settlement"
                )
            await FinancialLedgerService(self.session).settle_treasury_fee_payout(
                execution_id=execution.id,
                transaction_id=transaction_id,
                amount_base_units=operation.amount_base_units,
                block_number=evidence.block.number,
                block_id=evidence.block.block_id,
                evidence_hash=digest,
                actual_fee_sun=actual_fee_sun,
                fee_evidence_hash=digest,
            )
            previous = execution.status
            execution.status = "chain_confirmed"
            execution.chain_confirmed_at = datetime.now(UTC)
            await self._audit_transition(
                execution,
                from_state=previous,
                to_state="chain_confirmed",
                event_type="chain_confirmed",
                evidence={
                    "transaction_id": transaction_id,
                    "solidified_block_id": evidence.block.block_id,
                    "transfer_event_hash": digest,
                },
                idempotency_key=f"chain-confirmed:{execution.id}",
            )
            await self.session.commit()

    async def record_reconciliation_pending(
        self,
        operation: TronExecutionParameters,
        transaction_id: str,
    ) -> None:
        execution = await self._lock_execution_for_source(self._source(operation))
        if execution.transaction_id != transaction_id:
            raise TreasuryPayoutExecutionError(
                "Pending reconciliation refers to a different transaction"
            )
        await self.session.commit()

    async def record_manual_review(
        self,
        operation: TronExecutionParameters,
        reason_hash: str,
    ) -> None:
        await self._set_manual_state(
            operation,
            target_status="manual_review",
            event_type="manual_review",
            evidence_hash=reason_hash,
        )

    async def _prepare_resource_estimate(
        self,
        context: _TreasuryContext,
        estimate: TronResourceEstimate,
        transaction_fingerprint: str,
    ) -> None:
        async with self.session.begin_nested():
            execution = await self._lock_execution(context.execution.id)
            if execution.status != "approved":
                raise TreasuryPayoutExecutionError(
                    "Only an approved Treasury payout can begin destination validation"
                )
            estimate_json: dict[str, object] = {
                key: value for key, value in estimate.as_json().items()
            }
            execution.resource_estimate = estimate_json
            execution.status = "destination_validating"
            await self._audit_transition(
                execution,
                from_state="approved",
                to_state="destination_validating",
                event_type="destination_validation_started",
                evidence={
                    "provider_id": estimate.provider_id,
                    "observed_at": estimate.observed_at.isoformat(),
                    "maximum_fee_sun": estimate.maximum_fee_sun,
                    "transaction_fingerprint": transaction_fingerprint,
                },
                idempotency_key=f"destination-validation:{execution.id}",
            )
            await self.session.commit()

    async def _begin_destination_validation(
        self,
        execution_id: UUID,
        estimate: TronResourceEstimate,
        transaction_fingerprint: str,
    ) -> None:
        if re.fullmatch(r"[0-9a-f]{64}", transaction_fingerprint) is None:
            raise TreasuryPayoutExecutionError(
                "Treasury unsigned transaction fingerprint is invalid"
            )
        context = await self._load_context(
            await self._source_for_execution(execution_id),
            require_current_approval=True,
            require_active_custody=True,
        )
        await self._prepare_resource_estimate(
            context,
            estimate,
            transaction_fingerprint=transaction_fingerprint,
        )

    async def _load_context(
        self,
        source: TreasuryPayoutSource,
        *,
        require_current_approval: bool = False,
        require_active_custody: bool = False,
    ) -> _TreasuryContext:
        if not isinstance(source, TreasuryPayoutSource):
            raise TreasuryPayoutExecutionError(
                "Treasury adapter requires TreasuryPayoutSource"
            )
        execution, payout, outbox = await self.lifecycle._load_locked(
            source.fee_payout_id
        )
        if execution.status not in {
            "approved",
            "destination_validating",
            "signing",
            "signed",
            "submitted",
            "uncertain",
            "chain_confirmed",
            "exchange_pending",
            "exchange_chain_confirmed",
        }:
            raise TreasuryPayoutExecutionError(
                "Treasury payout is not in an executable or reconcilable state"
            )
        if (
            outbox.status not in {"pending", "processing", "completed"}
            or outbox.release_evidence_hash is None
        ):
            raise TreasuryPayoutExecutionError(
                "Treasury payout requires explicit outbox release evidence"
            )
        clearing = await self.session.scalar(
            select(TreasuryCrossNetworkClearing)
            .where(
                TreasuryCrossNetworkClearing.destination_execution_id
                == execution.id
            )
            .with_for_update()
        )
        usdt_reservation = await self.session.scalar(
            select(TreasuryLiquidityReservation)
            .where(TreasuryLiquidityReservation.execution_id == execution.id)
            .with_for_update()
        )
        trx_reservation = await self.session.scalar(
            select(TreasuryTrxFeeReservation)
            .where(TreasuryTrxFeeReservation.execution_id == execution.id)
            .with_for_update()
        )
        if (
            clearing is None
            or clearing.reconciliation_status
            not in {"BACKED", "PAYOUT_PENDING", "SETTLED"}
            or clearing.backing_reservation_id is None
            or clearing.network_fee_reservation_id is None
            or usdt_reservation is None
            or usdt_reservation.id != clearing.backing_reservation_id
            or trx_reservation is None
            or trx_reservation.id != clearing.network_fee_reservation_id
        ):
            raise TreasuryPayoutExecutionError(
                "Treasury payout requires verified clearing and both liquidity reserves"
            )
        settled_execution = execution.status in {
            "chain_confirmed",
            "exchange_pending",
            "exchange_chain_confirmed",
        }
        expected_reservation_status = "settled" if settled_execution else "reserved"
        if (
            usdt_reservation.status != expected_reservation_status
            or trx_reservation.status != expected_reservation_status
        ):
            raise TreasuryPayoutExecutionError(
                "Treasury payout liquidity reservations do not match its chain state"
            )
        intent = await self.session.get(
            TreasurySettlementIntent,
            execution.treasury_intent_id,
        )
        destination = await self.session.get(
            BingxPayoutDestinationVersion,
            payout.destination_version_id,
        )
        if intent is None or destination is None:
            raise TreasuryPayoutExecutionError(
                "Treasury approval or destination version is missing"
            )
        network = await self.session.get(SupportedNetwork, destination.network_id)
        token = await self.session.get(SupportedToken, destination.asset_token_id)
        treasury = await self.session.get(TreasuryAccount, intent.treasury_account_id)
        if (
            network is None
            or token is None
            or token.contract_address is None
            or treasury is None
        ):
            raise TreasuryPayoutExecutionError(
                "Treasury payout network, token, or custody account is missing"
            )
        self.lifecycle._validate_mainnet_identity(network, token)
        try:
            await self.lifecycle._validate_fee_payout_source(
                payout=payout,
                destination=destination,
                network=network,
                destination_token=token,
                allow_reconciled=execution.status
                in {"chain_confirmed", "exchange_pending", "exchange_chain_confirmed"},
            )
        except TreasuryTronPayoutError as exc:
            raise TreasuryPayoutExecutionError(str(exc)) from exc
        if (
            execution.source_fingerprint
            != self.lifecycle._source_fingerprint(
                payout=payout,
                treasury_intent=intent,
            )
            or intent.status != "approved"
            or intent.destination_address != destination.destination_address
            or intent.network_id != destination.network_id
            or intent.asset_token_id != destination.asset_token_id
            or self.lifecycle._base_units(intent.amount_base_units)
            != self.lifecycle._base_units(payout.amount_base_units)
            or treasury.network_id != network.id
            or treasury.asset_token_id != token.id
            or execution.treasury_sender_address is None
            or treasury.address != execution.treasury_sender_address
        ):
            raise TreasuryPayoutExecutionError(
                "Treasury payout immutable approval identity no longer matches"
            )
        try:
            sender = validate_tron_address(execution.treasury_sender_address)
            recipient = validate_tron_address(destination.destination_address)
        except ValueError as exc:
            raise TreasuryPayoutExecutionError(
                "Treasury sender or destination is not a canonical TRON address"
            ) from exc
        if (
            sender != execution.treasury_sender_address
            or recipient != destination.destination_address
        ):
            raise TreasuryPayoutExecutionError(
                "Treasury sender or destination is not canonically encoded"
            )

        if require_current_approval:
            if destination.status != "active":
                raise TreasuryPayoutExecutionError(
                    "Approved Treasury destination is no longer active"
                )
            try:
                await BingxDestinationApprovalService(
                    self.session
                ).require_current_approvals(destination, lock=True)
                await TreasuryIntentService(
                    self.session
                ).require_current_approvals(
                    intent,
                    lock=True,
                    minimum_approvers=2,
                    eligible_actors=self.lifecycle.admin_actors,
                )
            except (RuntimeError, ValueError) as exc:
                raise TreasuryPayoutExecutionError(
                    "Treasury destination or two-person approval is no longer valid"
                ) from exc
        if require_active_custody:
            await self._active_signer(
                _TreasuryContext(
                    execution=execution,
                    payout=payout,
                    outbox=outbox,
                    intent=intent,
                    destination=destination,
                    network=network,
                    token=token,
                    treasury=treasury,
                    call_fingerprint="",
                )
            )
        return _TreasuryContext(
            execution=execution,
            payout=payout,
            outbox=outbox,
            intent=intent,
            destination=destination,
            network=network,
            token=token,
            treasury=treasury,
            call_fingerprint=self._hash_execution_identity(
                execution.source_fingerprint,
                sender,
            ),
        )

    async def _validate_bound_context(
        self,
        operation: TronExecutionParameters,
        *,
        require_current_approval: bool,
        require_active_custody: bool,
    ) -> None:
        context = await self._load_context(
            self._source(operation),
            require_current_approval=require_current_approval,
            require_active_custody=require_active_custody,
        )
        if require_current_approval and not approved_infrastructure_matches(
            self.settings,
            context.execution.infrastructure_config_fingerprint,
        ):
            raise TreasuryPayoutExecutionError(
                "Treasury infrastructure configuration changed after approval"
            )
        call = self._build_call(context)
        if (
            context.call_fingerprint != operation.fingerprint
            or context.network.key != operation.network_key
            or context.token.contract_address != operation.contract_address
            or self._sender(context) != operation.sender_address
            or call != operation.call
            or call.recipient_address != operation.recipient_address
            or call.amount_base_units != operation.amount_base_units
        ):
            raise TreasuryPayoutExecutionError(
                "Treasury payout parameters differ from its immutable source"
            )

    async def _active_signer(
        self,
        context: _TreasuryContext,
    ) -> TreasurySignerIdentity:
        if (
            not self.settings.treasury_signing_enabled
            or self.settings.treasury_signing_mode == "disabled"
            or context.treasury.status != "active"
            or context.treasury.address != context.execution.treasury_sender_address
        ):
            raise TreasuryPayoutExecutionError(
                "Treasury custody is inactive or its sender binding changed"
            )
        custody = await self.session.scalar(
            select(TreasuryCustodyRecord)
            .where(
                TreasuryCustodyRecord.treasury_account_id == context.treasury.id,
                TreasuryCustodyRecord.network_id == context.network.id,
                TreasuryCustodyRecord.asset_token_id == context.token.id,
                TreasuryCustodyRecord.status == "active",
                TreasuryCustodyRecord.custody_mode
                == self.settings.treasury_signing_mode,
            )
            .with_for_update()
        )
        if custody is None:
            raise TreasuryPayoutExecutionError(
                "No active Treasury custody record matches the configured signer mode"
            )
        signer = await self.session.scalar(
            select(TreasurySignerIdentity)
            .where(
                TreasurySignerIdentity.custody_record_id == custody.id,
                TreasurySignerIdentity.treasury_account_id == context.treasury.id,
                TreasurySignerIdentity.status == "active",
            )
            .with_for_update()
        )
        address_verification = await self.session.scalar(
            select(TreasuryAddressVerification)
            .where(
                TreasuryAddressVerification.treasury_account_id == context.treasury.id,
                TreasuryAddressVerification.network_id == context.network.id,
                TreasuryAddressVerification.asset_token_id == context.token.id,
                TreasuryAddressVerification.address
                == context.execution.treasury_sender_address,
                TreasuryAddressVerification.status == "verified",
            )
            .with_for_update()
        )
        if (
            signer is None
            or not signer.public_key_fingerprint.strip()
            or signer.external_signer_id != self.signer.signer_id
            or address_verification is None
            or address_verification.verified_at is None
            or address_verification.evidence_hash is None
            or address_verification.public_key_fingerprint
            != signer.public_key_fingerprint
        ):
            raise TreasuryPayoutExecutionError(
                "Treasury signer identity or sender address verification is not active"
            )
        return signer

    def _verify_persisted_transaction(
        self,
        context: _TreasuryContext,
        signed_hex: str,
        unsigned_hash: str,
    ) -> VerifiedTronSignedTransaction:
        call = self._build_call(context)
        maximum_fee_sun = self._maximum_fee(context.execution)
        return self.verifier.verify(
            signed_transaction_hex=signed_hex,
            owner_address=self._sender(context),
            call=call,
            maximum_fee_sun=maximum_fee_sun,
            expected_unsigned_transaction_hash=unsigned_hash,
            now_ms=self._persisted_transaction_timestamp(signed_hex),
        )

    @staticmethod
    def _persisted_transaction_timestamp(signed_hex: str) -> int:
        from tronpy.proto import tron_pb2

        transaction = tron_pb2.Transaction()
        try:
            transaction.ParseFromString(bytes.fromhex(signed_hex))
        except (DecodeError, ValueError) as exc:
            raise TreasuryPayoutExecutionError(
                "Persisted Treasury transaction is not decodable"
            ) from exc
        return transaction.raw_data.timestamp

    def _build_call(self, context: _TreasuryContext) -> TronTrc20Call:
        return TronTrc20TransactionBuilder.build_transfer_for_source(
            network=context.network,
            token=context.token,
            recipient_address=context.destination.destination_address,
            amount=Decimal(
                self.lifecycle._base_units(context.payout.amount_base_units)
            ).scaleb(-context.token.decimals),
            source_fingerprint=context.execution.source_fingerprint,
        )

    @staticmethod
    def _sender(context: _TreasuryContext) -> str:
        if context.execution.treasury_sender_address is None:
            raise TreasuryPayoutExecutionError(
                "Treasury sender address is not bound to the payout"
            )
        return context.execution.treasury_sender_address

    @staticmethod
    def _contract_address(context: _TreasuryContext) -> str:
        if context.token.contract_address is None:
            raise TreasuryPayoutExecutionError(
                "Treasury payout token contract address is missing"
            )
        return context.token.contract_address

    @staticmethod
    def _source(operation: TronExecutionParameters) -> TreasuryPayoutSource:
        if not isinstance(operation.source, TreasuryPayoutSource):
            raise TreasuryPayoutExecutionError(
                "Treasury adapter received a non-Treasury operation"
            )
        return operation.source

    async def _source_for_execution(self, execution_id: UUID) -> TreasuryPayoutSource:
        execution = await self.session.get(TreasuryTronPayoutExecution, execution_id)
        if execution is None:
            raise LookupError("Treasury TRON payout execution was not found")
        return TreasuryPayoutSource(fee_payout_id=execution.fee_payout_id)

    async def _lock_execution(
        self,
        execution_id: UUID,
    ) -> TreasuryTronPayoutExecution:
        execution = await self.session.scalar(
            select(TreasuryTronPayoutExecution)
            .where(TreasuryTronPayoutExecution.id == execution_id)
            .with_for_update()
        )
        if execution is None:
            raise LookupError("Treasury TRON payout execution was not found")
        return execution

    async def _lock_execution_for_source(
        self,
        source: TreasuryPayoutSource,
    ) -> TreasuryTronPayoutExecution:
        execution = await self.session.scalar(
            select(TreasuryTronPayoutExecution)
            .where(
                TreasuryTronPayoutExecution.fee_payout_id == source.fee_payout_id
            )
            .with_for_update()
        )
        if execution is None:
            raise LookupError("Treasury TRON payout execution was not found")
        return execution

    async def _audit_transition(
        self,
        execution: TreasuryTronPayoutExecution,
        *,
        from_state: str,
        to_state: str,
        event_type: str,
        evidence: dict[str, object],
        idempotency_key: str,
    ) -> None:
        await self.lifecycle._audit(
            execution=execution,
            from_state=from_state,
            to_state=to_state,
            event_type=event_type,
            actor="tron-treasury-payout-execution",
            evidence=evidence,
            idempotency_key=idempotency_key,
        )

    async def _set_manual_state(
        self,
        operation: TronExecutionParameters,
        *,
        target_status: str,
        event_type: str,
        evidence_hash: str,
    ) -> None:
        if len(evidence_hash) != 64:
            raise TreasuryPayoutExecutionError(
                "Treasury payout transition evidence must be a SHA-256 digest"
            )
        async with self.session.begin_nested():
            execution = await self._lock_execution_for_source(self._source(operation))
            if execution.status == target_status:
                await self.session.commit()
                return
            previous = execution.status
            if target_status == "manual_review":
                execution.status = "manual_review"
            elif target_status == "uncertain":
                if previous != "signing":
                    raise TreasuryPayoutExecutionError(
                        "Only an in-progress Treasury signing request can become uncertain"
                    )
                execution.status = "uncertain"
            elif target_status == "failed":
                if previous not in {"submitted", "uncertain"}:
                    raise TreasuryPayoutExecutionError(
                        "Only a submitted Treasury payout can be marked failed"
                    )
                execution.status = "failed"
            await self._audit_transition(
                execution,
                from_state=previous,
                to_state=target_status,
                event_type=event_type,
                evidence={"evidence_hash": evidence_hash},
                idempotency_key=f"{event_type}:{execution.id}",
            )
            await self.session.commit()

    @staticmethod
    def _execution_fingerprint(context: _TreasuryContext) -> str:
        return TreasuryPayoutExecutionAdapter._hash_execution_identity(
            context.execution.source_fingerprint,
            TreasuryPayoutExecutionAdapter._sender(context),
        )

    def _operation_from_context(
        self,
        context: _TreasuryContext,
        *,
        maximum_fee_sun: int,
    ) -> TronExecutionParameters:
        call = self._build_call(context)
        return TronExecutionParameters(
            source=TreasuryPayoutSource(fee_payout_id=context.payout.id),
            fingerprint=self._execution_fingerprint(context),
            network_key=context.network.key,
            contract_address=self._contract_address(context),
            sender_address=self._sender(context),
            recipient_address=call.recipient_address,
            amount_base_units=call.amount_base_units,
            call=call,
            maximum_fee_sun=maximum_fee_sun,
            source_fingerprint=context.execution.source_fingerprint,
        )

    @staticmethod
    def _hash_execution_identity(source_fingerprint: str, sender: str) -> str:
        return hashlib.sha256(
            f"treasury-tron-payout:{source_fingerprint}:{sender}".encode()
        ).hexdigest()

    @staticmethod
    def _maximum_fee(execution: TreasuryTronPayoutExecution) -> int:
        estimate = execution.resource_estimate
        maximum_fee_sun = (
            estimate.get("maximum_fee_sun") if isinstance(estimate, dict) else None
        )
        if type(maximum_fee_sun) is not int or maximum_fee_sun <= 0:
            raise TreasuryPayoutExecutionError(
                "Treasury payout has no valid persisted fee estimate"
            )
        return maximum_fee_sun

    @staticmethod
    def _evidence_hash(*values: str) -> str:
        return hashlib.sha256("\x1f".join(values).encode("utf-8")).hexdigest()
