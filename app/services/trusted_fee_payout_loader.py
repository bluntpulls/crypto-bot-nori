from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tron_trc20_offline import (
    FeePayoutIntentSnapshot,
    TreasurySenderSnapshot,
)
from app.database.enums import AssetKind
from app.database.models import (
    BingxPayoutDestinationAuditEvent,
    BingxPayoutDestinationVersion,
    FeeAssessment,
    FeePayout,
    FeePayoutAuditEvent,
    FeePayoutOutbox,
    FinancialAccount,
    FinancialJournal,
    FinancialOperation,
    SupportedNetwork,
    SupportedToken,
    TransferQuote,
    TreasuryAccount,
    TreasuryAddressVerification,
    TreasuryApprovalPolicy,
    TreasuryCustodyRecord,
    TreasuryDestinationAllowlist,
    TreasurySignerIdentity,
)
from app.services.bingx_destination_approval import (
    BingxDestinationApprovalError,
    BingxDestinationApprovalService,
)
from app.services.fee_payout_fingerprint import compute_fee_payout_intent_fingerprint
from app.services.transfer_quote_service import (
    MINIMUM_TRANSFER_USD,
    PLATFORM_FEE_USDT,
    POLICY_VERSION,
)
from app.services.tron_wallet import validate_tron_address

_USDT_DECIMALS = 6
_USDT_BASE_UNITS = 20_000_000


class TrustedPayoutLoadError(RuntimeError):
    pass


@dataclass(frozen=True)
class DestinationApprovalEvidence:
    approval_id: UUID
    role: str
    approver_telegram_id: int
    approved_at: datetime
    expires_at: datetime
    evidence_reference: str
    evidence_hash: str | None


@dataclass(frozen=True)
class TrustedPayoutEvidenceBundle:
    payout_snapshot: FeePayoutIntentSnapshot
    treasury_sender_snapshot: TreasurySenderSnapshot
    payout_fingerprint: str
    intent_fingerprint: str
    quote_id: UUID
    fee_token_id: int
    destination_approvals: tuple[DestinationApprovalEvidence, ...]
    destination_provenance: str
    network_key: str
    network_family: str
    network_chain_id: int | None
    network_is_testnet: bool
    network_identity_verified: bool
    token_contract_address: str
    token_contract_identity_verified: bool
    treasury_signer_id: str
    treasury_public_key_fingerprint: str
    treasury_address_record_status_verified: bool
    treasury_policy_requires_two_approvers: bool
    treasury_payout_authorization_verified: bool
    evidence_valid_until: datetime
    offline_validator_ready: bool
    execution_eligible: bool
    blockers: tuple[str, ...]


@dataclass(frozen=True)
class OfflinePayoutValidationGate:
    payout_id: UUID
    evidence: TrustedPayoutEvidenceBundle
    validation: None
    ready: bool
    blockers: tuple[str, ...]


