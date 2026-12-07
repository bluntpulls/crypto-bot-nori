from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.stdlib import BoundLogger

from app.core.financial_execution import FinancialExecutionDisabledError
from app.core.tron_mainnet import (
    TRON_MAINNET_NATIVE_CONTRACT_MARKER,
    TRON_MAINNET_NATIVE_EVENT_MARKER,
    TRON_MAINNET_NETWORK_KEY,
    TRON_MAINNET_TRX_DECIMALS,
    TRON_MAINNET_USDT_CONTRACT,
    TRON_MAINNET_USDT_DECIMALS,
    validate_mainnet_trx_identity,
    validate_mainnet_usdt_identity,
)
from app.core.tron_trc20 import TRC20_TRANSFER_TOPIC
from app.database.enums import UserStatus
from app.database.models import (
    SupportedNetwork,
    SupportedToken,
    TronDepositAuditEvent,
    TronDepositObservation,
    User,
    Wallet,
    WalletAddress,
)
from app.services.financial_ledger_service import (
    FinancialLedgerConflict,
    FinancialLedgerService,
)
from app.services.operational_monitoring import record_treasury_worker_status

_TX_HASH = re.compile(r"[0-9a-f]{64}\Z")
_MAX_JOURNAL_AMOUNT = Decimal("1e18")
_BATCH_SIZE = 100


@dataclass(frozen=True)
class TronDepositCreditCycle:
    queued: int
    credited: int
    blocked: int
    rejected: int
    review_required: int
    failed: int


class TronDepositCreditRejected(ValueError):
    """A confirmed deposit has an immutable identity or policy failure."""


