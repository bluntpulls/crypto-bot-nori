from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.blockchain.adapters.tron_treasury_liquidity import (
    TronMainnetTreasuryLiquidityProvider,
    TronTreasuryLiquidityProvider,
)
from app.core.config import Settings, get_settings
from app.core.treasury_infrastructure import treasury_infrastructure_fingerprint
from app.core.tron_mainnet import (
    validate_mainnet_usdt_identity,
)
from app.database.models import (
    BingxPayoutDestinationVersion,
    FeeAssessment,
    FeePayout,
    FeePayoutOutbox,
    FinancialOperation,
    SupportedNetwork,
    SupportedToken,
    TransferQuote,
    TreasuryAccount,
    TreasurySettlementApproval,
    TreasurySettlementIntent,
    TreasuryTronPayoutAuditEvent,
    TreasuryTronPayoutExecution,
)
from app.services.bingx_destination_approval import (
    BingxDestinationApprovalError,
    BingxDestinationApprovalService,
)
from app.services.fee_payout_fingerprint import (
    compute_fee_payout_intent_fingerprint,
)
from app.services.financial_ledger_service import (
    FinancialLedgerService,
)
from app.services.treasury_clearing import (
    TreasuryClearingError,
    TreasuryClearingService,
)
from app.services.treasury_intent_service import (
    TREASURY_INTENT_POLICY_VERSION,
    TreasuryIntentError,
    TreasuryIntentService,
)
from app.services.treasury_liquidity import (
    TreasuryLiquidityError,
    TreasuryLiquidityService,
)
from app.services.tron_wallet import validate_tron_address
from app.services.tron_withdrawal import (
    TronTrc20Call,
    TronTrc20TransactionBuilder,
)


class TreasuryTronPayoutError(RuntimeError):
    pass


