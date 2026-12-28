from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.tron_mainnet import (
    TRON_MAINNET_NETWORK_KEY,
    validate_mainnet_usdt_identity,
)
from app.database.enums import AssetKind
from app.database.models import (
    BingxPayoutDestinationApproval,
    BingxPayoutDestinationApprovalEvent,
    BingxPayoutDestinationAuditEvent,
    BingxPayoutDestinationVersion,
    SupportedNetwork,
    SupportedToken,
)
from app.services.tron_wallet import validate_tron_address

DESTINATION_APPROVAL_TTL = timedelta(hours=24)
DESTINATION_APPROVAL_SOURCE = "bingx_official_ui"
DESTINATION_ASSET = "USDT"
SHASTA_NETWORK_KEY = "tron_shasta"
_SUPPORTED_DESTINATION_NETWORKS = frozenset(
    {SHASTA_NETWORK_KEY, TRON_MAINNET_NETWORK_KEY}
)
_EVIDENCE_HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class BingxDestinationApprovalError(RuntimeError):
    pass


class BingxDestinationApprovalService:
    def __init__(
        self,
        session: AsyncSession,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.session = session
        self._clock = clock or (lambda: datetime.now(UTC))

    async def propose(
        self,
        *,
        address: str,
        actor_telegram_id: int,
        confirmed_asset: str,
        confirmed_network: str,
        evidence_reference: str,
        reason: str,
        idempotency_key: str,
        evidence_hash: str | None = None,
    ) -> BingxPayoutDestinationVersion:
        actor = self._authorized_actor(actor_telegram_id)
        key = self._validated_key(idempotency_key)
        canonical_address = validate_tron_address(address.strip())
        self._validate_confirmation(confirmed_asset, confirmed_network)
        reference = self._required_text(evidence_reference, "Evidence reference", 512)
        normalized_reason = self._required_text(reason, "Reason", 2000)
        digest = self._evidence_digest(reference, evidence_hash)
        now = self._now()

        async with self.session.begin_nested():
            await self._require_read_committed()
            network, token = await self._lock_network_and_token(confirmed_network)

            existing = await self.session.scalar(
                select(BingxPayoutDestinationVersion)
                .where(
                    BingxPayoutDestinationVersion.registration_idempotency_key == key
                )
                .with_for_update()
            )
            if existing is not None:
                approval = await self.session.scalar(
                    select(BingxPayoutDestinationApproval).where(
                        BingxPayoutDestinationApproval.destination_version_id
                        == existing.id,
                        BingxPayoutDestinationApproval.approval_role == "proposer",
                    )
                )
                if (
                    existing.network_id != network.id
                    or existing.asset_token_id != token.id
                    or existing.destination_address != canonical_address
                    or approval is None
                    or approval.approver_telegram_id != actor
                    or approval.evidence_reference != reference
                    or approval.evidence_hash != digest
                    or approval.reason != normalized_reason
                ):
                    raise BingxDestinationApprovalError(
                        "Proposal idempotency key is bound to another request"
                    )
                return existing

            pending = await self.session.scalar(
                select(BingxPayoutDestinationVersion)
                .where(
                    BingxPayoutDestinationVersion.exchange == "bingx",
                    BingxPayoutDestinationVersion.network_id == network.id,
                    BingxPayoutDestinationVersion.asset_token_id == token.id,
                    BingxPayoutDestinationVersion.status == "pending_approval",
                )
                .with_for_update()
            )
            if pending is not None:
                raise BingxDestinationApprovalError(
                    "A destination proposal is already awaiting approval"
                )

            if await self.session.scalar(
                select(BingxPayoutDestinationVersion.id).where(
                    BingxPayoutDestinationVersion.exchange == "bingx",
                    BingxPayoutDestinationVersion.network_id == network.id,
                    BingxPayoutDestinationVersion.asset_token_id == token.id,
                    BingxPayoutDestinationVersion.status == "active",
                    BingxPayoutDestinationVersion.destination_address
                    == canonical_address,
                )
            ):
                raise BingxDestinationApprovalError(
                    "The proposed address is already active"
                )

            next_version = await self.session.scalar(
                select(
                    func.coalesce(
                        func.max(BingxPayoutDestinationVersion.version_number),
                        0,
                    )
                ).where(
                    BingxPayoutDestinationVersion.exchange == "bingx",
                    BingxPayoutDestinationVersion.network_id == network.id,
                    BingxPayoutDestinationVersion.asset_token_id == token.id,
                )
            )
            destination = BingxPayoutDestinationVersion(
                network_id=network.id,
                asset_token_id=token.id,
                version_number=int(next_version or 0) + 1,
                destination_address=canonical_address,
                address_fingerprint=hashlib.sha256(
                    canonical_address.encode("ascii")
                ).hexdigest(),
                verification_evidence_hash=digest,
                verified_by="not_verified",
                verified_at=None,
                proposed_by_telegram_id=actor,
                proposed_at=now,
                status="pending_approval",
                registration_idempotency_key=key,
            )
            self.session.add(destination)
            await self.session.flush()
            approval = self._approval_record(
                destination=destination,
                network_key=network.key,
                actor=actor,
                role="proposer",
                evidence_reference=reference,
                evidence_hash=digest,
                reason=normalized_reason,
                approved_at=now,
                idempotency_key=self._derived_key("proposal", key),
            )
            self.session.add(approval)
            await self.session.flush()
            self.session.add(
                BingxPayoutDestinationAuditEvent(
                    idempotency_key=self._derived_key("proposal-audit", key),
                    destination_version_id=destination.id,
                    event_type="proposed",
                    actor_identity=f"telegram:{actor}",
                    reason=normalized_reason,
                    evidence_hash=digest,
                )
            )
            await self.session.flush()
            return destination

    async def approve(
        self,
        *,
        destination_version_id: UUID,
        actor_telegram_id: int,
        confirmed_address: str,
        confirmed_asset: str,
        confirmed_network: str,
        evidence_reference: str,
        reason: str,
        idempotency_key: str,
        evidence_hash: str | None = None,
    ) -> BingxPayoutDestinationVersion:
        actor = self._authorized_actor(actor_telegram_id)
        key = self._validated_key(idempotency_key)
        reference = self._required_text(evidence_reference, "Evidence reference", 512)
        normalized_reason = self._required_text(reason, "Reason", 2000)
        self._validate_confirmation(confirmed_asset, confirmed_network)
        digest = self._evidence_digest(reference, evidence_hash)
        now = self._now()

        async with self.session.begin_nested():
            await self._require_read_committed()
            reference_row = await self.session.get(
                BingxPayoutDestinationVersion,
                destination_version_id,
            )
            if reference_row is None:
                raise LookupError("BingX destination proposal was not found")
            network, token = await self._lock_network_and_token(confirmed_network)
            if (
                reference_row.network_id != network.id
                or reference_row.asset_token_id != token.id
            ):
                raise BingxDestinationApprovalError(
                    "Destination proposal does not match the confirmed TRON USDT network"
                )
            destination = await self.session.scalar(
                select(BingxPayoutDestinationVersion)
                .where(BingxPayoutDestinationVersion.id == destination_version_id)
                .with_for_update()
            )
            if destination is None:
                raise LookupError("BingX destination proposal was not found")

            try:
                canonical_confirmation = validate_tron_address(
                    confirmed_address.strip()
                )
            except ValueError:
                raise BingxDestinationApprovalError(
                    "Reviewer must confirm the complete canonical destination address"
                ) from None
            if canonical_confirmation != destination.destination_address:
                raise BingxDestinationApprovalError(
                    "Confirmed address does not match the proposed destination"
                )

            existing = await self.session.scalar(
                select(BingxPayoutDestinationApproval).where(
                    BingxPayoutDestinationApproval.idempotency_key == key
                )
            )
            if existing is not None:
                if (
                    existing.destination_version_id != destination.id
                    or existing.approver_telegram_id != actor
                    or existing.approval_role != "reviewer"
                    or existing.address_fingerprint != destination.address_fingerprint
                    or existing.evidence_reference != reference
                    or existing.evidence_hash != digest
                    or existing.reason != normalized_reason
                ):
                    raise BingxDestinationApprovalError(
                        "Approval idempotency key is bound to another request"
                    )
                if existing.expires_at <= now or await self._has_invalidation(existing.id):
                    raise BingxDestinationApprovalError(
                        "Destination approval has expired or been invalidated"
                    )
                return destination

            if destination.status != "pending_approval":
                raise BingxDestinationApprovalError(
                    "Destination is not awaiting a second administrator"
                )
            proposer = await self.session.scalar(
                select(BingxPayoutDestinationApproval)
                .where(
                    BingxPayoutDestinationApproval.destination_version_id
                    == destination.id,
                    BingxPayoutDestinationApproval.approval_role == "proposer",
                )
                .with_for_update()
            )
            if proposer is None or proposer.expires_at <= now:
                raise BingxDestinationApprovalError(
                    "Destination proposal is missing a current proposer approval"
                )
            if proposer.approver_telegram_id == actor:
                raise BingxDestinationApprovalError(
                    "A different administrator must approve the proposal"
                )
            if await self._has_invalidation(proposer.id):
                raise BingxDestinationApprovalError(
                    "Proposer approval has been revoked or disputed"
                )
            if await self.session.scalar(
                select(BingxPayoutDestinationApproval.id).where(
                    BingxPayoutDestinationApproval.destination_version_id
                    == destination.id,
                    BingxPayoutDestinationApproval.approver_telegram_id == actor,
                )
            ):
                raise BingxDestinationApprovalError(
                    "Administrator has already acted on this destination version"
                )

            approval = self._approval_record(
                destination=destination,
                network_key=network.key,
                actor=actor,
                role="reviewer",
                evidence_reference=reference,
                evidence_hash=digest,
                reason=normalized_reason,
                approved_at=now,
                idempotency_key=key,
            )
            self.session.add(approval)
            await self.session.flush()
            self.session.add(
                BingxPayoutDestinationAuditEvent(
                    idempotency_key=self._derived_key("approval-audit", key),
                    destination_version_id=destination.id,
                    event_type="approval_granted",
                    actor_identity=f"telegram:{actor}",
                    reason=normalized_reason,
                    evidence_hash=digest,
                )
            )
            await self.session.flush()

            approvals = list(
                (
                    await self.session.scalars(
                        select(BingxPayoutDestinationApproval)
                        .where(
                            BingxPayoutDestinationApproval.destination_version_id
                            == destination.id
                        )
                        .order_by(BingxPayoutDestinationApproval.approval_role)
                        .with_for_update()
                    )
                ).all()
            )
            if not self._approvals_current(
                approvals,
                destination,
                now,
                network.key,
            ):
                raise BingxDestinationApprovalError(
                    "Destination does not have two current distinct approvals"
                )

            old_active = await self.session.scalar(
                select(BingxPayoutDestinationVersion)
                .where(
                    BingxPayoutDestinationVersion.exchange == "bingx",
                    BingxPayoutDestinationVersion.network_id == network.id,
                    BingxPayoutDestinationVersion.asset_token_id == token.id,
                    BingxPayoutDestinationVersion.status == "active",
                )
                .with_for_update()
            )
            if old_active is not None:
                old_active.status = "retired"
                old_active.retired_at = now
                old_active.retired_by = f"telegram:{actor}"
                old_active.retirement_reason = (
                    f"Superseded by approved destination version {destination.version_number}"
                )
                await self.session.flush()
                self.session.add(
                    BingxPayoutDestinationAuditEvent(
                        idempotency_key=self._derived_key(
                            "retirement", str(old_active.id)
                        ),
                        destination_version_id=old_active.id,
                        event_type="retired",
                        actor_identity=f"telegram:{actor}",
                        reason=old_active.retirement_reason,
                        evidence_hash=old_active.verification_evidence_hash,
                    )
                )

            destination.status = "active"
            await self.session.flush()
            self.session.add(
                BingxPayoutDestinationAuditEvent(
                    idempotency_key=self._derived_key(
                        "activation", str(destination.id)
                    ),
                    destination_version_id=destination.id,
                    event_type="activated",
                    actor_identity=f"telegram:{actor}",
                    reason="Two distinct administrators confirmed BingX USDT TRC-20 destination",
                    evidence_hash=digest,
                )
            )
            await self.session.flush()
            return destination

    async def invalidate_approval(
        self,
        *,
        approval_id: UUID,
        actor_telegram_id: int,
        event_type: Literal["revoked", "disputed"],
        reason: str,
        idempotency_key: str,
    ) -> BingxPayoutDestinationVersion:
        actor = self._authorized_actor(actor_telegram_id)
        key = self._validated_key(idempotency_key)
        normalized_reason = self._required_text(reason, "Reason", 2000)
        if event_type not in {"revoked", "disputed"}:
            raise ValueError("Unsupported destination approval event")

        async with self.session.begin_nested():
            await self._require_read_committed()
            approval_ref = await self.session.get(
                BingxPayoutDestinationApproval,
                approval_id,
            )
            if approval_ref is None:
                raise LookupError("Destination approval was not found")
            network_key = await self.session.scalar(
                select(SupportedNetwork.key)
                .join(
                    BingxPayoutDestinationVersion,
                    BingxPayoutDestinationVersion.network_id == SupportedNetwork.id,
                )
                .where(
                    BingxPayoutDestinationVersion.id
                    == approval_ref.destination_version_id
                )
            )
            if network_key is None:
                raise BingxDestinationApprovalError(
                    "Destination network identity is missing"
                )
            network, token = await self._lock_network_and_token(network_key)
            destination_id = await self.session.scalar(
                select(BingxPayoutDestinationVersion.id).where(
                    BingxPayoutDestinationVersion.id
                    == approval_ref.destination_version_id,
                    BingxPayoutDestinationVersion.network_id == network.id,
                    BingxPayoutDestinationVersion.asset_token_id == token.id,
                )
            )
            if destination_id is None:
                raise BingxDestinationApprovalError(
                    "Approval does not belong to the configured TRON USDT asset"
                )
            destination = await self.session.scalar(
                select(BingxPayoutDestinationVersion)
                .where(BingxPayoutDestinationVersion.id == destination_id)
                .with_for_update()
            )
            approval = await self.session.scalar(
                select(BingxPayoutDestinationApproval)
                .where(BingxPayoutDestinationApproval.id == approval_id)
                .with_for_update()
            )
            if destination is None or approval is None:
                raise LookupError("Destination approval was not found")
            existing = await self.session.scalar(
                select(BingxPayoutDestinationApprovalEvent).where(
                    BingxPayoutDestinationApprovalEvent.idempotency_key == key
                )
            )
            if existing is not None:
                if (
                    existing.approval_id != approval.id
                    or existing.actor_telegram_id != actor
                    or existing.event_type != event_type
                    or existing.reason != normalized_reason
                ):
                    raise BingxDestinationApprovalError(
                        "Invalidation idempotency key is bound to another event"
                    )
                return destination
            if await self._has_invalidation(approval.id):
                raise BingxDestinationApprovalError(
                    "Destination approval has already been invalidated"
                )

            self.session.add(
                BingxPayoutDestinationApprovalEvent(
                    idempotency_key=key,
                    approval_id=approval.id,
                    destination_version_id=destination.id,
                    actor_telegram_id=actor,
                    event_type=event_type,
                    reason=normalized_reason,
                )
            )
            await self.session.flush()
            if destination.status in {"active", "pending_approval"}:
                destination.status = "suspended"
                await self.session.flush()
            audit_type = (
                "approval_revoked" if event_type == "revoked" else "disputed"
            )
            self.session.add(
                BingxPayoutDestinationAuditEvent(
                    idempotency_key=self._derived_key("invalidation-audit", key),
                    destination_version_id=destination.id,
                    event_type=audit_type,
                    actor_identity=f"telegram:{actor}",
                    reason=normalized_reason,
                    evidence_hash=approval.evidence_hash
                    or destination.verification_evidence_hash,
                )
            )
            if destination.status == "suspended":
                self.session.add(
                    BingxPayoutDestinationAuditEvent(
                        idempotency_key=self._derived_key(
                            "suspension-audit", str(destination.id)
                        ),
                        destination_version_id=destination.id,
                        event_type="suspended",
                        actor_identity=f"telegram:{actor}",
                        reason=normalized_reason,
                        evidence_hash=approval.evidence_hash
                        or destination.verification_evidence_hash,
                    )
                )
            await self.session.flush()
            return destination

    async def require_current_approvals(
        self,
        destination: BingxPayoutDestinationVersion,
        *,
        now: datetime | None = None,
        lock: bool = True,
    ) -> tuple[BingxPayoutDestinationApproval, ...]:
        current_time = now or self._now()
        if destination.status != "active":
            raise BingxDestinationApprovalError(
                "Payout destination is not active"
            )
        pending = await self.session.scalar(
            select(BingxPayoutDestinationVersion.id).where(
                BingxPayoutDestinationVersion.exchange == "bingx",
                BingxPayoutDestinationVersion.network_id == destination.network_id,
                BingxPayoutDestinationVersion.asset_token_id
                == destination.asset_token_id,
                BingxPayoutDestinationVersion.status == "pending_approval",
            )
        )
        if pending is not None:
            raise BingxDestinationApprovalError(
                "Destination rotation is in progress"
            )
        statement = (
            select(BingxPayoutDestinationApproval)
            .where(
                BingxPayoutDestinationApproval.destination_version_id
                == destination.id
            )
            .order_by(BingxPayoutDestinationApproval.approval_role)
        )
        if lock:
            statement = statement.with_for_update()
        approvals = tuple((await self.session.scalars(statement)).all())
        network_key = await self.session.scalar(
            select(SupportedNetwork.key).where(
                SupportedNetwork.id == destination.network_id
            )
        )
        if network_key not in _SUPPORTED_DESTINATION_NETWORKS or not self._approvals_current(
            approvals, destination, current_time, network_key
        ):
            raise BingxDestinationApprovalError(
                "Destination lacks two valid, distinct administrator approvals"
            )
        for approval in approvals:
            if await self._has_invalidation(approval.id):
                raise BingxDestinationApprovalError(
                    "Destination approval has been revoked or disputed"
                )
        return approvals

    async def _lock_network_and_token(
        self,
        network_key: str,
    ) -> tuple[SupportedNetwork, SupportedToken]:
        if network_key not in _SUPPORTED_DESTINATION_NETWORKS:
            raise BingxDestinationApprovalError(
                "Only TRON Shasta and the inactive TRON Mainnet identity are supported"
            )
        network = await self.session.scalar(
            select(SupportedNetwork)
            .where(SupportedNetwork.key == network_key)
            .with_for_update()
        )
        if network is None:
            raise BingxDestinationApprovalError(
                "Configured TRON network metadata is missing"
            )
        token = await self.session.scalar(
            select(SupportedToken)
            .where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == DESTINATION_ASSET,
            )
            .with_for_update()
        )
        if token is None or token.kind != AssetKind.TRC20 or token.decimals != 6:
            raise BingxDestinationApprovalError(
                "USDT TRC-20 metadata is not configured for the requested network"
            )
        if network_key == SHASTA_NETWORK_KEY:
            if (
                network.network_family != "tron"
                or network.chain_id is not None
                or network.is_testnet is not True
                or network.is_active is not True
                or token.is_active is not True
                or not token.contract_address
            ):
                raise BingxDestinationApprovalError(
                    "Configured TRON Shasta USDT TRC-20 metadata is invalid"
                )
        else:
            if not token.contract_address:
                raise BingxDestinationApprovalError(
                    "TRON Mainnet USDT contract metadata is missing"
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
                raise BingxDestinationApprovalError(
                    "TRON Mainnet USDT must remain inactive and match the official contract"
                ) from exc
        return network, token

    async def _has_invalidation(self, approval_id: UUID) -> bool:
        return (
            await self.session.scalar(
                select(BingxPayoutDestinationApprovalEvent.idempotency_key)
                .where(
                    BingxPayoutDestinationApprovalEvent.approval_id == approval_id
                )
                .limit(1)
            )
        ) is not None

    def _approval_record(
        self,
        *,
        destination: BingxPayoutDestinationVersion,
        network_key: str,
        actor: int,
        role: Literal["proposer", "reviewer"],
        evidence_reference: str,
        evidence_hash: str | None,
        reason: str,
        approved_at: datetime,
        idempotency_key: str,
    ) -> BingxPayoutDestinationApproval:
        return BingxPayoutDestinationApproval(
            destination_version_id=destination.id,
            address_fingerprint=destination.address_fingerprint,
            approver_telegram_id=actor,
            approval_role=role,
            confirmed_asset=DESTINATION_ASSET,
            confirmed_network=network_key,
            evidence_source=DESTINATION_APPROVAL_SOURCE,
            evidence_reference=evidence_reference,
            evidence_hash=evidence_hash,
            reason=reason,
            idempotency_key=idempotency_key,
            approved_at=approved_at,
            expires_at=approved_at + DESTINATION_APPROVAL_TTL,
        )

    def _approvals_current(
        self,
        approvals: tuple[BingxPayoutDestinationApproval, ...]
        | list[BingxPayoutDestinationApproval],
        destination: BingxPayoutDestinationVersion,
        now: datetime,
        network_key: str,
    ) -> bool:
        if len(approvals) != 2:
            return False
        if {approval.approval_role for approval in approvals} != {
            "proposer",
            "reviewer",
        }:
            return False
        if len({approval.approver_telegram_id for approval in approvals}) != 2:
            return False
        allowed_admins = get_settings().admin_id_set
        if not {
            approval.approver_telegram_id for approval in approvals
        }.issubset(allowed_admins):
            return False
        return all(
            approval.destination_version_id == destination.id
            and approval.address_fingerprint == destination.address_fingerprint
            and approval.confirmed_asset == DESTINATION_ASSET
            and approval.confirmed_network == network_key
            and approval.evidence_source == DESTINATION_APPROVAL_SOURCE
            and bool(approval.evidence_reference.strip())
            and bool(approval.reason.strip())
            and approval.approved_at <= now < approval.expires_at
            and approval.expires_at - approval.approved_at
            <= DESTINATION_APPROVAL_TTL
            for approval in approvals
        )

    @staticmethod
    def _authorized_actor(actor_telegram_id: int) -> int:
        if (
            isinstance(actor_telegram_id, bool)
            or not isinstance(actor_telegram_id, int)
            or actor_telegram_id <= 0
        ):
            raise ValueError("Administrator Telegram ID must be a positive integer")
        if actor_telegram_id not in get_settings().admin_id_set:
            raise PermissionError("Administrator is not in the configured ADMIN_IDS allowlist")
        return actor_telegram_id

    @staticmethod
    def _validate_confirmation(asset: str, network: str) -> None:
        if asset != DESTINATION_ASSET:
            raise BingxDestinationApprovalError(
                "Administrator must explicitly confirm USDT"
            )
        if network not in _SUPPORTED_DESTINATION_NETWORKS:
            raise BingxDestinationApprovalError(
                "Administrator must explicitly confirm TRON Shasta or TRON Mainnet TRC-20"
            )

    @staticmethod
    def _required_text(value: str, label: str, maximum: int) -> str:
        normalized = value.strip()
        if not normalized or len(normalized) > maximum:
            raise ValueError(f"{label} must be 1 to {maximum} characters")
        return normalized

    @staticmethod
    def _evidence_digest(reference: str, evidence_hash: str | None) -> str:
        if evidence_hash is None:
            return hashlib.sha256(reference.encode("utf-8")).hexdigest()
        normalized = evidence_hash.strip().lower()
        if _EVIDENCE_HASH_PATTERN.fullmatch(normalized) is None:
            raise ValueError("Evidence hash must be a SHA-256 hex digest")
        return normalized

    @staticmethod
    def _validated_key(value: str) -> str:
        key = value.strip()
        if not key or len(key) > 128:
            raise ValueError("Idempotency key must be 1 to 128 characters")
        return key

    @staticmethod
    def _derived_key(action: str, key: str) -> str:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return f"stage26531:{action}:{digest}"

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Destination approval clock must return timezone-aware UTC")
        return now.astimezone(UTC)

    async def _require_read_committed(self) -> None:
        isolation = await self.session.scalar(text("SHOW transaction_isolation"))
        if isolation != "read committed":
            raise BingxDestinationApprovalError(
                "Destination approval requires READ COMMITTED isolation"
            )