class TronDepositCreditDispatcher:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        logger: BoundLogger,
        batch_size: int = _BATCH_SIZE,
    ) -> None:
        if type(batch_size) is not int or not 1 <= batch_size <= 1000:
            raise ValueError("Deposit credit batch size must be between 1 and 1000")
        self.sessions = sessions
        self.logger = logger
        self.batch_size = batch_size

    async def run_once(self) -> TronDepositCreditCycle:
        async with self.sessions() as session:
            confirmed_ids = list(
                (
                    await session.scalars(
                        select(TronDepositObservation.id)
                        .where(TronDepositObservation.state == "CONFIRMED")
                        .order_by(
                            TronDepositObservation.confirmed_at,
                            TronDepositObservation.id,
                        )
                        .limit(self.batch_size)
                    )
                ).all()
            )

        queued = 0
        rejected = 0
        review_required = 0
        failed = 0
        for observation_id in confirmed_ids:
            try:
                outcome = await self._queue_confirmed(observation_id)
            except SQLAlchemyError as exc:
                failed += 1
                self._log_failure("queue", observation_id, exc)
                continue
            except Exception as exc:
                failed += 1
                self._log_failure("queue", observation_id, exc)
                continue
            queued += outcome == "queued"
            rejected += outcome == "rejected"
            review_required += outcome == "review"

        async with self.sessions() as session:
            pending_ids = list(
                (
                    await session.scalars(
                        select(TronDepositObservation.id)
                        .where(TronDepositObservation.state == "CREDIT_PENDING")
                        .order_by(
                            TronDepositObservation.confirmed_at,
                            TronDepositObservation.id,
                        )
                        .limit(self.batch_size)
                    )
                ).all()
            )

        credited = 0
        blocked = 0
        for observation_id in pending_ids:
            try:
                await self._credit(observation_id)
            except FinancialExecutionDisabledError:
                blocked += 1
                self.logger.warning(
                    "tron_deposit_credit_blocked",
                    observation_id=str(observation_id),
                    reason="financial_execution_disabled",
                )
            except FinancialLedgerConflict as exc:
                review_required += 1
                await self._mark_review_required(observation_id, "ledger_invariant_conflict")
                self._log_failure("credit", observation_id, exc)
            except LookupError as exc:
                review_required += 1
                await self._mark_review_required(observation_id, "ledger_source_missing")
                self._log_failure("credit", observation_id, exc)
            except SQLAlchemyError as exc:
                failed += 1
                self._log_failure("credit", observation_id, exc)
            except Exception as exc:
                failed += 1
                self._log_failure("credit", observation_id, exc)
            else:
                credited += 1

        async with self.sessions() as session:
            reorg_ids = list(
                (
                    await session.scalars(
                        select(TronDepositObservation.id)
                        .where(TronDepositObservation.state == "REORG_DETECTED")
                        .order_by(
                            TronDepositObservation.reorg_detected_at,
                            TronDepositObservation.id,
                        )
                        .limit(self.batch_size)
                    )
                ).all()
            )

        for observation_id in reorg_ids:
            try:
                await self._reverse_reorg(observation_id)
            except FinancialExecutionDisabledError:
                blocked += 1
                self.logger.warning(
                    "tron_deposit_reversal_blocked",
                    observation_id=str(observation_id),
                    reason="financial_execution_disabled",
                )
            except FinancialLedgerConflict as exc:
                review_required += 1
                await self._record_reversal_review(observation_id, exc)
            except SQLAlchemyError as exc:
                failed += 1
                self._log_failure("reorg_reversal", observation_id, exc)
            except Exception as exc:
                failed += 1
                self._log_failure("reorg_reversal", observation_id, exc)

        cycle = TronDepositCreditCycle(
            queued=queued,
            credited=credited,
            blocked=blocked,
            rejected=rejected,
            review_required=review_required,
            failed=failed,
        )
        async with self.sessions() as session:
            async with session.begin():
                await record_treasury_worker_status(
                    session,
                    worker_name="tron_deposit_credit_dispatcher",
                    state="degraded" if failed else "healthy",
                    successful_run=failed == 0,
                    error_category="deposit_credit_cycle_failed" if failed else None,
                    processed_count=queued + credited,
                )
        return cycle

    async def _queue_confirmed(self, observation_id: UUID) -> str:
        async with self.sessions() as session:
            async with session.begin():
                observation = await session.scalar(
                    select(TronDepositObservation)
                    .where(TronDepositObservation.id == observation_id)
                    .with_for_update()
                )
                if observation is None or observation.state != "CONFIRMED":
                    return "skipped"
                try:
                    confirmation_audit = await self._validate_confirmed(
                        session,
                        observation,
                    )
                except TronDepositCreditRejected as exc:
                    await self._set_terminal_state(
                        session,
                        observation,
                        state="CREDIT_REJECTED",
                        error_code=self._error_code(exc),
                    )
                    return "rejected"
                except FinancialLedgerConflict:
                    await self._set_terminal_state(
                        session,
                        observation,
                        state="CREDIT_REVIEW_REQUIRED",
                        error_code="credit_identity_ambiguous",
                    )
                    return "review"

                audit = TronDepositAuditEvent(
                    observation_id=observation.id,
                    from_state="CONFIRMED",
                    to_state="CREDIT_PENDING",
                    actor="tron-deposit-credit-dispatcher",
                    evidence_hash=observation.evidence_hash,
                    primary_provider_id=confirmation_audit.primary_provider_id,
                    secondary_provider_id=confirmation_audit.secondary_provider_id,
                )
                session.add(audit)
                await session.flush()
                observation.state = "CREDIT_PENDING"
                observation.credit_error_code = None
                await session.flush()
                return "queued"

    async def _validate_confirmed(
        self,
        session: AsyncSession,
        observation: TronDepositObservation,
    ) -> TronDepositAuditEvent:
        if (
            not _TX_HASH.fullmatch(observation.transaction_hash)
            or observation.event_index < 0
        ):
            raise TronDepositCreditRejected("deposit_event_identity_invalid")
        if (
            not observation.provider_agreement
            or observation.evidence_hash is None
            or observation.confirmed_at is None
            or observation.solidified_block_number is None
            or observation.solidified_block_number < observation.block_number
        ):
            raise FinancialLedgerConflict("Confirmed deposit evidence is incomplete")

        network = await session.scalar(
            select(SupportedNetwork)
            .where(SupportedNetwork.id == observation.network_id)
            .with_for_update()
        )
        token = await session.scalar(
            select(SupportedToken)
            .where(
                SupportedToken.id == observation.token_id,
                SupportedToken.network_id == observation.network_id,
            )
            .with_for_update()
        )
        address = await session.scalar(
            select(WalletAddress)
            .where(
                WalletAddress.id == observation.wallet_address_id,
                WalletAddress.network_id == observation.network_id,
            )
            .with_for_update()
        )
        if network is None or token is None or address is None:
            raise TronDepositCreditRejected("deposit_owner_identity_missing")
        if token.symbol == "USDT":
            expected_contract = TRON_MAINNET_USDT_CONTRACT
            expected_topic = TRC20_TRANSFER_TOPIC
            expected_decimals = TRON_MAINNET_USDT_DECIMALS
            identity_validator = validate_mainnet_usdt_identity
            contract_address = token.contract_address or ""
        elif token.symbol == "TRX":
            expected_contract = TRON_MAINNET_NATIVE_CONTRACT_MARKER
            expected_topic = TRON_MAINNET_NATIVE_EVENT_MARKER
            expected_decimals = TRON_MAINNET_TRX_DECIMALS
            identity_validator = validate_mainnet_trx_identity
            contract_address = token.contract_address
        else:
            raise TronDepositCreditRejected("deposit_asset_unsupported")
        try:
            identity_validator(
                network_key=network.key,
                network_family=network.network_family,
                chain_id=network.chain_id,
                is_testnet=network.is_testnet,
                network_active=network.is_active,
                token_symbol=token.symbol,
                token_kind=token.kind.value,
                token_contract_address=contract_address,
                token_decimals=token.decimals,
                token_active=token.is_active,
            )
        except ValueError as exc:
            raise TronDepositCreditRejected("deposit_network_or_token_invalid") from exc
        if (
            network.key != TRON_MAINNET_NETWORK_KEY
            or observation.token_contract_address != expected_contract
            or observation.event_topic != expected_topic
            or observation.token_decimals != expected_decimals
            or token.decimals != expected_decimals
            or observation.confirmations < network.confirmations
            or address.address != observation.recipient_address
        ):
            raise TronDepositCreditRejected("deposit_network_or_recipient_mismatch")
        amount_base_units = Decimal(str(observation.amount_base_units))
        if (
            amount_base_units <= 0
            or amount_base_units != amount_base_units.to_integral_value()
            or amount_base_units.scaleb(-expected_decimals) >= _MAX_JOURNAL_AMOUNT
        ):
            raise TronDepositCreditRejected("deposit_amount_invalid")
        wallet = await session.scalar(
            select(Wallet)
            .where(Wallet.id == address.wallet_id)
            .with_for_update()
        )
        if wallet is None or not wallet.is_active or wallet.status != "active":
            raise TronDepositCreditRejected("deposit_wallet_ineligible")
        user = await session.get(User, wallet.user_id)
        if user is None or user.status != UserStatus.ACTIVE:
            raise TronDepositCreditRejected("deposit_owner_ineligible")

        confirmation_audit = await session.scalar(
            select(TronDepositAuditEvent)
            .where(
                TronDepositAuditEvent.observation_id == observation.id,
                TronDepositAuditEvent.to_state == "CONFIRMED",
            )
            .order_by(TronDepositAuditEvent.created_at.desc())
            .limit(1)
        )
        if (
            confirmation_audit is None
            or not confirmation_audit.primary_provider_id
            or not confirmation_audit.secondary_provider_id
            or confirmation_audit.primary_provider_id
            == confirmation_audit.secondary_provider_id
            or not confirmation_audit.evidence_hash
            or confirmation_audit.evidence_hash != observation.evidence_hash
        ):
            raise FinancialLedgerConflict("Confirmation audit evidence is missing")
        return confirmation_audit

    async def _set_terminal_state(
        self,
        session: AsyncSession,
        observation: TronDepositObservation,
        *,
        state: str,
        error_code: str,
    ) -> None:
        confirmation_audit = await session.scalar(
            select(TronDepositAuditEvent)
            .where(
                TronDepositAuditEvent.observation_id == observation.id,
                TronDepositAuditEvent.to_state == "CONFIRMED",
            )
            .order_by(TronDepositAuditEvent.created_at.desc())
            .limit(1)
        )
        facts = {
            "error_code": error_code,
            "observation_id": str(observation.id),
            "source_evidence": observation.evidence_hash,
        }
        digest = hashlib.sha256(
            json.dumps(facts, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        session.add(
            TronDepositAuditEvent(
                observation_id=observation.id,
                from_state=observation.state,
                to_state=state,
                actor="tron-deposit-credit-dispatcher",
                evidence_hash=digest,
                primary_provider_id=(
                    confirmation_audit.primary_provider_id
                    if confirmation_audit is not None
                    else "credit-dispatcher"
                ),
                secondary_provider_id=(
                    confirmation_audit.secondary_provider_id
                    if confirmation_audit is not None
                    else None
                ),
            )
        )
        await session.flush()
        observation.state = state
        observation.credit_error_code = error_code
        await session.flush()

    async def _credit(self, observation_id: UUID) -> None:
        async with self.sessions() as session:
            async with session.begin():
                await FinancialLedgerService(session).credit_tron_deposit(observation_id)

    async def _reverse_reorg(self, observation_id: UUID) -> None:
        async with self.sessions() as session:
            async with session.begin():
                observation = await session.scalar(
                    select(TronDepositObservation)
                    .where(
                        TronDepositObservation.id == observation_id,
                        TronDepositObservation.state == "REORG_DETECTED",
                    )
                    .with_for_update()
                )
                if observation is None:
                    return
                if observation.evidence_hash is None:
                    raise FinancialLedgerConflict(
                        "TRON deposit reorganization evidence is missing"
                    )
                await FinancialLedgerService(session).reverse_tron_deposit(
                    observation.id,
                    reorg_evidence_hash=observation.evidence_hash,
                )

    async def _record_reversal_review(
        self,
        observation_id: UUID,
        error: FinancialLedgerConflict,
    ) -> None:
        async with self.sessions() as session:
            async with session.begin():
                observation = await session.scalar(
                    select(TronDepositObservation)
                    .where(
                        TronDepositObservation.id == observation_id,
                        TronDepositObservation.state == "REORG_DETECTED",
                    )
                    .with_for_update()
                )
                if observation is None:
                    return
                reorg_audit = await session.scalar(
                    select(TronDepositAuditEvent)
                    .where(
                        TronDepositAuditEvent.observation_id == observation.id,
                        TronDepositAuditEvent.to_state == "REORG_DETECTED",
                        TronDepositAuditEvent.evidence_hash == observation.evidence_hash,
                    )
                    .order_by(TronDepositAuditEvent.created_at.desc())
                    .limit(1)
                )
                reason = "reorg_reversal_requires_review"
                digest = hashlib.sha256(
                    json.dumps(
                        {
                            "observation_id": str(observation.id),
                            "reason": reason,
                            "error_type": type(error).__name__,
                        },
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                ).hexdigest()
                session.add(
                    TronDepositAuditEvent(
                        observation_id=observation.id,
                        from_state="REORG_DETECTED",
                        to_state="REORG_DETECTED",
                        actor="tron-deposit-credit-dispatcher",
                        evidence_hash=digest,
                        primary_provider_id=(
                            reorg_audit.primary_provider_id
                            if reorg_audit is not None
                            else "credit-dispatcher"
                        ),
                        secondary_provider_id=(
                            reorg_audit.secondary_provider_id
                            if reorg_audit is not None
                            else None
                        ),
                    )
                )
                observation.credit_error_code = reason
                await session.flush()

    async def _mark_review_required(
        self,
        observation_id: UUID,
        error_code: str,
    ) -> None:
        async with self.sessions() as session:
            async with session.begin():
                observation = await session.scalar(
                    select(TronDepositObservation)
                    .where(
                        TronDepositObservation.id == observation_id,
                        TronDepositObservation.state == "CREDIT_PENDING",
                    )
                    .with_for_update()
                )
                if observation is None:
                    return
                await self._set_terminal_state(
                    session,
                    observation,
                    state="CREDIT_REVIEW_REQUIRED",
                    error_code=error_code,
                )

    def _error_code(self, error: TronDepositCreditRejected) -> str:
        value = str(error)
        if re.fullmatch(r"[a-z0-9_]{1,64}", value):
            return value
        return "deposit_validation_failed"

    def _log_failure(self, phase: str, observation_id: UUID, error: Exception) -> None:
        self.logger.error(
            "tron_deposit_credit_failed",
            phase=phase,
            observation_id=str(observation_id),
            error_type=type(error).__name__,
        )