class TreasuryTronPayoutLifecycleService:
    """Bind a blocked fee payout to Treasury's existing two-person approval flow."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        admin_ids: set[int] | frozenset[int] | None = None,
        liquidity_provider: TronTreasuryLiquidityProvider | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.session = session
        self.liquidity_provider = liquidity_provider
        settings = settings or get_settings()
        self.infrastructure_config_fingerprint = treasury_infrastructure_fingerprint(
            settings
        )
        configured_admin_ids = (
            settings.admin_id_set if admin_ids is None else admin_ids
        )
        self.admin_actors = frozenset(
            f"telegram:{admin_id}" for admin_id in configured_admin_ids
        )

    async def create_approval_source(
        self,
        *,
        payout_id: UUID,
        treasury_account_id: UUID,
        owner_identity: str,
        idempotency_key: str,
        expires_at: datetime,
        estimated_network_fee: Decimal,
    ) -> TreasuryTronPayoutExecution:
        fee = self._validated_estimated_fee(estimated_network_fee)
        if not isinstance(idempotency_key, str):
            raise ValueError("Treasury payout idempotency key is required")
        key = idempotency_key.strip()
        if not key or len(key) > 128:
            raise ValueError("Treasury payout idempotency key is invalid")
        owner = owner_identity.strip()
        if not owner or len(owner) > 128:
            raise ValueError("Treasury payout owner identity is required")
        if expires_at.tzinfo is None or expires_at.utcoffset() is None:
            raise ValueError("Treasury payout expiry must include a timezone")
        if expires_at <= datetime.now(UTC):
            raise ValueError("Treasury payout approval expiry must be in the future")
        if expires_at > datetime.now(UTC) + timedelta(hours=24):
            raise ValueError("Treasury payout approval expiry cannot exceed 24 hours")

        await self._refresh_treasury_liquidity(treasury_account_id)
        async with self.session.begin_nested():
            payout = await self.session.scalar(
                select(FeePayout)
                .where(FeePayout.id == payout_id)
                .with_for_update()
            )
            if payout is None:
                raise LookupError("Fee payout was not found")
            existing = await self.session.scalar(
                select(TreasuryTronPayoutExecution)
                .where(TreasuryTronPayoutExecution.fee_payout_id == payout.id)
                .with_for_update()
            )
            if existing is not None:
                intent = await self.session.get(
                    TreasurySettlementIntent,
                    existing.treasury_intent_id,
                )
                existing_treasury = await self.session.get(
                    TreasuryAccount,
                    treasury_account_id,
                )
                if (
                    intent is None
                    or existing_treasury is None
                    or intent.idempotency_key != key
                    or intent.owner_identity != owner
                    or intent.expires_at != expires_at
                    or Decimal(str(intent.estimated_network_fee)) != fee
                    or existing.status == "cancelled"
                    or existing.treasury_sender_address != existing_treasury.address
                    or existing.source_fingerprint
                    != self._source_fingerprint(
                        payout=payout,
                        treasury_intent=intent,
                    )
                ):
                    raise TreasuryTronPayoutError(
                        "Payout already has a different Treasury approval source"
                    )
                return existing

            outbox = await self.session.scalar(
                select(FeePayoutOutbox)
                .where(FeePayoutOutbox.payout_id == payout.id)
                .with_for_update()
            )
            if (
                payout.status != "queued"
                or payout.amount_base_units != 20_000_000
                or not payout.intent_fingerprint
                or outbox is None
                or outbox.status != "blocked"
                or outbox.release_evidence_hash is not None
            ):
                raise TreasuryTronPayoutError(
                    "Treasury approval requires a queued payout with a blocked outbox"
                )

            destination = await self.session.scalar(
                select(BingxPayoutDestinationVersion)
                .where(
                    BingxPayoutDestinationVersion.id == payout.destination_version_id
                )
                .with_for_update()
            )
            if destination is None or destination.status != "active":
                raise TreasuryTronPayoutError("Payout destination is not active")
            network = await self.session.get(
                SupportedNetwork,
                destination.network_id,
            )
            token = await self.session.get(SupportedToken, destination.asset_token_id)
            if network is None or token is None:
                raise TreasuryTronPayoutError(
                    "Treasury payout network or token metadata is missing"
                )
            self._validate_mainnet_identity(network, token)
            await self._validate_fee_payout_source(
                payout=payout,
                destination=destination,
                network=network,
                destination_token=token,
            )
            try:
                await BingxDestinationApprovalService(
                    self.session
                ).require_current_approvals(destination, lock=True)
            except BingxDestinationApprovalError as exc:
                raise TreasuryTronPayoutError(str(exc)) from exc

            treasury = await self.session.get(TreasuryAccount, treasury_account_id)
            if (
                treasury is None
                or treasury.network_id != network.id
                or treasury.asset_token_id != token.id
            ):
                raise TreasuryTronPayoutError(
                    "Treasury account does not match the approved payout asset"
                )
            try:
                sender_address = validate_tron_address(treasury.address or "")
            except ValueError as exc:
                raise TreasuryTronPayoutError(
                    "Treasury account must have a canonical TRON sender address"
                ) from exc
            if sender_address != treasury.address:
                raise TreasuryTronPayoutError(
                    "Treasury sender address must be stored in canonical form"
                )

            try:
                treasury_intent = await TreasuryIntentService(
                    self.session
                ).create_intent(
                    treasury_account_id=treasury_account_id,
                    network_id=network.id,
                    asset_token_id=token.id,
                    destination_address=destination.destination_address,
                    amount_base_units=self._base_units(payout.amount_base_units),
                    estimated_network_fee=fee,
                    idempotency_key=key,
                    owner_identity=owner,
                    expires_at=expires_at,
                )
            except (TreasuryIntentError, LookupError, ValueError) as exc:
                raise TreasuryTronPayoutError(
                    f"Treasury settlement intent could not be created: {exc}"
                ) from exc
            expected_intent_fingerprint = TreasuryIntentService(
                self.session
            ).fingerprint(
                treasury_account_id=treasury_account_id,
                network_id=network.id,
                asset_token_id=token.id,
                destination_address=destination.destination_address,
                amount_base_units=self._base_units(payout.amount_base_units),
                estimated_network_fee=fee,
                policy_version=TREASURY_INTENT_POLICY_VERSION,
                owner_identity=owner,
                expires_at=expires_at,
            )
            if (
                treasury_intent.status != "awaiting_approval"
                or treasury_intent.destination_address != destination.destination_address
                or self._base_units(treasury_intent.amount_base_units)
                != self._base_units(payout.amount_base_units)
                or treasury_intent.network_id != network.id
                or treasury_intent.asset_token_id != token.id
                or treasury_intent.intent_fingerprint
                != expected_intent_fingerprint
            ):
                raise TreasuryTronPayoutError(
                    "Treasury intent does not match the blocked payout source"
                )

            source_fingerprint = self._source_fingerprint(
                payout=payout,
                treasury_intent=treasury_intent,
            )
            execution = TreasuryTronPayoutExecution(
                id=uuid4(),
                fee_payout_id=payout.id,
                treasury_intent_id=treasury_intent.id,
                source_fingerprint=source_fingerprint,
                treasury_sender_address=sender_address,
                status="awaiting_approval",
            )
            self.session.add(execution)
            await self.session.flush()
            await self._audit(
                execution=execution,
                from_state=None,
                to_state="awaiting_approval",
                event_type="source_registered",
                actor=owner,
                evidence={
                    "payout_id": str(payout.id),
                    "treasury_intent_id": str(treasury_intent.id),
                    "source_fingerprint": source_fingerprint,
                },
                idempotency_key=key,
            )
            try:
                await TreasuryClearingService(self.session).register_payout(
                    payout=payout,
                    intent=treasury_intent,
                    execution=execution,
                    actor_identity=owner,
                    idempotency_key=f"clearing-created:{execution.id}",
                )
            except TreasuryClearingError as exc:
                raise TreasuryTronPayoutError(
                    f"Treasury clearing source could not be registered: {exc}"
                ) from exc
            return execution

    async def approve(
        self,
        *,
        payout_id: UUID,
        actor_identity: str,
        idempotency_key: str,
    ) -> TreasuryTronPayoutExecution:
        actor = self._require_admin(actor_identity)
        async with self.session.begin_nested():
            execution, payout, outbox = await self._load_locked(payout_id)
            if execution.status not in {"awaiting_approval", "approved"}:
                raise TreasuryTronPayoutError(
                    "Treasury payout is not awaiting approval"
                )
            if (
                payout.status != "queued"
                or outbox.status != "blocked"
                or outbox.release_evidence_hash is not None
            ):
                raise TreasuryTronPayoutError(
                    "Treasury payout approval requires a still-blocked outbox"
                )
            destination = await self.session.get(
                BingxPayoutDestinationVersion,
                payout.destination_version_id,
            )
            intent = await self.session.get(
                TreasurySettlementIntent,
                execution.treasury_intent_id,
            )
            if (
                destination is None
                or intent is None
                or intent.status not in {"awaiting_approval", "approved"}
                or execution.source_fingerprint
                != self._source_fingerprint(payout=payout, treasury_intent=intent)
            ):
                raise TreasuryTronPayoutError(
                    "Treasury approval identity does not match the payout source"
                )
            try:
                await BingxDestinationApprovalService(
                    self.session
                ).require_current_approvals(destination, lock=True)
            except BingxDestinationApprovalError as exc:
                raise TreasuryTronPayoutError(str(exc)) from exc
            await self._refresh_treasury_liquidity(intent.treasury_account_id)
            if execution.status == "approved":
                try:
                    await TreasuryIntentService(
                        self.session
                    ).require_current_approvals(
                        intent,
                        lock=True,
                        minimum_approvers=2,
                        eligible_actors=self.admin_actors,
                    )
                except TreasuryIntentError as exc:
                    raise TreasuryTronPayoutError(str(exc)) from exc
                await self._reserve_approved_liquidity(
                    execution=execution,
                    payout=payout,
                    intent=intent,
                    actor_identity=actor,
                    idempotency_key=idempotency_key,
                )
                return execution
            await TreasuryIntentService(self.session).approve_intent(
                intent_id=execution.treasury_intent_id,
                actor_identity=actor,
                idempotency_key=idempotency_key,
                minimum_approvers=2,
                eligible_actors=self.admin_actors,
            )
            intent = await self.session.get(
                TreasurySettlementIntent,
                execution.treasury_intent_id,
            )
            if intent is None:
                raise TreasuryTronPayoutError("Treasury approval intent disappeared")
            if intent.status == "approved" and execution.status != "approved":
                try:
                    await TreasuryIntentService(
                        self.session
                    ).require_current_approvals(
                        intent,
                        lock=True,
                        minimum_approvers=2,
                        eligible_actors=self.admin_actors,
                    )
                except TreasuryIntentError as exc:
                    raise TreasuryTronPayoutError(str(exc)) from exc
                await self._reserve_approved_liquidity(
                    execution=execution,
                    payout=payout,
                    intent=intent,
                    actor_identity=actor,
                    idempotency_key=idempotency_key,
                )
                previous = execution.status
                execution.status = "approved"
                execution.infrastructure_config_fingerprint = (
                    self.infrastructure_config_fingerprint
                )
                await self._audit(
                    execution=execution,
                    from_state=previous,
                    to_state="approved",
                    event_type="approval_satisfied",
                    actor=actor,
                    evidence={
                        "treasury_intent_id": str(intent.id),
                        "intent_fingerprint": intent.intent_fingerprint,
                        "infrastructure_config_fingerprint": (
                            self.infrastructure_config_fingerprint
                        ),
                    },
                    idempotency_key=idempotency_key,
                )
            return execution

    async def revoke_approval(
        self,
        *,
        payout_id: UUID,
        approver_identity: str,
        operator_identity: str,
    ) -> TreasuryTronPayoutExecution:
        approver = self._require_admin(approver_identity)
        operator = self._require_admin(operator_identity)
        async with self.session.begin_nested():
            execution, payout, outbox = await self._load_locked(payout_id)
            if execution.status not in {"awaiting_approval", "approved"}:
                raise TreasuryTronPayoutError(
                    "Treasury payout approval cannot be revoked in this state"
                )
            if payout.status != "queued" or outbox.status != "blocked":
                raise TreasuryTronPayoutError(
                    "Treasury payout outbox is no longer blocked"
                )
            await TreasuryIntentService(self.session).revoke_approval(
                intent_id=execution.treasury_intent_id,
                actor_identity=approver,
                operator_identity=operator,
            )
            intent = await self.session.get(
                TreasurySettlementIntent,
                execution.treasury_intent_id,
            )
            if (
                intent is not None
                and intent.status == "awaiting_approval"
                and execution.status == "approved"
            ):
                await TreasuryLiquidityService(self.session).release_payout(
                    execution_id=execution.id
                )
                execution.status = "awaiting_approval"
                await self._audit(
                    execution=execution,
                    from_state="approved",
                    to_state="awaiting_approval",
                    event_type="approval_revoked",
                    actor=operator,
                    evidence={
                        "treasury_intent_id": str(execution.treasury_intent_id),
                        "revoked_approver": approver,
                    },
                    idempotency_key=f"revoke:{execution.id}:{approver}",
                )
            return execution

    async def build_approved_call(
        self,
        *,
        payout_id: UUID,
        require_released_outbox: bool = False,
    ) -> TronTrc20Call:
        execution = await self.session.scalar(
            select(TreasuryTronPayoutExecution).where(
                TreasuryTronPayoutExecution.fee_payout_id == payout_id
            )
        )
        payout = await self.session.get(FeePayout, payout_id)
        if execution is None or payout is None:
            raise LookupError("Treasury TRON payout source was not found")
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
        } or payout.status != "queued":
            raise TreasuryTronPayoutError(
                "Only an authorized, queued Treasury payout has an execution call"
            )
        outbox = await self.session.get(FeePayoutOutbox, payout_id)
        valid_blocked_outbox = (
            outbox is not None
            and outbox.status == "blocked"
            and outbox.release_evidence_hash is None
        )
        valid_released_outbox = (
            outbox is not None
            and outbox.status in {"pending", "processing"}
            and outbox.release_evidence_hash is not None
        )
        if not (
            valid_released_outbox if require_released_outbox else valid_blocked_outbox
        ):
            raise TreasuryTronPayoutError(
                "Payout signing requires the configured Treasury outbox authorization"
            )
        intent = await self.session.get(
            TreasurySettlementIntent,
            execution.treasury_intent_id,
        )
        destination = await self.session.get(
            BingxPayoutDestinationVersion,
            payout.destination_version_id,
        )
        if (
            intent is None
            or destination is None
            or intent.status != "approved"
            or intent.destination_address != destination.destination_address
            or self._base_units(intent.amount_base_units)
            != self._base_units(payout.amount_base_units)
            or intent.network_id != destination.network_id
            or intent.asset_token_id != destination.asset_token_id
            or execution.source_fingerprint
            != self._source_fingerprint(payout=payout, treasury_intent=intent)
        ):
            raise TreasuryTronPayoutError(
                "Approved Treasury intent no longer matches the payout source"
            )
        try:
            await BingxDestinationApprovalService(
                self.session
            ).require_current_approvals(destination, lock=True)
        except BingxDestinationApprovalError as exc:
            raise TreasuryTronPayoutError(str(exc)) from exc
        try:
            await TreasuryIntentService(
                self.session
            ).require_current_approvals(
                intent,
                lock=True,
                minimum_approvers=2,
                eligible_actors=self.admin_actors,
            )
        except TreasuryIntentError as exc:
            raise TreasuryTronPayoutError(str(exc)) from exc
        network = await self.session.get(SupportedNetwork, destination.network_id)
        token = await self.session.get(SupportedToken, destination.asset_token_id)
        if network is None or token is None:
            raise TreasuryTronPayoutError(
                "Payout source network or token metadata is missing"
            )
        self._validate_mainnet_identity(network, token)
        await self._validate_fee_payout_source(
            payout=payout,
            destination=destination,
            network=network,
            destination_token=token,
            allow_reconciled=execution.status
            in {"chain_confirmed", "exchange_pending", "exchange_chain_confirmed"},
        )
        return TronTrc20TransactionBuilder.build_transfer_for_source(
            network=network,
            token=token,
            recipient_address=destination.destination_address,
            amount=Decimal(self._base_units(payout.amount_base_units)).scaleb(
                -token.decimals
            ),
            source_fingerprint=execution.source_fingerprint,
        )

    async def expire(self, *, payout_id: UUID) -> TreasuryTronPayoutExecution:
        async with self.session.begin_nested():
            execution, payout, outbox = await self._load_locked(payout_id)
            if execution.status == "expired":
                return execution
            if execution.status != "awaiting_approval":
                raise TreasuryTronPayoutError(
                    "Only an awaiting Treasury payout can expire"
                )
            if payout.status != "queued" or outbox.status != "blocked":
                raise TreasuryTronPayoutError(
                    "Treasury payout is no longer safely blocked"
                )
            intent = await TreasuryIntentService(self.session).expire_intent(
                intent_id=execution.treasury_intent_id,
                actor_identity="treasury-tron-payout-lifecycle",
            )
            if intent.status != "expired":
                raise TreasuryTronPayoutError("Treasury approval intent has not expired")
            execution.status = "expired"
            await self._audit(
                execution=execution,
                from_state="awaiting_approval",
                to_state="expired",
                event_type="approval_expired",
                actor="treasury-tron-payout-lifecycle",
                evidence={
                    "treasury_intent_id": str(intent.id),
                    "expired_at": intent.expires_at.isoformat(),
                },
                idempotency_key=f"expire:{execution.id}",
            )
            return execution

    async def reject(
        self,
        *,
        payout_id: UUID,
        actor_identity: str,
        reason: str,
        idempotency_key: str,
    ) -> TreasuryTronPayoutExecution:
        actor = self._require_admin(actor_identity)
        if not reason.strip():
            raise ValueError("Treasury payout rejection reason is required")
        async with self.session.begin_nested():
            execution, payout, outbox = await self._load_locked(payout_id)
            if execution.status == "rejected":
                return execution
            if execution.status != "awaiting_approval":
                raise TreasuryTronPayoutError(
                    "Only an awaiting Treasury payout can be rejected"
                )
            if (
                payout.status != "queued"
                or outbox.status != "blocked"
                or outbox.release_evidence_hash is not None
            ):
                raise TreasuryTronPayoutError(
                    "Treasury payout rejection requires an unreleased blocked outbox"
                )
            intent_before = await self.session.get(
                TreasurySettlementIntent,
                execution.treasury_intent_id,
            )
            if (
                intent_before is None
                or execution.source_fingerprint
                != self._source_fingerprint(
                    payout=payout,
                    treasury_intent=intent_before,
                )
            ):
                raise TreasuryTronPayoutError(
                    "Treasury payout source identity does not match"
                )
            intent = await TreasuryIntentService(self.session).reject_intent(
                intent_id=execution.treasury_intent_id,
                actor_identity=actor,
                reason=reason.strip(),
            )
            if intent.status != "rejected":
                raise TreasuryTronPayoutError(
                    "Treasury approval intent could not be rejected"
                )
            execution.status = "rejected"
            await self._audit(
                execution=execution,
                from_state="awaiting_approval",
                to_state="rejected",
                event_type="approval_rejected",
                actor=actor,
                evidence={
                    "reason": reason.strip(),
                    "treasury_intent_id": str(intent.id),
                },
                idempotency_key=idempotency_key,
            )
            return execution

    async def cancel(
        self,
        *,
        payout_id: UUID,
        actor_identity: str,
        reason: str,
        idempotency_key: str,
    ) -> FeePayout:
        actor = self._require_admin(actor_identity)
        async with self.session.begin_nested():
            execution, payout, outbox = await self._load_locked(payout_id)
            if execution.status == "cancelled" and payout.status == "cancelled":
                return await FinancialLedgerService(self.session).cancel_fee_payout(
                    payout.fee_assessment_id,
                    reason=reason,
                    actor_identity=actor,
                    idempotency_key=idempotency_key,
                )
            if execution.status not in {
                "awaiting_approval",
                "approved",
                "expired",
                "rejected",
            }:
                raise TreasuryTronPayoutError(
                    "Treasury payout cannot be cancelled in this state"
                )
            if outbox.status != "blocked" or outbox.release_evidence_hash is not None:
                raise TreasuryTronPayoutError(
                    "Only an unreleased Treasury payout can be cancelled"
                )
            intent = await self.session.get(
                TreasurySettlementIntent,
                execution.treasury_intent_id,
            )
            if intent is None:
                raise TreasuryTronPayoutError("Treasury approval intent is missing")
            if execution.source_fingerprint != self._source_fingerprint(
                payout=payout,
                treasury_intent=intent,
            ):
                raise TreasuryTronPayoutError(
                    "Treasury payout source identity does not match"
                )
            expected_intent_status = {
                "awaiting_approval": "awaiting_approval",
                "approved": "approved",
                "expired": "expired",
                "rejected": "rejected",
            }[execution.status]
            if intent.status != expected_intent_status:
                raise TreasuryTronPayoutError(
                    "Treasury intent state does not match the payout approval source"
                )
            if intent.status == "awaiting_approval":
                await TreasuryIntentService(self.session).cancel_intent(
                    intent_id=intent.id,
                    actor_identity=actor,
                    reason=reason,
                )
            elif intent.status == "approved":
                approvals = await self.session.scalars(
                    select(TreasurySettlementApproval)
                    .where(TreasurySettlementApproval.intent_id == intent.id)
                    .with_for_update()
                )
                intent_service = TreasuryIntentService(self.session)
                for approval in approvals:
                    if approval.status == "granted":
                        await intent_service.revoke_approval(
                            intent_id=intent.id,
                            actor_identity=approval.actor_identity,
                            operator_identity=actor,
                        )
                await intent_service.cancel_intent(
                    intent_id=intent.id,
                    actor_identity=actor,
                    reason=reason,
                )
            await TreasuryLiquidityService(self.session).release_payout(
                execution_id=execution.id
            )
            await TreasuryLiquidityService(self.session).release_trx_network_fee(
                execution_id=execution.id
            )
            previous = execution.status
            execution.status = "cancelled"
            await self._audit(
                execution=execution,
                from_state=previous,
                to_state="cancelled",
                event_type="source_cancelled",
                actor=actor,
                evidence={
                    "reason": reason.strip(),
                    "treasury_intent_id": str(intent.id),
                },
                idempotency_key=idempotency_key,
            )
            return await FinancialLedgerService(self.session).cancel_fee_payout(
                payout.fee_assessment_id,
                reason=reason,
                actor_identity=actor,
                idempotency_key=idempotency_key,
            )

    async def _load_locked(
        self,
        payout_id: UUID,
    ) -> tuple[TreasuryTronPayoutExecution, FeePayout, FeePayoutOutbox]:
        execution = await self.session.scalar(
            select(TreasuryTronPayoutExecution)
            .where(TreasuryTronPayoutExecution.fee_payout_id == payout_id)
            .with_for_update()
        )
        payout = await self.session.scalar(
            select(FeePayout).where(FeePayout.id == payout_id).with_for_update()
        )
        outbox = await self.session.scalar(
            select(FeePayoutOutbox)
            .where(FeePayoutOutbox.payout_id == payout_id)
            .with_for_update()
        )
        if execution is None or payout is None or outbox is None:
            raise LookupError("Treasury TRON payout approval source was not found")
        return execution, payout, outbox

    async def _reserve_approved_liquidity(
        self,
        *,
        execution: TreasuryTronPayoutExecution,
        payout: FeePayout,
        intent: TreasurySettlementIntent,
        actor_identity: str,
        idempotency_key: str,
    ) -> None:
        try:
            await TreasuryLiquidityService(self.session).reserve_payout(
                execution_id=execution.id,
                treasury_account_id=intent.treasury_account_id,
                network_id=intent.network_id,
                asset_token_id=intent.asset_token_id,
                amount_base_units=self._base_units(payout.amount_base_units),
            )
            await TreasuryClearingService(self.session).bind_verified_liquidity(
                execution_id=execution.id,
                actor_identity=actor_identity,
                idempotency_key=f"clearing-backing:{idempotency_key}",
            )
        except TreasuryLiquidityError as exc:
            raise TreasuryTronPayoutError(str(exc)) from exc
        except TreasuryClearingError as exc:
            raise TreasuryTronPayoutError(str(exc)) from exc

    async def _refresh_treasury_liquidity(
        self,
        treasury_account_id: UUID,
    ) -> None:
        provider = self.liquidity_provider
        if provider is None:
            try:
                provider = TronMainnetTreasuryLiquidityProvider.from_settings(
                    get_settings()
                )
            except (ValueError, TypeError) as exc:
                raise TreasuryTronPayoutError(
                    "Trusted dual-provider TRON Mainnet liquidity evidence is not configured"
                ) from exc
            self.liquidity_provider = provider
        try:
            await FinancialLedgerService(
                self.session
            ).refresh_verified_treasury_liquidity(
                treasury_account_id=treasury_account_id,
                provider=provider,
            )
        except TreasuryLiquidityError as exc:
            raise TreasuryTronPayoutError(
                f"Trusted TRON liquidity verification failed: {exc}"
            ) from exc

    async def _validate_fee_payout_source(
        self,
        *,
        payout: FeePayout,
        destination: BingxPayoutDestinationVersion,
        network: SupportedNetwork,
        destination_token: SupportedToken,
        allow_reconciled: bool = False,
    ) -> None:
        if (
            payout.status != "queued"
            or payout.destination_version_id != destination.id
            or payout.amount_base_units != 20_000_000
            or payout.intent_fingerprint is None
        ):
            raise TreasuryTronPayoutError(
                "Payout is not an immutable, queued 20 USDT fee payout"
            )

        assessment = await self.session.get(FeeAssessment, payout.fee_assessment_id)
        if assessment is None:
            raise TreasuryTronPayoutError("Payout fee assessment is missing")
        operation = await self.session.get(FinancialOperation, assessment.operation_id)
        quote = (
            await self.session.get(TransferQuote, operation.quote_id)
            if operation is not None
            else None
        )
        fee_token = await self.session.get(SupportedToken, assessment.fee_token_id)
        if (
            operation is None
            or quote is None
            or fee_token is None
            or operation.status != "succeeded"
            or (
                assessment.status != "accrued"
                and not (allow_reconciled and assessment.status == "reconciled")
            )
            or assessment.fee_token_id != quote.fee_token_id
            or Decimal(str(assessment.fee_amount)) != Decimal("20")
            or payout.fee_policy_version != quote.policy_version
            or fee_token.symbol.upper() != "USDT"
            or fee_token.decimals != 6
        ):
            raise TreasuryTronPayoutError(
                "Payout fee assessment is not successful, final and unreversed"
            )
        expected_fingerprint = compute_fee_payout_intent_fingerprint(
            payout_id=payout.id,
            operation=operation,
            quote=quote,
            assessment=assessment,
            fee_token=fee_token,
            destination=destination,
            network=network,
            destination_token=destination_token,
            amount_base_units=20_000_000,
            fee_policy_version=payout.fee_policy_version,
        )
        if payout.intent_fingerprint != expected_fingerprint:
            raise TreasuryTronPayoutError(
                "Payout fingerprint no longer matches its fee assessment"
            )

    async def _audit(
        self,
        *,
        execution: TreasuryTronPayoutExecution,
        from_state: str | None,
        to_state: str,
        event_type: str,
        actor: str,
        evidence: dict[str, object],
        idempotency_key: str,
    ) -> None:
        digest = hashlib.sha256(
            json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        key_digest = hashlib.sha256(
            f"{event_type}:{idempotency_key}".encode()
        ).hexdigest()
        self.session.add(
            TreasuryTronPayoutAuditEvent(
                id=uuid4(),
                execution_id=execution.id,
                from_state=from_state,
                to_state=to_state,
                event_type=event_type,
                actor_identity=actor,
                evidence_hash=digest,
                idempotency_key=key_digest,
            )
        )
        await self.session.flush()

    @staticmethod
    def _source_fingerprint(
        *,
        payout: FeePayout,
        treasury_intent: TreasurySettlementIntent,
    ) -> str:
        value = {
            "payout_id": str(payout.id),
            "payout_fingerprint": payout.intent_fingerprint,
            "treasury_intent_id": str(treasury_intent.id),
            "treasury_intent_fingerprint": treasury_intent.intent_fingerprint,
            "destination_version_id": str(payout.destination_version_id),
            "amount_base_units": str(payout.amount_base_units),
            "fee_policy_version": payout.fee_policy_version,
        }
        return hashlib.sha256(
            json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    @staticmethod
    def _base_units(value: object) -> int:
        try:
            amount = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            raise TreasuryTronPayoutError("Payout amount is not numeric") from None
        if (
            not amount.is_finite()
            or amount <= 0
            or amount != amount.to_integral_value()
        ):
            raise TreasuryTronPayoutError("Payout base units are invalid")
        return int(amount)

    @staticmethod
    def _validate_mainnet_identity(
        network: SupportedNetwork,
        token: SupportedToken,
    ) -> None:
        if token.contract_address is None:
            raise TreasuryTronPayoutError(
                "Treasury payout token contract metadata is missing"
            )
        try:
            validate_mainnet_usdt_identity(
                network_key=network.key,
                network_family=network.network_family,
                chain_id=network.chain_id,
                is_testnet=network.is_testnet,
                network_active=network.is_active,
                token_symbol=token.symbol,
                token_kind=token.kind.value,
                token_contract_address=token.contract_address,
                token_decimals=token.decimals,
                token_active=token.is_active,
            )
        except ValueError as exc:
            raise TreasuryTronPayoutError(
                "Treasury payout requires inactive official TRON Mainnet USDT"
            ) from exc

    def _require_admin(self, identity: str) -> str:
        actor = identity.strip()
        if not actor or len(actor) > 128 or actor not in self.admin_actors:
            raise TreasuryTronPayoutError(
                "Treasury TRON payout actions require a configured Telegram administrator"
            )
        return actor

    @staticmethod
    def _validated_estimated_fee(value: Decimal) -> Decimal:
        if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
            raise ValueError(
                "Estimated network fee must be a finite non-negative Decimal"
            )
        exponent = value.normalize().as_tuple().exponent
        if (
            value >= Decimal("1e18")
            or not isinstance(exponent, int)
            or exponent < -18
        ):
            raise ValueError("Estimated network fee exceeds Treasury numeric precision")
        return value
