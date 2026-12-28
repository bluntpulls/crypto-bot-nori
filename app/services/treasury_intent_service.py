"""Immutable Treasury settlement intent and approval records.

This service creates reviewable, non-executable records only. It does not sign,
broadcast, mutate customer balances, access KMS/HSM signing, or execute settlements.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tron_mainnet import TRON_MAINNET_NETWORK_KEY
from app.services.treasury_liquidity import (
    TreasuryLiquidityError,
    TreasuryLiquidityService,
)

from app.database.models import (
    FinancialJournal,
    FinancialPosting,
    SupportedNetwork,
    SupportedToken,
    TreasuryAccount,
    TreasuryApprovalPolicy,
    TreasuryDestinationAllowlist,
    TreasurySettlementApproval,
    TreasurySettlementAuditEvent,
    TreasurySettlementIntent,
)

TREASURY_INTENT_POLICY_VERSION = "stage2.6.2-treasury-intent-v1"
ZERO = Decimal("0")


class TreasuryIntentError(RuntimeError):
    pass


class TreasuryIntentService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    def fingerprint(
        self,
        *,
        treasury_account_id: UUID,
        network_id: int,
        asset_token_id: int,
        destination_address: str,
        amount_base_units: int,
        estimated_network_fee: Decimal,
        policy_version: str,
        owner_identity: str,
        expires_at: datetime,
    ) -> str:
        canonical_fee = format(estimated_network_fee, "f")
        canonical_expiry = expires_at.astimezone(UTC).isoformat()
        canonical = "|".join(
            (
                str(treasury_account_id),
                str(network_id),
                str(asset_token_id),
                destination_address.strip(),
                str(amount_base_units),
                canonical_fee,
                policy_version.strip(),
                owner_identity.strip(),
                canonical_expiry,
            )
        )
        return hashlib.sha256(canonical.encode()).hexdigest()

    async def create_intent(
        self,
        *,
        treasury_account_id: UUID,
        destination_address: str,
        amount_base_units: int,
        estimated_network_fee: Decimal,
        idempotency_key: str,
        owner_identity: str,
        expires_at: datetime,
        policy_version: str = TREASURY_INTENT_POLICY_VERSION,
        network_id: int | None = None,
        asset_token_id: int | None = None,
    ) -> TreasurySettlementIntent:
        key = self._validated_key(idempotency_key)
        owner = owner_identity.strip()
        if not owner:
            raise ValueError("Owner identity is required")
        if amount_base_units <= 0:
            raise ValueError("Amount must be positive base units")
        if not estimated_network_fee.is_finite() or estimated_network_fee < ZERO:
            raise ValueError("Estimated network fee must be finite and non-negative")
        if expires_at <= datetime.now(UTC):
            raise ValueError("Intent expiry must be in the future")
        if policy_version != TREASURY_INTENT_POLICY_VERSION:
            raise TreasuryIntentError("Unsupported Treasury intent policy")
        destination = destination_address.strip()
        if not destination:
            raise ValueError("Destination address is required")

        async with self.session.begin_nested():
            treasury = await self.session.scalar(
                select(TreasuryAccount)
                .where(TreasuryAccount.id == treasury_account_id)
                .with_for_update()
            )
            if treasury is None:
                raise LookupError("Treasury account was not found")
            if treasury.status != "active" or not treasury.address:
                raise TreasuryIntentError("Treasury account is not active")
            if network_id is not None and network_id != treasury.network_id:
                raise TreasuryIntentError("Network does not match Treasury account")
            if asset_token_id is not None and asset_token_id != treasury.asset_token_id:
                raise TreasuryIntentError("Asset does not match Treasury account")

            existing = await self.session.scalar(
                select(TreasurySettlementIntent).where(
                    TreasurySettlementIntent.idempotency_key == key
                )
            )
            if existing is not None:
                if existing.treasury_account_id != treasury_account_id:
                    raise TreasuryIntentError("Idempotency key belongs to another intent")
                return existing

            policy = await self.session.scalar(
                select(TreasuryApprovalPolicy).where(
                    TreasuryApprovalPolicy.treasury_account_id == treasury_account_id
                )
            )
            if policy is None or policy.status != "active":
                raise TreasuryIntentError("Treasury approval policy is not active")

            allowlist = await self.session.scalar(
                select(TreasuryDestinationAllowlist).where(
                    TreasuryDestinationAllowlist.treasury_account_id
                    == treasury_account_id,
                    TreasuryDestinationAllowlist.destination_address == destination,
                    TreasuryDestinationAllowlist.status == "active",
                )
            )
            if allowlist is None:
                raise TreasuryIntentError("Destination address is not allowlisted")

            amount_asset = await self._base_units_to_asset(
                treasury.asset_token_id,
                amount_base_units,
            )
            if Decimal(policy.per_transaction_limit) > ZERO:
                if amount_asset > Decimal(policy.per_transaction_limit):
                    await self._audit(
                        None,
                        owner,
                        "limit_violation",
                        {"reason": "per_transaction_limit"},
                    )
                    raise TreasuryIntentError("Per-transaction limit exceeded")

            treasury_network = await self.session.get(
                SupportedNetwork,
                treasury.network_id,
            )
            if (
                treasury_network is not None
                and treasury_network.key == TRON_MAINNET_NETWORK_KEY
            ):
                try:
                    available_base_units = await TreasuryLiquidityService(
                        self.session
                    ).available_base_units(
                        treasury_account_id=treasury.id,
                        lock=True,
                    )
                except TreasuryLiquidityError as exc:
                    raise TreasuryIntentError(str(exc)) from exc
                if amount_base_units > available_base_units:
                    raise TreasuryIntentError(
                        "Insufficient verified TRON Treasury liquidity"
                    )
            else:
                available = await self._expected_treasury_balance(treasury)
                if amount_asset > available:
                    raise TreasuryIntentError(
                        "Insufficient available Treasury accounting balance"
                    )

            await self._enforce_daily_and_scoped_limits(
                treasury=treasury,
                policy=policy,
                amount_asset=amount_asset,
            )

            fingerprint = self.fingerprint(
                treasury_account_id=treasury_account_id,
                network_id=treasury.network_id,
                asset_token_id=treasury.asset_token_id,
                destination_address=destination,
                amount_base_units=amount_base_units,
                estimated_network_fee=estimated_network_fee,
                policy_version=policy_version,
                owner_identity=owner,
                expires_at=expires_at,
            )
            intent = TreasurySettlementIntent(
                treasury_account_id=treasury_account_id,
                network_id=treasury.network_id,
                asset_token_id=treasury.asset_token_id,
                destination_address=destination,
                amount_base_units=amount_base_units,
                estimated_network_fee=estimated_network_fee,
                idempotency_key=key,
                policy_version=policy_version,
                intent_fingerprint=fingerprint,
                owner_identity=owner,
                status="awaiting_approval",
                expires_at=expires_at,
            )
            self.session.add(intent)
            await self.session.flush()
            await self._audit(
                intent.id,
                owner,
                "intent_created",
                {
                    "destination_address": destination,
                    "amount_base_units": str(amount_base_units),
                    "policy_version": policy_version,
                },
            )
            await self._audit(
                intent.id,
                owner,
                "approval_requested",
                {"expires_at": expires_at.isoformat()},
            )
            return intent

    async def approve_intent(
        self,
        *,
        intent_id: UUID,
        actor_identity: str,
        idempotency_key: str,
        approval_expires_at: datetime | None = None,
        minimum_approvers: int = 1,
        eligible_actors: frozenset[str] | None = None,
    ) -> TreasurySettlementApproval:
        actor = actor_identity.strip()
        key = self._validated_key(idempotency_key)
        if not actor:
            raise ValueError("Actor identity is required")
        if (
            not isinstance(minimum_approvers, int)
            or isinstance(minimum_approvers, bool)
            or minimum_approvers < 1
        ):
            raise ValueError("Minimum approvers must be a positive integer")
        if eligible_actors is not None and actor not in eligible_actors:
            raise TreasuryIntentError("Actor is not eligible to approve this intent")
        async with self.session.begin_nested():
            intent = await self.session.scalar(
                select(TreasurySettlementIntent)
                .where(TreasurySettlementIntent.id == intent_id)
                .with_for_update()
            )
            if intent is None:
                raise LookupError("Treasury settlement intent was not found")
            if intent.status != "awaiting_approval":
                raise TreasuryIntentError("Intent is not awaiting approval")
            if intent.expires_at <= datetime.now(UTC):
                raise TreasuryIntentError("Intent approval has expired")
            if not await self._fingerprint_matches(intent):
                raise TreasuryIntentError("Intent fingerprint is invalid")

            existing = await self.session.scalar(
                select(TreasurySettlementApproval).where(
                    TreasurySettlementApproval.intent_id == intent_id,
                    TreasurySettlementApproval.actor_identity == actor,
                )
            )
            if existing is not None:
                if existing.idempotency_key != key:
                    raise TreasuryIntentError("Approval replay used another idempotency key")
                if existing.intent_fingerprint != intent.intent_fingerprint:
                    raise TreasuryIntentError("Approval fingerprint mismatch")
                if (
                    existing.status == "granted"
                    and existing.approval_expires_at is not None
                    and existing.approval_expires_at <= datetime.now(UTC)
                ):
                    raise TreasuryIntentError("Approval has expired")
                return existing

            policy = await self.session.scalar(
                select(TreasuryApprovalPolicy).where(
                    TreasuryApprovalPolicy.treasury_account_id
                    == intent.treasury_account_id,
                    TreasuryApprovalPolicy.status == "active",
                )
            )
            if policy is None:
                raise TreasuryIntentError("Treasury approval policy is not active")
            if policy.requires_two_approvers and actor == intent.owner_identity:
                raise TreasuryIntentError("Owner cannot be the sole approver")

            expires = approval_expires_at or intent.expires_at
            expires = min(expires, intent.expires_at)
            if expires <= datetime.now(UTC):
                raise TreasuryIntentError("Approval expiry is invalid")

            approval = TreasurySettlementApproval(
                intent_id=intent.id,
                treasury_account_id=intent.treasury_account_id,
                network_id=intent.network_id,
                asset_token_id=intent.asset_token_id,
                actor_identity=actor,
                intent_fingerprint=intent.intent_fingerprint,
                idempotency_key=key,
                status="granted",
                approved_at=datetime.now(UTC),
                approval_expires_at=expires,
            )
            self.session.add(approval)
            await self.session.flush()
            await self._audit(
                intent.id,
                actor,
                "approval_granted",
                {"approval_expires_at": expires.isoformat()},
            )

            if policy.requires_two_approvers:
                owner_approval = await self.session.scalar(
                    select(TreasurySettlementApproval.id)
                    .where(
                        TreasurySettlementApproval.intent_id == intent.id,
                        TreasurySettlementApproval.actor_identity
                        == intent.owner_identity,
                        TreasurySettlementApproval.status == "granted",
                        TreasurySettlementApproval.revoked_at.is_(None),
                        TreasurySettlementApproval.approval_expires_at
                        > datetime.now(UTC),
                        TreasurySettlementApproval.intent_fingerprint
                        == intent.intent_fingerprint,
                    )
                    .limit(1)
                )
                if owner_approval is not None:
                    raise TreasuryIntentError(
                        "Owner cannot participate in two-person approval"
                    )

            required = max(minimum_approvers, 2 if policy.requires_two_approvers else 1)
            granted_statement = select(
                func.count()
            ).select_from(TreasurySettlementApproval).where(
                TreasurySettlementApproval.intent_id == intent.id,
                TreasurySettlementApproval.status == "granted",
                TreasurySettlementApproval.revoked_at.is_(None),
                TreasurySettlementApproval.approval_expires_at.is_not(None),
                TreasurySettlementApproval.approval_expires_at > datetime.now(UTC),
                TreasurySettlementApproval.intent_fingerprint
                == intent.intent_fingerprint,
            )
            if eligible_actors is not None:
                granted_statement = granted_statement.where(
                    TreasurySettlementApproval.actor_identity.in_(eligible_actors)
                )
            granted = await self.session.scalar(granted_statement)
            if (granted or 0) < required:
                return approval
            intent.status = "approved"
            await self.session.flush()
            return approval

    async def revoke_approval(
        self,
        *,
        intent_id: UUID,
        actor_identity: str,
        operator_identity: str,
    ) -> TreasurySettlementApproval:
        async with self.session.begin_nested():
            approval = await self.session.scalar(
                select(TreasurySettlementApproval)
                .where(
                    TreasurySettlementApproval.intent_id == intent_id,
                    TreasurySettlementApproval.actor_identity == actor_identity,
                )
                .with_for_update()
            )
            if approval is None:
                raise LookupError("Approval was not found")
            if approval.status != "granted":
                return approval
            approval.status = "revoked"
            approval.revoked_at = datetime.now(UTC)
            intent = await self.session.scalar(
                select(TreasurySettlementIntent).where(
                    TreasurySettlementIntent.id == intent_id
                )
            )
            if intent is not None and intent.status == "approved":
                intent.status = "awaiting_approval"
            await self._audit(
                intent_id,
                operator_identity,
                "approval_revoked",
                {"revoked_actor": actor_identity},
            )
            await self.session.flush()
            return approval

    async def require_current_approvals(
        self,
        intent: TreasurySettlementIntent,
        *,
        lock: bool = True,
        minimum_approvers: int = 1,
        eligible_actors: frozenset[str] | None = None,
    ) -> tuple[TreasurySettlementApproval, ...]:
        if (
            not isinstance(minimum_approvers, int)
            or isinstance(minimum_approvers, bool)
            or minimum_approvers < 1
        ):
            raise ValueError("Minimum approvers must be a positive integer")
        if intent.status != "approved" or intent.expires_at <= datetime.now(UTC):
            raise TreasuryIntentError("Treasury intent is not currently approved")
        if not await self._fingerprint_matches(intent):
            raise TreasuryIntentError("Treasury intent fingerprint is invalid")
        policy = await self.session.scalar(
            select(TreasuryApprovalPolicy).where(
                TreasuryApprovalPolicy.treasury_account_id
                == intent.treasury_account_id,
                TreasuryApprovalPolicy.status == "active",
            )
        )
        if policy is None:
            raise TreasuryIntentError("Treasury approval policy is not active")
        statement = select(TreasurySettlementApproval).where(
            TreasurySettlementApproval.intent_id == intent.id
        )
        if lock:
            statement = statement.with_for_update()
        approvals = tuple((await self.session.scalars(statement)).all())
        now = datetime.now(UTC)
        valid_rows = []
        for approval in approvals:
            if approval.status != "granted" or approval.revoked_at is not None:
                continue
            if (
                approval.approval_expires_at is None
                or approval.approval_expires_at <= now
            ):
                continue
            if approval.intent_fingerprint != intent.intent_fingerprint:
                raise TreasuryIntentError("Approval fingerprint mismatch")
            valid_rows.append(approval)
        valid = tuple(valid_rows)
        actors = {approval.actor_identity for approval in valid}
        if policy.requires_two_approvers and intent.owner_identity in actors:
            raise TreasuryIntentError(
                "Owner cannot participate in two-person approval"
            )
        if eligible_actors is not None:
            valid = tuple(
                approval for approval in valid
                if approval.actor_identity in eligible_actors
            )
            actors = {approval.actor_identity for approval in valid}
        required = max(minimum_approvers, 2 if policy.requires_two_approvers else 1)
        if len(valid) < required or len(actors) != len(valid):
            raise TreasuryIntentError("Required distinct current approvals are missing")
        return valid

    async def reject_intent(
        self,
        *,
        intent_id: UUID,
        actor_identity: str,
        reason: str,
    ) -> TreasurySettlementIntent:
        return await self._terminal_transition(
            intent_id,
            actor_identity,
            terminal_status="rejected",
            event_type="approval_rejected",
            details={"reason": reason},
        )

    async def cancel_intent(
        self,
        *,
        intent_id: UUID,
        actor_identity: str,
        reason: str = "",
    ) -> TreasurySettlementIntent:
        return await self._terminal_transition(
            intent_id,
            actor_identity,
            terminal_status="cancelled",
            event_type="intent_cancelled",
            details={"reason": reason},
        )

    async def expire_intent(
        self,
        *,
        intent_id: UUID,
        actor_identity: str = "system",
    ) -> TreasurySettlementIntent:
        async with self.session.begin_nested():
            intent = await self.session.scalar(
                select(TreasurySettlementIntent)
                .where(TreasurySettlementIntent.id == intent_id)
                .with_for_update()
            )
            if intent is None:
                raise LookupError("Treasury settlement intent was not found")
            if intent.status != "awaiting_approval":
                return intent
            if intent.expires_at > datetime.now(UTC):
                raise TreasuryIntentError("Intent has not expired")
            intent.status = "expired"
            await self._audit(
                intent.id,
                actor_identity,
                "intent_expired",
                {},
            )
            await self.session.flush()
            return intent

    async def _terminal_transition(
        self,
        intent_id: UUID,
        actor_identity: str,
        *,
        terminal_status: str,
        event_type: str,
        details: dict,
    ) -> TreasurySettlementIntent:
        async with self.session.begin_nested():
            intent = await self.session.scalar(
                select(TreasurySettlementIntent)
                .where(TreasurySettlementIntent.id == intent_id)
                .with_for_update()
            )
            if intent is None:
                raise LookupError("Treasury settlement intent was not found")
            if intent.status != "awaiting_approval":
                return intent
            intent.status = terminal_status
            await self._audit(intent.id, actor_identity, event_type, details)
            await self.session.flush()
            return intent

    async def _fingerprint_matches(self, intent: TreasurySettlementIntent) -> bool:
        reconstructed = self.fingerprint(
            treasury_account_id=intent.treasury_account_id,
            network_id=intent.network_id,
            asset_token_id=intent.asset_token_id,
            destination_address=intent.destination_address,
            amount_base_units=int(intent.amount_base_units),
            estimated_network_fee=Decimal(intent.estimated_network_fee),
            policy_version=intent.policy_version,
            owner_identity=intent.owner_identity,
            expires_at=intent.expires_at,
        )
        return reconstructed == intent.intent_fingerprint

    async def _base_units_to_asset(
        self,
        asset_token_id: int,
        amount_base_units: int,
    ) -> Decimal:
        token = await self.session.get(SupportedToken, asset_token_id)
        if token is None:
            raise LookupError("Treasury asset was not found")
        decimals = token.decimals
        return Decimal(amount_base_units) / Decimal(10**decimals)

    async def _expected_treasury_balance(
        self,
        treasury: TreasuryAccount,
    ) -> Decimal:
        result = await self.session.scalar(
            select(
                func.coalesce(
                    func.sum(
                        case(
                            (FinancialPosting.side == "credit", FinancialPosting.amount),
                            else_=-FinancialPosting.amount,
                        )
                    ),
                    ZERO,
                )
            )
            .join(
                FinancialJournal,
                FinancialJournal.id == FinancialPosting.journal_id,
            )
            .where(
                FinancialPosting.account_id == treasury.financial_account_id,
                FinancialJournal.status == "posted",
            )
        )
        return Decimal(str(result or 0))

    async def _enforce_daily_and_scoped_limits(
        self,
        *,
        treasury: TreasuryAccount,
        policy: TreasuryApprovalPolicy,
        amount_asset: Decimal,
    ) -> None:
        now = datetime.now(UTC)
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        active_statuses = ("awaiting_approval", "approved")
        existing = list(
            (
                await self.session.scalars(
                    select(TreasurySettlementIntent).where(
                        TreasurySettlementIntent.treasury_account_id
                        == treasury.id,
                        TreasurySettlementIntent.status.in_(active_statuses),
                        TreasurySettlementIntent.created_at >= start,
                    )
                )
            ).all()
        )
        daily_amount = await self._sum_intent_asset_amount(existing)
        if Decimal(policy.daily_limit) > ZERO:
            if daily_amount + amount_asset > Decimal(policy.daily_limit):
                raise TreasuryIntentError("Daily limit exceeded")

        network_intents = [
            item for item in existing if item.network_id == treasury.network_id
        ]
        network_amount = await self._sum_intent_asset_amount(network_intents)
        if Decimal(policy.network_limit) > ZERO:
            if network_amount + amount_asset > Decimal(policy.network_limit):
                raise TreasuryIntentError("Network limit exceeded")

        asset_intents = [
            item for item in existing if item.asset_token_id == treasury.asset_token_id
        ]
        asset_amount = await self._sum_intent_asset_amount(asset_intents)
        if Decimal(policy.asset_limit) > ZERO:
            if asset_amount + amount_asset > Decimal(policy.asset_limit):
                raise TreasuryIntentError("Asset limit exceeded")

    async def _sum_intent_asset_amount(
        self,
        intents: list[TreasurySettlementIntent],
    ) -> Decimal:
        total = ZERO
        for intent in intents:
            total += await self._base_units_to_asset(
                intent.asset_token_id,
                int(intent.amount_base_units),
            )
        return total

    async def _audit(
        self,
        intent_id: UUID | None,
        actor_identity: str,
        event_type: str,
        details: dict,
    ) -> None:
        if intent_id is None:
            return
        event = TreasurySettlementAuditEvent(
            intent_id=intent_id,
            actor_identity=actor_identity,
            event_type=event_type,
            event_details=str(details),
        )
        self.session.add(event)
        await self.session.flush()

    @staticmethod
    def _validated_key(key: str) -> str:
        normalized = key.strip()
        if not normalized or len(normalized) > 128:
            raise ValueError("A valid idempotency key is required")
        return normalized
