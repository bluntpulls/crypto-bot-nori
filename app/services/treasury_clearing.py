from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tron_mainnet import (
    TRON_MAINNET_USDT_DECIMALS,
    validate_mainnet_usdt_identity,
)
from app.database.models import (
    FeeAssessment,
    FeePayout,
    FinancialAccount,
    FinancialJournal,
    FinancialPosting,
    SupportedNetwork,
    SupportedToken,
    TreasuryAccount,
    TreasuryCrossNetworkClearing,
    TreasuryCrossNetworkClearingEvent,
    TreasuryLiquidityPosition,
    TreasuryLiquidityReservation,
    TreasurySettlementIntent,
    TreasuryTronPayoutExecution,
    TreasuryTrxFeeReservation,
)
from app.services.financial_ledger_service import FinancialLedgerService
from app.services.treasury_liquidity import (
    TreasuryLiquidityError,
    TreasuryLiquidityService,
)

_BALANCE_MAX_AGE = timedelta(minutes=5)
_ACTIVE_STATUSES = ("PENDING", "BACKED", "PAYOUT_PENDING", "DISPUTED")
_TERMINAL_EXECUTION_STATUSES = {
    "cancelled",
    "expired",
    "rejected",
    "failed",
    "manual_review",
}


class TreasuryClearingError(RuntimeError):
    pass