class TrustedFeePayoutLoader:
    """Build read-only payout evidence from a caller-owned PostgreSQL transaction."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.session = session
        self._clock = clock or (lambda: datetime.now(UTC))

    async def load(self, payout_id: UUID) -> TrustedPayoutEvidenceBundle:
        if not self.session.in_transaction():
            raise TrustedPayoutLoadError(
                "Trusted payout loading requires a caller-owned transaction"
            )
        isolation = await self.session.scalar(text("SHOW transaction_isolation"))
        if isolation != "read committed":
            raise TrustedPayoutLoadError(
                "Trusted payout loading requires READ COMMITTED isolation"
            )
        load_time = self._now()

        payout_ref = await self.session.execute(
            select(FeePayout.fee_assessment_id, FeePayout.destination_version_id).where(
                FeePayout.id == payout_id
            )
        )
        payout_identity = payout_ref.one_or_none()
        if payout_identity is None:
            raise LookupError("Fee payout was not found")
        fee_assessment_id, destination_version_id = payout_identity

        operation_id = await self.session.scalar(
            select(FeeAssessment.operation_id).where(
                FeeAssessment.id == fee_assessment_id
            )
        )
        if operation_id is None:
            raise TrustedPayoutLoadError(
                "Fee assessment does not identify an originating operation"
            )

        operation = await self.session.scalar(
            select(FinancialOperation)
            .where(FinancialOperation.id == operation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if operation is None:
            raise TrustedPayoutLoadError("Originating operation was not found")

        quote = await self.session.scalar(
            select(TransferQuote)
            .where(TransferQuote.id == operation.quote_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if quote is None or quote.operation_type != operation.operation_type:
            raise TrustedPayoutLoadError(
                "Originating operation does not match its immutable quote"
            )

        assessment = await self.session.scalar(
            select(FeeAssessment)
            .where(FeeAssessment.id == fee_assessment_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if assessment is None or assessment.operation_id != operation.id:
            raise TrustedPayoutLoadError(
                "Fee assessment does not match the originating operation"
            )

        payout = await self.session.scalar(
            select(FeePayout)
            .where(FeePayout.id == payout_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            payout is None
            or payout.fee_assessment_id != assessment.id
            or payout.destination_version_id != destination_version_id
        ):
            raise TrustedPayoutLoadError(
                "Payout identity changed while trusted data was being loaded"
            )

        outbox = await self.session.scalar(
            select(FeePayoutOutbox)
            .where(FeePayoutOutbox.payout_id == payout.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if outbox is None:
            raise TrustedPayoutLoadError("Payout outbox record is missing")

        fee_token = await self.session.scalar(
            select(SupportedToken)
            .where(SupportedToken.id == assessment.fee_token_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if fee_token is None:
            raise TrustedPayoutLoadError("Fee token metadata is missing")
        self._verify_accounting(operation, quote, assessment, payout, outbox, fee_token)
        payout_audits = list(
            (
                await self.session.scalars(
                    select(FeePayoutAuditEvent)
                    .where(FeePayoutAuditEvent.payout_id == payout.id)
                    .with_for_update()
                )
            ).all()
        )
        if (
            len(payout_audits) != 1
            or payout_audits[0].event_type != "queued"
            or payout_audits[0].new_status != "queued"
            or payout_audits[0].previous_status is not None
            or payout_audits[0].idempotency_key
            != f"{payout.idempotency_key}:queued"
        ):
            raise TrustedPayoutLoadError(
                "Payout does not have exactly one append-only queued audit event"
            )
        await self._verify_accrual_journal(operation.id)

        destination_identity_result = await self.session.execute(
            select(
                BingxPayoutDestinationVersion.network_id,
                BingxPayoutDestinationVersion.asset_token_id,
            ).where(BingxPayoutDestinationVersion.id == destination_version_id)
        )
        destination_identity = destination_identity_result.one_or_none()
        if destination_identity is None:
            raise TrustedPayoutLoadError("Payout destination network is missing")
        destination_network_id, destination_token_id = destination_identity
        network = await self.session.scalar(
            select(SupportedNetwork)
            .where(SupportedNetwork.id == destination_network_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if network is None:
            raise TrustedPayoutLoadError("Payout destination network is missing")
        token = await self.session.scalar(
            select(SupportedToken)
            .where(
                SupportedToken.id == destination_token_id,
                SupportedToken.network_id == destination_network_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if token is None:
            raise TrustedPayoutLoadError("Payout destination token metadata is missing")
        destination = await self.session.scalar(
            select(BingxPayoutDestinationVersion)
            .where(BingxPayoutDestinationVersion.id == destination_version_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if destination is None:
            raise TrustedPayoutLoadError("Payout destination version is missing")
        self._verify_destination(network, token, destination)
        if payout.intent_fingerprint is None:
            raise TrustedPayoutLoadError(
                "Payout predates the trusted immutable intent fingerprint"
            )
        expected_intent_fingerprint = compute_fee_payout_intent_fingerprint(
            payout_id=payout.id,
            operation=operation,
            quote=quote,
            assessment=assessment,
            fee_token=fee_token,
            destination=destination,
            network=network,
            destination_token=token,
            amount_base_units=int(self._database_decimal(payout.amount_base_units)),
            fee_policy_version=payout.fee_policy_version,
        )
        if payout.intent_fingerprint != expected_intent_fingerprint:
            raise TrustedPayoutLoadError(
                "Stored immutable payout intent fingerprint does not match source records"
            )

        approval_service = BingxDestinationApprovalService(
            self.session,
            clock=self._clock,
        )
        try:
            approvals = await approval_service.require_current_approvals(
                destination,
                now=load_time,
                lock=True,
            )
        except BingxDestinationApprovalError as exc:
            raise TrustedPayoutLoadError(str(exc)) from exc
        destination_audits = list(
            (
                await self.session.scalars(
                    select(BingxPayoutDestinationAuditEvent)
                    .where(
                        BingxPayoutDestinationAuditEvent.destination_version_id
                        == destination.id
                    )
                    .order_by(BingxPayoutDestinationAuditEvent.created_at)
                    .with_for_update()
                )
            ).all()
        )
        approval_by_role = {
            approval.approval_role: approval for approval in approvals
        }
        if (
            len(destination_audits) != 3
            or {event.event_type for event in destination_audits}
            != {"proposed", "approval_granted", "activated"}
            or destination.proposed_by_telegram_id
            != approval_by_role["proposer"].approver_telegram_id
            or destination.proposed_at is None
            or destination.verified_at is not None
            or destination.verified_by != "not_verified"
            or not any(
                event.event_type == "proposed"
                and event.actor_identity
                == f"telegram:{approval_by_role['proposer'].approver_telegram_id}"
                for event in destination_audits
            )
            or not any(
                event.event_type == "approval_granted"
                and event.actor_identity
                == f"telegram:{approval_by_role['reviewer'].approver_telegram_id}"
                for event in destination_audits
            )
            or not any(
                event.event_type == "activated"
                and event.actor_identity
                == f"telegram:{approval_by_role['reviewer'].approver_telegram_id}"
                for event in destination_audits
            )
        ):
            raise TrustedPayoutLoadError(
                "Destination version lacks a consistent append-only proposal and approval history"
            )

        treasury = await self.session.scalar(
            select(TreasuryAccount)
            .where(
                TreasuryAccount.network_id == network.id,
                TreasuryAccount.asset_token_id == token.id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if treasury is None or treasury.status != "active" or not treasury.address:
            raise TrustedPayoutLoadError(
                "An active Treasury account for Shasta USDT is not configured"
            )
        financial_account = await self.session.scalar(
            select(FinancialAccount)
            .where(FinancialAccount.id == treasury.financial_account_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            financial_account is None
            or financial_account.account_type != "treasury"
            or financial_account.is_active is not True
            or financial_account.network_id != network.id
            or financial_account.asset_token_id != token.id
        ):
            raise TrustedPayoutLoadError(
                "Treasury financial account is inactive or mismatched"
            )
        custody = await self.session.scalar(
            select(TreasuryCustodyRecord)
            .where(
                TreasuryCustodyRecord.treasury_account_id == treasury.id,
                TreasuryCustodyRecord.status == "active",
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if custody is None:
            raise TrustedPayoutLoadError("Active Treasury custody record is missing")
        if custody.next_rotation_at is not None and custody.next_rotation_at <= load_time:
            raise TrustedPayoutLoadError(
                "Treasury custody key rotation is due or overdue"
            )
        signer = await self.session.scalar(
            select(TreasurySignerIdentity)
            .where(
                TreasurySignerIdentity.custody_record_id == custody.id,
                TreasurySignerIdentity.treasury_account_id == treasury.id,
                TreasurySignerIdentity.status == "active",
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if signer is None or not signer.public_key_fingerprint.strip():
            raise TrustedPayoutLoadError("Active Treasury signer identity is missing")
        try:
            sender_address = validate_tron_address(treasury.address)
        except ValueError as exc:
            raise TrustedPayoutLoadError(
                "Treasury sender address is not canonical TRON format"
            ) from exc
        address_verification = await self.session.scalar(
            select(TreasuryAddressVerification)
            .where(
                TreasuryAddressVerification.treasury_account_id == treasury.id,
                TreasuryAddressVerification.network_id == network.id,
                TreasuryAddressVerification.asset_token_id == token.id,
                TreasuryAddressVerification.address == sender_address,
                TreasuryAddressVerification.public_key_fingerprint
                == signer.public_key_fingerprint,
                TreasuryAddressVerification.status == "verified",
                TreasuryAddressVerification.verified_at.is_not(None),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if address_verification is None:
            raise TrustedPayoutLoadError(
                "Treasury sender lacks a matching verified address record"
            )
        if (
            address_verification.verified_at is None
            or address_verification.verified_at > load_time
        ):
            raise TrustedPayoutLoadError(
                "Treasury address verification is not effective at load time"
            )

        allowlist = await self.session.scalar(
            select(TreasuryDestinationAllowlist)
            .where(
                TreasuryDestinationAllowlist.treasury_account_id == treasury.id,
                TreasuryDestinationAllowlist.network_id == network.id,
                TreasuryDestinationAllowlist.asset_token_id == token.id,
                TreasuryDestinationAllowlist.destination_address
                == destination.destination_address,
                TreasuryDestinationAllowlist.status == "active",
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if allowlist is None:
            raise TrustedPayoutLoadError(
                "BingX destination is not in the active Treasury destination allowlist"
            )
        policy = await self.session.scalar(
            select(TreasuryApprovalPolicy)
            .where(
                TreasuryApprovalPolicy.treasury_account_id == treasury.id,
                TreasuryApprovalPolicy.network_id == network.id,
                TreasuryApprovalPolicy.asset_token_id == token.id,
                TreasuryApprovalPolicy.status == "active",
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        policy = self._verify_treasury_policy(policy)

        now = load_time
        valid_until = min(approval.expires_at for approval in approvals)
        approval_evidence = tuple(
            DestinationApprovalEvidence(
                approval_id=approval.id,
                role=approval.approval_role,
                approver_telegram_id=approval.approver_telegram_id,
                approved_at=approval.approved_at,
                expires_at=approval.expires_at,
                evidence_reference=approval.evidence_reference,
                evidence_hash=approval.evidence_hash,
            )
            for approval in approvals
        )
        payout_snapshot = FeePayoutIntentSnapshot(
            payout_id=payout.id,
            fee_assessment_id=assessment.id,
            operation_id=operation.id,
            destination_version_id=destination.id,
            fee_assessment_status=assessment.status,
            operation_status=operation.status,
            quote_status=quote.status,
            payout_status=payout.status,
            outbox_status=outbox.status,
            principal_usd_amount=self._database_decimal(quote.amount_usd),
            fee_amount_base_units=_USDT_BASE_UNITS,
            payout_amount_base_units=int(self._database_decimal(payout.amount_base_units)),
            fee_policy_version=payout.fee_policy_version,
            destination_exchange=destination.exchange,
            destination_status=destination.status,
            destination_network_key=network.key,
            destination_is_testnet=network.is_testnet,
            destination_symbol=token.symbol,
            destination_kind=token.kind.value,
            destination_decimals=token.decimals,
            destination_address=destination.destination_address,
            destination_token_contract_address=token.contract_address or "",
        )
        sender_snapshot = TreasurySenderSnapshot(
            treasury_account_id=treasury.id,
            address=sender_address,
        )
        fingerprint = self._fingerprint(
            payout_snapshot,
            sender_snapshot,
            destination,
            network,
            token,
            signer,
            approval_evidence,
            treasury.id,
            financial_account,
            custody,
            address_verification,
            allowlist,
            policy,
            payout.intent_fingerprint,
        )
        blockers = (
            "Shasta network identity has no independently anchored chain identifier",
            "The configured Shasta USDT contract has no independent authoritative verification",
            (
                "No server-owned fresh TRON resource estimate or reference-block "
                "evidence provider is configured"
            ),
            (
                "Treasury signer public-key fingerprint is a database assertion, "
                "not a cryptographic signature check"
            ),
            (
                "BingX destination evidence is two-person human attestation, "
                "not an independently verified BingX-issued address"
            ),
            (
                "No payout-specific Treasury signing authorization or approvals "
                "are bound to this FeePayout"
            ),
        )
        if valid_until <= now:
            raise TrustedPayoutLoadError("Destination approvals expired during loading")
        return TrustedPayoutEvidenceBundle(
            payout_snapshot=payout_snapshot,
            treasury_sender_snapshot=sender_snapshot,
            payout_fingerprint=fingerprint,
            intent_fingerprint=payout.intent_fingerprint,
            quote_id=quote.id,
            fee_token_id=fee_token.id,
            destination_approvals=approval_evidence,
            destination_provenance="two_person_human_attested",
            network_key=network.key,
            network_family=network.network_family,
            network_chain_id=network.chain_id,
            network_is_testnet=network.is_testnet,
            network_identity_verified=False,
            token_contract_address=token.contract_address or "",
            token_contract_identity_verified=False,
            treasury_signer_id=signer.external_signer_id,
            treasury_public_key_fingerprint=signer.public_key_fingerprint,
            treasury_address_record_status_verified=True,
            treasury_policy_requires_two_approvers=policy.requires_two_approvers,
            treasury_payout_authorization_verified=False,
            evidence_valid_until=valid_until,
            offline_validator_ready=False,
            execution_eligible=False,
            blockers=blockers,
        )

    async def load_for_offline_validation(
        self,
        payout_id: UUID,
    ) -> OfflinePayoutValidationGate:
        evidence = await self.load(payout_id)
        return OfflinePayoutValidationGate(
            payout_id=payout_id,
            evidence=evidence,
            validation=None,
            ready=evidence.offline_validator_ready,
            blockers=evidence.blockers,
        )

    async def _verify_accrual_journal(self, operation_id: UUID) -> None:
        journals = list(
            (
                await self.session.scalars(
                    select(FinancialJournal)
                    .where(
                        FinancialJournal.operation_id == operation_id,
                        FinancialJournal.journal_type == "accrual",
                        FinancialJournal.status == "posted",
                    )
                    .with_for_update()
                )
            ).all()
        )
        if len(journals) != 1:
            raise TrustedPayoutLoadError(
                "Originating operation does not have exactly one posted accrual journal"
            )
        reversal_count = await self.session.scalar(
            select(func.count())
            .select_from(FinancialJournal)
            .where(FinancialJournal.reversal_of_id == journals[0].id)
        )
        if reversal_count:
            raise TrustedPayoutLoadError(
                "Originating fee accrual has been reversed"
            )

    @staticmethod
    def _verify_accounting(
        operation: FinancialOperation,
        quote: TransferQuote,
        assessment: FeeAssessment,
        payout: FeePayout,
        outbox: FeePayoutOutbox,
        fee_token: SupportedToken,
    ) -> None:
        fee_base_units = (
            TrustedFeePayoutLoader._database_decimal(assessment.fee_amount)
            * Decimal(10**_USDT_DECIMALS)
        )
        if (
            operation.status != "succeeded"
            or assessment.status != "accrued"
            or quote.status != "confirmed"
            or TrustedFeePayoutLoader._database_decimal(quote.amount_usd)
            < MINIMUM_TRANSFER_USD
            or TrustedFeePayoutLoader._database_decimal(quote.platform_fee_amount)
            != PLATFORM_FEE_USDT
            or TrustedFeePayoutLoader._database_decimal(quote.platform_fee_usd) <= 0
            or TrustedFeePayoutLoader._database_decimal(assessment.fee_amount)
            != PLATFORM_FEE_USDT
            or TrustedFeePayoutLoader._database_decimal(assessment.fee_usd_amount)
            != TrustedFeePayoutLoader._database_decimal(quote.platform_fee_usd)
            or assessment.network_id != quote.network_id
            or assessment.fee_token_id != quote.fee_token_id
            or fee_base_units != fee_base_units.to_integral_value()
            or int(fee_base_units) != _USDT_BASE_UNITS
            or fee_token.network_id != assessment.network_id
            or fee_token.id != quote.fee_token_id
            or fee_token.symbol.upper() != "USDT"
            or fee_token.decimals != _USDT_DECIMALS
            or fee_token.kind not in {AssetKind.ERC20, AssetKind.TRC20}
            or quote.policy_version != POLICY_VERSION
            or payout.fee_policy_version != POLICY_VERSION
            or TrustedFeePayoutLoader._database_decimal(payout.amount_base_units)
            != Decimal(_USDT_BASE_UNITS)
            or payout.status != "queued"
            or payout.idempotency_key != f"fee-payout:{assessment.id}"
            or outbox.status != "blocked"
            or outbox.block_reason is None
            or outbox.release_evidence_hash is not None
            or outbox.attempt_count != 0
            or outbox.event_type != "fee_payout_queued"
            or outbox.idempotency_key != f"{payout.idempotency_key}:outbox"
        ):
            raise TrustedPayoutLoadError(
                "Payout does not match current final fee eligibility and blocked-outbox invariants"
            )

    @staticmethod
    def _verify_destination(
        network: SupportedNetwork,
        token: SupportedToken,
        destination: BingxPayoutDestinationVersion,
    ) -> None:
        try:
            canonical_address = validate_tron_address(destination.destination_address)
        except ValueError as exc:
            raise TrustedPayoutLoadError(
                "BingX destination is not a canonical TRON address"
            ) from exc
        address_fingerprint = hashlib.sha256(
            canonical_address.encode("ascii")
        ).hexdigest()
        if (
            destination.exchange != "bingx"
            or destination.status != "active"
            or destination.network_id != network.id
            or destination.asset_token_id != token.id
            or destination.address_fingerprint != address_fingerprint
            or network.key != "tron_shasta"
            or network.network_family != "tron"
            or network.chain_id is not None
            or network.is_testnet is not True
            or network.is_active is not True
            or token.network_id != network.id
            or token.symbol.upper() != "USDT"
            or token.kind != AssetKind.TRC20
            or token.decimals != _USDT_DECIMALS
            or token.is_active is not True
            or not token.contract_address
        ):
            raise TrustedPayoutLoadError(
                "Destination, TRON Shasta, or USDT TRC-20 database identities do not match"
            )

    @staticmethod
    def _verify_treasury_policy(
        policy: TreasuryApprovalPolicy | None,
    ) -> TreasuryApprovalPolicy:
        minimum = Decimal(_USDT_BASE_UNITS) / Decimal(10**_USDT_DECIMALS)
        if (
            policy is None
            or policy.requires_two_approvers is not True
            or TrustedFeePayoutLoader._database_decimal(policy.per_transaction_limit)
            < minimum
            or TrustedFeePayoutLoader._database_decimal(policy.daily_limit) < minimum
            or TrustedFeePayoutLoader._database_decimal(policy.network_limit) < minimum
            or TrustedFeePayoutLoader._database_decimal(policy.asset_limit) < minimum
        ):
            raise TrustedPayoutLoadError(
                "Active Treasury policy must require two approvers and permit "
                "the exact 20 USDT amount"
            )
        return policy

    @staticmethod
    def _fingerprint(
        payout: FeePayoutIntentSnapshot,
        sender: TreasurySenderSnapshot,
        destination: BingxPayoutDestinationVersion,
        network: SupportedNetwork,
        token: SupportedToken,
        signer: TreasurySignerIdentity,
        approvals: tuple[DestinationApprovalEvidence, ...],
        treasury_id: UUID,
        financial_account: FinancialAccount,
        custody: TreasuryCustodyRecord,
        address_verification: TreasuryAddressVerification,
        allowlist: TreasuryDestinationAllowlist,
        policy: TreasuryApprovalPolicy,
        intent_fingerprint: str,
    ) -> str:
        payload = {
            "payout": {
                "id": str(payout.payout_id),
                "intent_fingerprint": intent_fingerprint,
                "assessment_id": str(payout.fee_assessment_id),
                "operation_id": str(payout.operation_id),
                "destination_version_id": str(payout.destination_version_id),
                "fee_assessment_status": payout.fee_assessment_status,
                "operation_status": payout.operation_status,
                "quote_status": payout.quote_status,
                "payout_status": payout.payout_status,
                "outbox_status": payout.outbox_status,
                "principal_usd": str(payout.principal_usd_amount),
                "fee_base_units": payout.fee_amount_base_units,
                "payout_base_units": payout.payout_amount_base_units,
                "fee_policy_version": payout.fee_policy_version,
            },
            "destination": {
                "version_id": str(destination.id),
                "address": destination.destination_address,
                "fingerprint": destination.address_fingerprint,
                "network_id": destination.network_id,
                "token_id": destination.asset_token_id,
                "exchange": destination.exchange,
            },
            "network": {
                "key": network.key,
                "family": network.network_family,
                "chain_id": network.chain_id,
                "is_testnet": network.is_testnet,
            },
            "token": {
                "id": token.id,
                "symbol": token.symbol,
                "kind": token.kind.value,
                "decimals": token.decimals,
                "contract_address": token.contract_address,
            },
            "treasury": {
                "account_id": str(treasury_id),
                "financial_account_id": str(financial_account.id),
                "sender_address": sender.address,
                "custody_id": str(custody.id),
                "custody_mode": custody.custody_mode,
                "custody_provider": custody.custody_provider,
                "signer_id": signer.external_signer_id,
                "public_key_fingerprint": signer.public_key_fingerprint,
                "address_verification_id": str(address_verification.id),
                "address_verification_method": address_verification.verification_method,
                "destination_allowlist_id": str(allowlist.id),
                "approval_policy_id": str(policy.id),
                "approval_policy_two_approvers": policy.requires_two_approvers,
                "approval_per_transaction_limit": str(
                    str(TrustedFeePayoutLoader._database_decimal(policy.per_transaction_limit))
                ),
                "approval_daily_limit": str(
                    TrustedFeePayoutLoader._database_decimal(policy.daily_limit)
                ),
                "approval_network_limit": str(
                    TrustedFeePayoutLoader._database_decimal(policy.network_limit)
                ),
                "approval_asset_limit": str(
                    TrustedFeePayoutLoader._database_decimal(policy.asset_limit)
                ),
            },
            "approvals": [
                {
                    "id": str(item.approval_id),
                    "role": item.role,
                    "actor": item.approver_telegram_id,
                    "approved_at": item.approved_at.isoformat(),
                    "expires_at": item.expires_at.isoformat(),
                    "evidence_reference": item.evidence_reference,
                    "evidence_hash": item.evidence_hash,
                }
                for item in approvals
            ],
        }
        canonical = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("ascii")
        return hashlib.sha256(b"nori:trusted-fee-payout:v1\x00" + canonical).hexdigest()

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise TrustedPayoutLoadError("Loader clock must return timezone-aware time")
        return now.astimezone(UTC)

    @staticmethod
    def _database_decimal(value: object) -> Decimal:
        if not isinstance(value, Decimal) or not value.is_finite():
            raise TrustedPayoutLoadError(
                "PostgreSQL numeric value is not a finite Decimal"
            )
        return value
