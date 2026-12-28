from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import financial_execution
from app.blockchain.adapters.tron_mainnet_readonly import (
    TronBlock,
    TronMainnetProviderPair,
    TronProviderDisagreement,
    TronProviderError,
)
from app.core.config import Settings
from app.core.tron_mainnet import (
    TRON_MAINNET_NATIVE_CONTRACT_MARKER,
    TRON_MAINNET_NETWORK_KEY,
    TRON_MAINNET_USDT_CONTRACT,
)
from app.database.models import (
    SupportedNetwork,
    SupportedToken,
    TransferQuote,
    TronWithdrawalAuditEvent,
    TronWithdrawalIntent,
    TronWithdrawalSignedTransaction,
)
from app.services.financial_ledger_service import (
    FinancialLedgerConflict,
    FinancialLedgerService,
)
from app.services.operational_monitoring import record_treasury_worker_status
from app.services.tron_execution_core import (
    TronExecutionError,
    TronSolidifiedProvider,
    verify_solidified_native_transfer,
    verify_solidified_transfer,
)
from app.services.tron_withdrawal_signing import TronSignedTransactionStore


class TronWithdrawalReconciliationWorker:
    """Reconcile signed withdrawals using two providers and solidified TRON evidence."""

    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        providers: TronMainnetProviderPair | TronSolidifiedProvider,
        *,
        manual_review_after_seconds: int = 86_400,
    ) -> None:
        if manual_review_after_seconds < 1:
            raise ValueError("Manual-review delay must be positive")
        self.session = session
        self.settings = settings
        self.providers = providers
        self.manual_review_after_seconds = manual_review_after_seconds

    async def run_once(self, *, limit: int = 50) -> int:
        try:
            processed, failures = await self._run_once(limit=limit)
        except Exception as exc:
            await self.session.rollback()
            await record_treasury_worker_status(
                self.session,
                worker_name="tron_withdrawal_reconciliation",
                state="degraded",
                error_category=type(exc).__name__,
            )
            await self.session.commit()
            raise

        await record_treasury_worker_status(
            self.session,
            worker_name="tron_withdrawal_reconciliation",
            state="degraded" if failures else "healthy",
            successful_run=failures == 0,
            error_category="provider_reconciliation_failed" if failures else None,
            processed_count=processed,
        )
        await self.session.commit()
        return processed

    async def _run_once(self, *, limit: int) -> tuple[int, int]:
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("Reconciliation batch size must be from 1 to 500")
        from app.services.tron_withdrawal_broadcaster import (
            TronBroadcastError,
            TronBroadcastUncertain,
            TronWithdrawalBroadcaster,
        )

        eligible_statuses = (
            "SIGNING",
            "SUBMITTED",
            "CONFIRMING",
            "UNCERTAIN",
            "MANUAL_REVIEW",
        )
        if financial_execution.FINANCIAL_EXECUTION_ENABLED:
            eligible_statuses = ("SIGNED", *eligible_statuses)
        intent_ids = list(
            (
                await self.session.scalars(
                    select(TronWithdrawalIntent.id)
                    .where(
                        TronWithdrawalIntent.status.in_(eligible_statuses),
                    )
                    .order_by(TronWithdrawalIntent.updated_at, TronWithdrawalIntent.id)
                    .limit(limit)
                )
            ).all()
        )
        if not intent_ids:
            return 0, 0
        processed = 0
        failures = 0
        for intent_id in intent_ids:
            try:
                intent = await self.session.get(TronWithdrawalIntent, intent_id)
                if intent is not None and intent.status == "SIGNED":
                    try:
                        await TronWithdrawalBroadcaster(
                            self.session,
                            self.settings,
                        ).broadcast(intent_id=intent_id)
                    except TronBroadcastUncertain:
                        processed += 1
                        continue
                    processed += 1
                    continue
                await self.reconcile(intent_id=intent_id)
            except TronProviderDisagreement as exc:
                failures += 1
                await self._set_manual_review(
                    intent_id=intent_id,
                    actor="tron-withdrawal-reconciler",
                    evidence_hash=self._evidence_hash(
                        {"reason": "provider_disagreement", "detail": str(exc)}
                    ),
                )
            except (
                TronProviderError,
                TimeoutError,
                OSError,
                TronBroadcastError,
            ):
                # Provider or broadcast failures are retried on the next worker pass.
                failures += 1
                continue
            processed += 1
        return processed, failures

    async def reconcile(
        self,
        *,
        intent_id: UUID,
        solidified_head: TronBlock | None = None,
    ) -> str:
        intent = await self.session.scalar(
            select(TronWithdrawalIntent).where(
                TronWithdrawalIntent.id == intent_id
            )
        )
        if intent is None:
            raise LookupError("TRON withdrawal intent was not found")
        if intent.status in {"SIGNING", "UNCERTAIN"} and intent.transaction_id is None:
            elapsed = datetime.now(UTC) - intent.updated_at
            if elapsed >= timedelta(seconds=self.manual_review_after_seconds):
                return await self._set_manual_review(
                    intent_id=intent.id,
                    actor="tron-withdrawal-reconciler",
                    evidence_hash=self._evidence_hash(
                        {
                            "reason": "interrupted_signing_requires_review",
                            "state": intent.status,
                            "intent_id": str(intent.id),
                        }
                    ),
                )
            return intent.status
        if (
            intent.status
            not in {"SUBMITTED", "CONFIRMING", "UNCERTAIN", "MANUAL_REVIEW"}
            or intent.transaction_id is None
            or intent.operation_id is None
        ):
            raise FinancialLedgerConflict("Withdrawal is not eligible for reconciliation")
        quote, record = await self._load_identity(intent)
        token = await self.session.get(SupportedToken, quote.asset_token_id)
        network = await self.session.get(SupportedNetwork, quote.network_id)
        if token is None or network is None:
            raise FinancialLedgerConflict(
                "Withdrawal reconciliation asset or network is missing"
            )
        if record.transaction_id != intent.transaction_id:
            return await self._set_manual_review(
                intent_id=intent.id,
                actor="tron-withdrawal-reconciler",
                evidence_hash=self._evidence_hash(
                    {
                        "reason": "persisted_transaction_identity_mismatch",
                        "intent_txid": intent.transaction_id,
                        "record_txid": record.transaction_id,
                    }
                ),
            )
        recipient_address = quote.recipient_address
        if recipient_address is None:
            raise FinancialLedgerConflict(
                "Withdrawal reconciliation destination is missing"
            )
        expected_sender = await TronSignedTransactionStore(
            self.session,
            self.settings,
        )._wallet_address(quote.wallet_id)
        scaled_amount = Decimal(str(quote.amount)).scaleb(6)
        if scaled_amount != scaled_amount.to_integral_value():
            return await self._set_manual_review(
                intent_id=intent.id,
                actor="tron-withdrawal-reconciler",
                evidence_hash=self._evidence_hash(
                    {
                        "reason": "withdrawal_amount_not_base_unit_aligned",
                        "transaction_id": intent.transaction_id,
                    }
                ),
            )
        try:
            verify_transfer = (
                verify_solidified_native_transfer
                if token.symbol.upper() == "TRX"
                else verify_solidified_transfer
            )
            proof = await verify_transfer(
                providers=self.providers,
                transaction_id=intent.transaction_id,
                sender_address=expected_sender,
                recipient_address=recipient_address,
                amount_base_units=int(scaled_amount),
                solidified_head=solidified_head,
            )
        except TronExecutionError as exc:
            return await self._set_manual_review(
                intent_id=intent.id,
                actor="tron-withdrawal-reconciler",
                evidence_hash=self._evidence_hash(
                    {
                        "reason": "solidified_transaction_evidence_mismatch",
                        "transaction_id": intent.transaction_id,
                        "detail": str(exc),
                    }
                ),
            )

        if proof.outcome == "pending":
            if proof.transaction_info is None:
                elapsed = datetime.now(UTC) - intent.updated_at
                if elapsed >= timedelta(seconds=self.manual_review_after_seconds):
                    return await self._set_manual_review(
                        intent_id=intent.id,
                        actor="tron-withdrawal-reconciler",
                        evidence_hash=self._evidence_hash(
                            {
                                "reason": "transaction_not_found_after_timeout",
                                "transaction_id": intent.transaction_id,
                            }
                        ),
                    )
                return intent.status
            return await self._set_confirming(
                intent_id=intent.id,
                txid=intent.transaction_id,
            )

        info = proof.transaction_info
        block = proof.block
        if info is None or block is None:
            raise FinancialLedgerConflict(
                "Solidified transaction proof omitted its block identity"
            )
        confirmations = proof.solidified_head.number - info.block_number + 1
        if confirmations < network.confirmations:
            await self._set_confirming(
                intent_id=intent.id,
                txid=intent.transaction_id,
            )
            return "CONFIRMING"
        if info.fee_sun is None or type(info.fee_sun) is not int or info.fee_sun < 0:
            return await self._set_manual_review(
                intent_id=intent.id,
                actor="tron-withdrawal-reconciler",
                evidence_hash=self._evidence_hash(
                    {
                        "reason": "actual_network_fee_missing",
                        "transaction_id": intent.transaction_id,
                    }
                ),
            )
        if proof.outcome == "failed":
            await self._set_confirming(intent_id=intent.id, txid=intent.transaction_id)
            await FinancialLedgerService(self.session).release_failed_tron_withdrawal(
                operation_id=intent.operation_id,
                evidence_hash=self._evidence_hash(
                    {
                        "transaction_id": intent.transaction_id,
                        "block_number": info.block_number,
                        "block_id": block.block_id,
                        "result": "FAILED",
                    }
                ),
                actor="tron-withdrawal-reconciler",
                actual_fee_sun=info.fee_sun,
            )
            return "FAILED"

        if token.symbol.upper() == "TRX":
            native_transaction = next(
                (
                    item
                    for item in block.transactions
                    if item.transaction_hash.lower() == intent.transaction_id.lower()
                ),
                None,
            )
            if (
                native_transaction is None
                or len(native_transaction.native_transfers) != 1
                or native_transaction.trigger_contract_addresses
            ):
                raise FinancialLedgerConflict(
                    "Confirmed solidified proof has no exact native TRX transfer"
                )
            native_transfer = native_transaction.native_transfers[0]
            event_index = native_transfer.contract_index
            sender_address = native_transfer.owner_address
            recipient = native_transfer.recipient_address
            amount_base_units = native_transfer.amount_sun
            contract_address = TRON_MAINNET_NATIVE_CONTRACT_MARKER
            event_name = "native-transfer"
        else:
            event = proof.transfer_event
            if event is None:
                raise FinancialLedgerConflict(
                    "Confirmed solidified proof has no exact Transfer event"
                )
            event_index = event.event_index
            sender_address = event.sender
            recipient = event.recipient
            amount_base_units = event.amount_base_units
            contract_address = TRON_MAINNET_USDT_CONTRACT
            event_name = "Transfer"

        evidence = {
            "transaction_id": intent.transaction_id,
            "block_number": info.block_number,
            "solidified_block_number": proof.solidified_head.number,
            "block_id": block.block_id,
            "event_index": event_index,
            "sender": sender_address,
            "recipient": recipient,
            "amount_base_units": amount_base_units,
            "contract_address": contract_address,
            "network_key": TRON_MAINNET_NETWORK_KEY,
            "provider_agreement": True,
            "status": "SUCCESS",
            "event_name": event_name,
            "actual_fee_sun": info.fee_sun,
            "confirmations": confirmations,
        }
        evidence_hash = self._evidence_hash(evidence)
        await self._set_confirming(intent_id=intent.id, txid=intent.transaction_id)
        await FinancialLedgerService(self.session).complete_tron_withdrawal(
            operation_id=intent.operation_id,
            transfer_event={
                **evidence,
                "sender_address": sender_address,
                "recipient_address": recipient,
                "evidence_hash": evidence_hash,
            },
        )
        return "COMPLETED"

    async def _load_identity(
        self,
        intent: TronWithdrawalIntent,
    ) -> tuple[TransferQuote, TronWithdrawalSignedTransaction]:
        quote = await self.session.scalar(
            select(TransferQuote).where(TransferQuote.id == intent.quote_id)
        )
        record = await self.session.scalar(
            select(TronWithdrawalSignedTransaction).where(
                TronWithdrawalSignedTransaction.intent_id == intent.id
            )
        )
        if quote is None or record is None or quote.recipient_address is None:
            raise FinancialLedgerConflict("Withdrawal reconciliation identity is incomplete")
        return quote, record

    async def _set_confirming(self, *, intent_id: UUID, txid: str) -> str:
        intent = await self.session.scalar(
            select(TronWithdrawalIntent)
            .where(TronWithdrawalIntent.id == intent_id)
            .with_for_update()
        )
        if intent is None:
            raise LookupError("TRON withdrawal intent was not found")
        if intent.status == "CONFIRMING":
            return intent.status
        if intent.status not in {"SUBMITTED", "UNCERTAIN", "MANUAL_REVIEW"}:
            raise FinancialLedgerConflict("Withdrawal state changed during reconciliation")
        old_state = intent.status
        evidence_hash = self._evidence_hash(
            {"transaction_id": txid, "state": "CONFIRMING"}
        )
        intent.status = "CONFIRMING"
        self.session.add(
            TronWithdrawalAuditEvent(
                intent_id=intent.id,
                from_state=old_state,
                to_state="CONFIRMING",
                actor="tron-withdrawal-reconciler",
                evidence_hash=evidence_hash,
            )
        )
        await self.session.commit()
        return intent.status

    async def _set_manual_review(
        self,
        *,
        intent_id: UUID,
        actor: str,
        evidence_hash: str,
    ) -> str:
        intent = await self.session.scalar(
            select(TronWithdrawalIntent)
            .where(TronWithdrawalIntent.id == intent_id)
            .with_for_update()
        )
        if intent is None:
            raise LookupError("TRON withdrawal intent was not found")
        if intent.status == "MANUAL_REVIEW":
            return intent.status
        if intent.status not in {
            "SUBMITTED",
            "CONFIRMING",
            "UNCERTAIN",
            "SIGNED",
            "SIGNING",
        }:
            raise FinancialLedgerConflict("Withdrawal cannot enter manual review from this state")
        old_state = intent.status
        intent.status = "MANUAL_REVIEW"
        self.session.add(
            TronWithdrawalAuditEvent(
                intent_id=intent.id,
                from_state=old_state,
                to_state="MANUAL_REVIEW",
                actor=actor,
                evidence_hash=evidence_hash,
            )
        )
        await self.session.commit()
        return intent.status

    @staticmethod
    def _evidence_hash(value: dict[str, object]) -> str:
        return hashlib.sha256(
            json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