class TreasuryClearingService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def register_payout(
        self,
        *,
        payout: FeePayout,
        intent: TreasurySettlementIntent,
        execution: TreasuryTronPayoutExecution,
        actor_identity: str,
        idempotency_key: str,
    ) -> TreasuryCrossNetworkClearing:
        existing = await self.session.scalar(
            select(TreasuryCrossNetworkClearing)
            .where(
                TreasuryCrossNetworkClearing.source_fee_assessment_id
                == payout.fee_assessment_id
            )
            .with_for_update()
        )
        if existing is not None:
            if (
                existing.destination_payout_id != payout.id
                or existing.destination_intent_id != intent.id
                or existing.destination_execution_id != execution.id
            ):
                raise TreasuryClearingError(
                    "Fee assessment already has a different clearing identity"
                )
            return existing

        assessment = await self.session.scalar(
            select(FeeAssessment)
            .where(FeeAssessment.id == payout.fee_assessment_id)
            .with_for_update()
        )
        source_token = (
            await self.session.get(SupportedToken, assessment.fee_token_id)
            if assessment is not None
            else None
        )
        source_network = (
            await self.session.get(SupportedNetwork, assessment.network_id)
            if assessment is not None
            else None
        )
        destination_token = await self.session.get(
            SupportedToken, intent.asset_token_id
        )
        destination_network = await self.session.get(
            SupportedNetwork, intent.network_id
        )
        if (
            assessment is None
            or assessment.status != "accrued"
            or source_token is None
            or source_network is None
            or destination_token is None
            or destination_network is None
            or payout.status != "queued"
            or execution.fee_payout_id != payout.id
            or execution.treasury_intent_id != intent.id
        ):
            raise TreasuryClearingError(
                "Payout source, fee assessment, or Treasury intent is not eligible"
            )
        try:
            validate_mainnet_usdt_identity(
                network_key=destination_network.key,
                network_family=destination_network.network_family,
                chain_id=destination_network.chain_id,
                is_testnet=destination_network.is_testnet,
                network_active=destination_network.is_active,
                token_symbol=destination_token.symbol,
                token_kind=destination_token.kind.value,
                token_contract_address=destination_token.contract_address or "",
                token_decimals=destination_token.decimals,
                token_active=destination_token.is_active,
            )
        except ValueError as exc:
            raise TreasuryClearingError(
                "Destination clearing asset is not official TRON Mainnet USDT"
            ) from exc

        source_amount = self._to_base_units(
            assessment.fee_amount,
            source_token.decimals,
        )
        destination_amount = self._to_base_units(
            payout.amount_base_units,
            0,
        )
        if (
            source_token.symbol.upper() != "USDT"
            or source_token.decimals != TRON_MAINNET_USDT_DECIMALS
            or source_amount != 20_000_000
            or destination_amount != 20_000_000
            or source_network.id != assessment.network_id
            or source_token.network_id != assessment.network_id
            or destination_token.network_id != destination_network.id
        ):
            raise TreasuryClearingError(
                "Source fee and destination payout do not satisfy the exact 1:1 USDT policy"
            )

        accrual = await self.session.scalar(
            select(FinancialJournal).where(
                FinancialJournal.operation_id == assessment.operation_id,
                FinancialJournal.journal_type == "accrual",
            )
        )
        if accrual is None or accrual.status != "posted":
            raise TreasuryClearingError(
                "Posted source-network fee accrual evidence is missing"
            )
        ledger = FinancialLedgerService(self.session)
        source_receivable = await ledger._get_or_create_account(
            account_type="treasury_bridge_clearing",
            wallet_id=None,
            network_id=source_network.id,
            asset_token_id=source_token.id,
        )
        source_fee_payable = await ledger._get_or_create_account(
            account_type="platform_fee_payable",
            wallet_id=None,
            network_id=source_network.id,
            asset_token_id=source_token.id,
        )
        destination_account = await ledger._get_or_create_account(
            account_type="treasury_bridge_clearing",
            wallet_id=None,
            network_id=destination_network.id,
            asset_token_id=destination_token.id,
        )
        destination_payable = await ledger._get_or_create_account(
            account_type="treasury_payout_clearing",
            wallet_id=None,
            network_id=destination_network.id,
            asset_token_id=destination_token.id,
        )
        identity = {
            "source_fee_assessment_id": str(assessment.id),
            "source_network_id": source_network.id,
            "source_asset_token_id": source_token.id,
            "source_amount_base_units": source_amount,
            "source_accrual_journal_id": str(accrual.id),
            "destination_payout_id": str(payout.id),
            "destination_intent_id": str(intent.id),
            "destination_execution_id": str(execution.id),
            "destination_network_id": destination_network.id,
            "destination_asset_token_id": destination_token.id,
            "destination_amount_base_units": destination_amount,
        }
        fingerprint = self._hash(identity)
        clearing = TreasuryCrossNetworkClearing(
            id=uuid4(),
            source_fee_assessment_id=assessment.id,
            source_network_id=source_network.id,
            source_asset_token_id=source_token.id,
            source_amount_base_units=Decimal(source_amount),
            source_accrual_journal_id=accrual.id,
            source_receivable_account_id=source_receivable.id,
            source_fee_payable_account_id=source_fee_payable.id,
            destination_payout_id=payout.id,
            destination_intent_id=intent.id,
            destination_execution_id=execution.id,
            destination_network_id=destination_network.id,
            destination_asset_token_id=destination_token.id,
            destination_amount_base_units=Decimal(destination_amount),
            destination_clearing_account_id=destination_account.id,
            destination_payable_account_id=destination_payable.id,
            reconciliation_status="PENDING",
            evidence_fingerprint=fingerprint,
            last_evidence_hash=fingerprint,
        )
        self.session.add(clearing)
        await self.session.flush()
        await self._append_event(
            clearing=clearing,
            from_status=None,
            to_status="PENDING",
            event_type="created",
            actor_identity=actor_identity,
            idempotency_key=idempotency_key,
            details=identity,
        )
        return clearing

    async def bind_verified_liquidity(
        self,
        *,
        execution_id: UUID,
        actor_identity: str,
        idempotency_key: str,
    ) -> TreasuryCrossNetworkClearing:
        clearing = await self._load_by_execution(execution_id)
        if clearing.reconciliation_status == "BACKED":
            return clearing
        if clearing.reconciliation_status != "PENDING":
            raise TreasuryClearingError(
                "Clearing record is not eligible for liquidity backing"
            )
        reservation = await self.session.scalar(
            select(TreasuryLiquidityReservation)
            .where(TreasuryLiquidityReservation.execution_id == execution_id)
            .with_for_update()
        )
        if reservation is None or reservation.status != "reserved":
            raise TreasuryClearingError(
                "Verified TRON USDT liquidity reservation is missing"
            )
        position = await self.session.scalar(
            select(TreasuryLiquidityPosition)
            .where(
                TreasuryLiquidityPosition.treasury_account_id
                == reservation.treasury_account_id
            )
            .with_for_update()
        )
        treasury = await self.session.scalar(
            select(TreasuryAccount)
            .where(TreasuryAccount.id == reservation.treasury_account_id)
            .with_for_update()
        )
        if position is None or treasury is None:
            raise TreasuryClearingError(
                "Verified TRON liquidity position or Treasury identity is missing"
            )
        now = datetime.now(UTC)
        if (
            position.requires_refresh
            or position.verified_at.tzinfo is None
            or now - position.verified_at.astimezone(UTC) > _BALANCE_MAX_AGE
            or position.verified_at.astimezone(UTC) > now + timedelta(seconds=30)
            or position.network_id != clearing.destination_network_id
            or position.asset_token_id != clearing.destination_asset_token_id
            or reservation.network_id != clearing.destination_network_id
            or reservation.asset_token_id != clearing.destination_asset_token_id
            or reservation.amount_base_units != clearing.destination_amount_base_units
            or treasury.status != "active"
            or treasury.network_id != clearing.destination_network_id
            or treasury.asset_token_id != clearing.destination_asset_token_id
        ):
            raise TreasuryClearingError(
                "TRON liquidity evidence is stale, contradictory, or mismatched"
            )
        reserved_total = await self.session.scalar(
            select(func.coalesce(func.sum(TreasuryLiquidityReservation.amount_base_units), 0))
            .where(
                TreasuryLiquidityReservation.treasury_account_id
                == reservation.treasury_account_id,
                TreasuryLiquidityReservation.status == "reserved",
            )
        )
        reserved_total_decimal = Decimal(str(reserved_total))
        verified_balance_decimal = Decimal(str(position.verified_balance_base_units))
        if reserved_total_decimal > verified_balance_decimal:
            raise TreasuryClearingError(
                "Verified TRON USDT balance is below existing payout reservations"
            )
        try:
            network_fee_reservation = (
                await TreasuryLiquidityService(self.session).reserve_trx_network_fee(
                    execution_id=execution_id,
                    usdt_treasury_account_id=reservation.treasury_account_id,
                )
            )
        except TreasuryLiquidityError as exc:
            raise TreasuryClearingError(str(exc)) from exc
        evidence = self._hash(
            {
                "position_id": str(position.id),
                "reservation_id": str(reservation.id),
                "balance_evidence_hash": position.evidence_hash,
                "observed_block_id": position.observed_block_id,
                "verified_at": position.verified_at.astimezone(UTC).isoformat(),
                "amount_base_units": int(verified_balance_decimal),
                "reserved_total_base_units": int(reserved_total_decimal),
                "trx_fee_reservation_id": str(network_fee_reservation.id),
                "trx_fee_evidence_hash": network_fee_reservation.evidence_hash,
            }
        )
        clearing.backing_position_id = position.id
        clearing.backing_reservation_id = reservation.id
        clearing.backing_evidence_hash = evidence
        clearing.network_fee_reservation_id = network_fee_reservation.id
        clearing.network_fee_evidence_hash = network_fee_reservation.evidence_hash
        await self._transition(
            clearing=clearing,
            status="BACKED",
            event_type="backing_verified",
            actor_identity=actor_identity,
            idempotency_key=idempotency_key,
            details={
                "position_id": str(position.id),
                "reservation_id": str(reservation.id),
                "network_fee_reservation_id": str(network_fee_reservation.id),
                "network_fee_evidence_hash": network_fee_reservation.evidence_hash,
                "liquidity_evidence_hash": position.evidence_hash,
                "observed_block_number": position.observed_block_number,
                "reserved_total_base_units": int(reserved_total_decimal),
                "verified_balance_base_units": int(verified_balance_decimal),
            },
            evidence_hash=evidence,
        )
        return clearing

    async def reconcile_one(
        self,
        clearing_id: UUID,
        *,
        actor_identity: str = "treasury-clearing-worker",
    ) -> TreasuryCrossNetworkClearing:
        clearing = await self.session.scalar(
            select(TreasuryCrossNetworkClearing)
            .where(TreasuryCrossNetworkClearing.id == clearing_id)
            .with_for_update()
        )
        if clearing is None:
            raise LookupError("Treasury clearing record was not found")
        if clearing.reconciliation_status in {"REVERSED", "MANUAL_REVIEW"}:
            return clearing

        assessment = await self.session.scalar(
            select(FeeAssessment)
            .where(FeeAssessment.id == clearing.source_fee_assessment_id)
            .with_for_update()
        )
        payout = await self.session.scalar(
            select(FeePayout)
            .where(FeePayout.id == clearing.destination_payout_id)
            .with_for_update()
        )
        execution = await self.session.scalar(
            select(TreasuryTronPayoutExecution)
            .where(TreasuryTronPayoutExecution.id == clearing.destination_execution_id)
            .with_for_update()
        )
        intent = await self.session.scalar(
            select(TreasurySettlementIntent)
            .where(TreasurySettlementIntent.id == clearing.destination_intent_id)
            .with_for_update()
        )
        if assessment is None or payout is None or execution is None or intent is None:
            return await self._mark_manual(
                clearing,
                "linked_financial_record_missing",
                actor_identity=actor_identity,
            )
        if not await self._identity_is_intact(clearing, assessment, payout, execution, intent):
            return await self._mark_manual(
                clearing,
                "clearing_identity_mismatch",
                actor_identity=actor_identity,
            )

        if assessment.status == "reversed":
            if execution.broadcast_attempt_count > 0 or execution.status in {
                "submitted",
                "uncertain",
                "chain_confirmed",
                "exchange_pending",
                "exchange_chain_confirmed",
            }:
                return await self._mark_manual(
                    clearing,
                    "source_fee_reversed_after_broadcast",
                    actor_identity=actor_identity,
                )
            return await self._transition(
                clearing=clearing,
                status="REVERSED",
                event_type="reversed",
                actor_identity=actor_identity,
                idempotency_key=f"reconcile-reversed:{clearing.id}",
                details={"assessment_status": assessment.status},
            )

        if payout.status == "cancelled" or execution.status == "cancelled":
            if execution.broadcast_attempt_count:
                return await self._mark_manual(
                    clearing,
                    "cancelled_after_broadcast",
                    actor_identity=actor_identity,
                )
            return await self._transition(
                clearing=clearing,
                status="DISPUTED",
                event_type="disputed",
                actor_identity=actor_identity,
                idempotency_key=f"reconcile-cancelled:{clearing.id}",
                details={
                    "reason": "destination_cancelled_while_source_fee_remains_accrued",
                    "payout_status": payout.status,
                    "execution_status": execution.status,
                },
            )

        if execution.status == "failed":
            return await self._transition(
                clearing=clearing,
                status="DISPUTED",
                event_type="disputed",
                actor_identity=actor_identity,
                idempotency_key=f"reconcile-failed:{clearing.id}",
                details={
                    "reason": "destination_payout_failed",
                    "transaction_id": execution.transaction_id,
                },
            )
        if assessment.status not in {"accrued", "reconciled"}:
            return await self._mark_manual(
                clearing,
                "source_fee_not_accrued",
                actor_identity=actor_identity,
            )

        reservation = await self.session.scalar(
            select(TreasuryLiquidityReservation)
            .where(TreasuryLiquidityReservation.execution_id == execution.id)
            .with_for_update()
        )
        if (
            clearing.backing_reservation_id is None
            or clearing.backing_position_id is None
            or clearing.backing_evidence_hash is None
            or reservation is None
            or reservation.id != clearing.backing_reservation_id
            or reservation.amount_base_units != clearing.destination_amount_base_units
        ):
            if execution.status in {
                "awaiting_approval",
                "approved",
                "blocked",
            }:
                return clearing
            return await self._mark_manual(
                clearing,
                "required_liquidity_backing_missing",
                actor_identity=actor_identity,
            )
        if reservation.status not in {"reserved", "settled"}:
            return await self._mark_manual(
                clearing,
                "liquidity_reservation_not_active",
                actor_identity=actor_identity,
            )
        network_fee_reservation = await self.session.scalar(
            select(TreasuryTrxFeeReservation)
            .where(TreasuryTrxFeeReservation.execution_id == execution.id)
            .with_for_update()
        )
        if (
            network_fee_reservation is None
            or clearing.network_fee_reservation_id != network_fee_reservation.id
            or clearing.network_fee_evidence_hash != network_fee_reservation.evidence_hash
        ):
            return await self._mark_manual(
                clearing,
                "verified_trx_fee_reservation_missing_or_mismatched",
                actor_identity=actor_identity,
            )
        if execution.status in {"chain_confirmed", "exchange_pending", "exchange_chain_confirmed"}:
            has_journals = await self._has_settlement_journals(execution.id)
            if (
                reservation.status != "settled"
                or network_fee_reservation.status != "settled"
                or not has_journals
            ):
                return await self._mark_manual(
                    clearing,
                    "chain_confirmation_missing_settlement_journals",
                    actor_identity=actor_identity,
                )
            return await self._transition(
                clearing=clearing,
                status="SETTLED",
                event_type="settled",
                actor_identity=actor_identity,
                idempotency_key=f"reconcile-settled:{clearing.id}",
                details={
                    "transaction_id": execution.transaction_id,
                    "chain_confirmed_at": (
                        execution.chain_confirmed_at.isoformat()
                        if execution.chain_confirmed_at
                        else None
                    ),
                    "reservation_id": str(reservation.id),
                },
            )
        if execution.status == "manual_review":
            return await self._mark_manual(
                clearing,
                "treasury_execution_requires_manual_review",
                actor_identity=actor_identity,
            )
        if execution.status in {
            "destination_validating",
            "signing",
            "signed",
            "submitted",
            "uncertain",
        }:
            if network_fee_reservation.status != "reserved":
                return await self._mark_manual(
                    clearing,
                    "trx_fee_reservation_not_active",
                    actor_identity=actor_identity,
                )
            return await self._transition(
                clearing=clearing,
                status="PAYOUT_PENDING",
                event_type="payout_pending",
                actor_identity=actor_identity,
                idempotency_key=f"reconcile-pending:{clearing.id}",
                details={
                    "execution_status": execution.status,
                    "transaction_id": execution.transaction_id,
                    "broadcast_attempt_count": execution.broadcast_attempt_count,
                },
            )
        if clearing.reconciliation_status == "PENDING":
            return await self._transition(
                clearing=clearing,
                status="BACKED",
                event_type="backing_verified",
                actor_identity=actor_identity,
                idempotency_key=f"reconcile-backed:{clearing.id}",
                details={"reservation_id": str(reservation.id)},
            )
        return clearing

    async def reconcile_batch(self, *, limit: int = 100) -> int:
        ids = await self.session.scalars(
            select(TreasuryCrossNetworkClearing.id)
            .where(
                TreasuryCrossNetworkClearing.reconciliation_status.in_(_ACTIVE_STATUSES)
            )
            .order_by(TreasuryCrossNetworkClearing.created_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        clearing_ids = list(ids)
        for clearing_id in clearing_ids:
            await self.reconcile_one(clearing_id)
        return len(clearing_ids)

    async def _identity_is_intact(
        self,
        clearing: TreasuryCrossNetworkClearing,
        assessment: FeeAssessment,
        payout: FeePayout,
        execution: TreasuryTronPayoutExecution,
        intent: TreasurySettlementIntent,
    ) -> bool:
        source_token = await self.session.get(SupportedToken, assessment.fee_token_id)
        destination_token = await self.session.get(SupportedToken, intent.asset_token_id)
        if source_token is None or destination_token is None:
            return False
        if not await self._source_accrual_matches(
            clearing=clearing,
            assessment=assessment,
            source_token=source_token,
        ):
            return False
        identity = {
            "source_fee_assessment_id": str(assessment.id),
            "source_network_id": assessment.network_id,
            "source_asset_token_id": source_token.id,
            "source_amount_base_units": self._to_base_units(
                assessment.fee_amount, source_token.decimals
            ),
            "source_accrual_journal_id": str(clearing.source_accrual_journal_id),
            "destination_payout_id": str(payout.id),
            "destination_intent_id": str(intent.id),
            "destination_execution_id": str(execution.id),
            "destination_network_id": intent.network_id,
            "destination_asset_token_id": destination_token.id,
            "destination_amount_base_units": self._to_base_units(
                payout.amount_base_units, 0
            ),
        }
        return (
            clearing.source_network_id == assessment.network_id
            and clearing.source_asset_token_id == source_token.id
            and int(str(clearing.source_amount_base_units))
            == identity["source_amount_base_units"]
            and clearing.destination_payout_id == payout.id
            and clearing.destination_intent_id == intent.id
            and clearing.destination_execution_id == execution.id
            and clearing.destination_network_id == intent.network_id
            and clearing.destination_asset_token_id == destination_token.id
            and int(str(clearing.destination_amount_base_units))
            == identity["destination_amount_base_units"]
            and clearing.evidence_fingerprint == self._hash(identity)
        )

    async def _source_accrual_matches(
        self,
        *,
        clearing: TreasuryCrossNetworkClearing,
        assessment: FeeAssessment,
        source_token: SupportedToken,
    ) -> bool:
        rows = await self.session.execute(
            select(FinancialPosting.side, FinancialPosting.amount, FinancialAccount)
            .join(
                FinancialAccount,
                FinancialAccount.id == FinancialPosting.account_id,
            )
            .where(FinancialPosting.journal_id == clearing.source_accrual_journal_id)
        )
        debit = Decimal(0)
        credit = Decimal(0)
        row_count = 0
        for side, amount, account in rows:
            row_count += 1
            if (
                account.network_id != assessment.network_id
                or account.asset_token_id != source_token.id
            ):
                return False
            if side == "debit":
                debit += Decimal(str(amount))
            elif side == "credit":
                credit += Decimal(str(amount))
            else:
                return False
        expected = Decimal(str(assessment.fee_amount))
        return row_count >= 2 and debit == expected and credit == expected

    async def _has_settlement_journals(self, execution_id: UUID) -> bool:
        journal_types = await self.session.scalars(
            select(FinancialJournal.journal_type).where(
                FinancialJournal.treasury_payout_execution_id == execution_id,
                FinancialJournal.status == "posted",
            )
        )
        return {
            "treasury_payout_source",
            "treasury_payout_dest",
            "treasury_payout_asset",
        }.issubset(set(journal_types))

    async def _load_by_execution(
        self,
        execution_id: UUID,
    ) -> TreasuryCrossNetworkClearing:
        clearing = await self.session.scalar(
            select(TreasuryCrossNetworkClearing)
            .where(
                TreasuryCrossNetworkClearing.destination_execution_id == execution_id
            )
            .with_for_update()
        )
        if clearing is None:
            raise LookupError("Treasury cross-network clearing record is missing")
        return clearing

    async def _mark_manual(
        self,
        clearing: TreasuryCrossNetworkClearing,
        reason: str,
        *,
        actor_identity: str,
    ) -> TreasuryCrossNetworkClearing:
        if clearing.reconciliation_status == "MANUAL_REVIEW":
            return clearing
        return await self._transition(
            clearing=clearing,
            status="MANUAL_REVIEW",
            event_type="manual_review",
            actor_identity=actor_identity,
            idempotency_key=f"manual-review:{clearing.id}:{reason}",
            details={"reason": reason},
        )

    async def _transition(
        self,
        *,
        clearing: TreasuryCrossNetworkClearing,
        status: str,
        event_type: str,
        actor_identity: str,
        idempotency_key: str,
        details: dict[str, Any],
        evidence_hash: str | None = None,
    ) -> TreasuryCrossNetworkClearing:
        previous = clearing.reconciliation_status
        if previous == status:
            return clearing
        evidence = evidence_hash or self._hash(
            {
                "clearing_fingerprint": clearing.evidence_fingerprint,
                "from_status": previous,
                "to_status": status,
                "details": details,
            }
        )
        clearing.reconciliation_status = status
        clearing.last_evidence_hash = evidence
        clearing.reconciled_at = datetime.now(UTC)
        clearing.last_error_code = None
        await self.session.flush()
        await self._append_event(
            clearing=clearing,
            from_status=previous,
            to_status=status,
            event_type=event_type,
            actor_identity=actor_identity,
            idempotency_key=idempotency_key,
            details=details,
            evidence_hash=evidence,
        )
        return clearing

    async def _append_event(
        self,
        *,
        clearing: TreasuryCrossNetworkClearing,
        from_status: str | None,
        to_status: str,
        event_type: str,
        actor_identity: str,
        idempotency_key: str,
        details: dict[str, Any],
        evidence_hash: str | None = None,
    ) -> None:
        event = TreasuryCrossNetworkClearingEvent(
            id=uuid4(),
            clearing_id=clearing.id,
            from_status=from_status,
            to_status=to_status,
            event_type=event_type,
            actor_identity=actor_identity,
            idempotency_key=idempotency_key,
            evidence_hash=evidence_hash or self._hash(details),
            details=details,
        )
        self.session.add(event)
        await self.session.flush()

    @staticmethod
    def _to_base_units(value: object, decimals: int) -> int:
        amount = Decimal(str(value))
        units = amount * (Decimal(10) ** decimals)
        if not units.is_finite() or units != units.to_integral_value():
            raise TreasuryClearingError("Financial amount is not an integer base-unit value")
        return int(units)

    @staticmethod
    def _hash(value: dict[str, Any]) -> str:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(encoded.encode()).hexdigest()
