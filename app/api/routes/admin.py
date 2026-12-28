from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.api.dependencies.auth import require_operator_auth, settings_dep
from app.blockchain.services.registry import AdapterRegistry
from app.core import financial_execution
from app.core.config import Settings
from app.core.redis import get_redis
from app.database.enums import TxDirection, TxStatus
from app.database.models import (
    Deposit,
    EthereumWithdrawalExecution,
    FinancialJournal,
    FinancialOperation,
    PaymentCheck,
    PaymentCheckClaim,
    SupportedNetwork,
    SupportedToken,
    Transaction,
    TransferQuote,
    TronWithdrawalIntent,
    User,
    Wallet,
)
from app.database.session import get_session
from app.services.financial_history import (
    deposit_display_status,
    reviewed_withdrawal_display_status,
)
from app.services.financial_ledger_service import FinancialLedgerConflict
from app.services.price_service import PriceService
from app.services.reviewed_withdrawal_service import ReviewedWithdrawalService

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_operator_auth)])


class WithdrawalReviewBody(BaseModel):
    idempotency_key: str = Field(min_length=1, max_length=128)
    reason: str | None = Field(default=None, max_length=512)

    @field_validator("idempotency_key")
    @classmethod
    def normalize_idempotency_key(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Idempotency key cannot be empty")
        return value

    @field_validator("reason")
    @classmethod
    def normalize_reason(cls, value: str | None) -> str | None:
        return value.strip() or None if value is not None else None


def _reviewed_withdrawal_service(
    session: AsyncSession,
    settings: Settings,
    prices: PriceService,
) -> ReviewedWithdrawalService:
    return ReviewedWithdrawalService(
        session,
        settings,
        AdapterRegistry(settings),
        prices,
    )


@router.get("/stats")
async def stats(
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
) -> dict:
    users = await session.scalar(select(func.count()).select_from(User))
    wallets = await session.scalar(select(func.count()).select_from(Wallet))
    deposits = await session.scalar(
        select(func.count()).select_from(Transaction).where(Transaction.direction == TxDirection.DEPOSIT)
    )
    withdrawals = await session.scalar(
        select(func.count()).select_from(Transaction).where(Transaction.direction == TxDirection.WITHDRAWAL)
    )
    pending = await session.scalar(
        select(func.count())
        .select_from(Transaction)
        .where(Transaction.status.in_(
                [
                    TxStatus.CREATED,
                    TxStatus.PENDING,
                    TxStatus.SIGNED,
                    TxStatus.BROADCASTED,
                    TxStatus.CONFIRMING,
                ]
            ))
    )
    failed = await session.scalar(
        select(func.count()).select_from(Transaction).where(Transaction.status == TxStatus.FAILED)
    )
    return {
        "users": users or 0,
        "wallets": wallets or 0,
        "deposits": deposits or 0,
        "withdrawals": withdrawals or 0,
        "pending_transactions": pending or 0,
        "failed_transactions": failed or 0,
        "tron_shasta_usdt": (
            "configured"
            if settings.tron_shasta_usdt_contract
            else "unavailable - contract not configured"
        ),
        "note": "Balances are on-chain; admin cannot mutate user balances.",
    }


@router.get("/withdrawals/pending-review")
async def list_withdrawals_pending_review(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_session),
) -> dict:
    fee_token = aliased(SupportedToken)
    network_fee_token = aliased(SupportedToken)
    filters = (
        FinancialOperation.operation_type == "withdrawal",
        FinancialOperation.review_status == "pending_review",
        FinancialOperation.status == "reserved",
        TransferQuote.status == "confirmed",
    )
    total = await session.scalar(
        select(func.count())
        .select_from(FinancialOperation)
        .join(TransferQuote, TransferQuote.id == FinancialOperation.quote_id)
        .where(*filters)
    )
    rows = await session.execute(
        select(
            FinancialOperation,
            TransferQuote,
            SupportedNetwork,
            SupportedToken,
            fee_token,
            network_fee_token,
        )
        .join(TransferQuote, TransferQuote.id == FinancialOperation.quote_id)
        .join(SupportedNetwork, SupportedNetwork.id == TransferQuote.network_id)
        .join(SupportedToken, SupportedToken.id == TransferQuote.asset_token_id)
        .join(fee_token, fee_token.id == TransferQuote.fee_token_id)
        .outerjoin(
            network_fee_token,
            network_fee_token.id == TransferQuote.network_fee_token_id,
        )
        .where(*filters)
        .order_by(FinancialOperation.created_at, FinancialOperation.id)
        .limit(limit)
        .offset(offset)
    )
    rows = list(rows)
    quote_ids = [quote.id for _, quote, *_ in rows]
    claim_rows = await session.execute(
        select(PaymentCheckClaim, PaymentCheck, User)
        .join(PaymentCheck, PaymentCheck.id == PaymentCheckClaim.payment_check_id)
        .join(User, User.id == PaymentCheckClaim.claimant_user_id)
        .where(PaymentCheckClaim.quote_id.in_(quote_ids))
    )
    claims_by_quote = {
        claim.quote_id: (claim, check, claimant)
        for claim, check, claimant in claim_rows
    }
    intent_rows = await session.execute(
        select(
            TronWithdrawalIntent.quote_id,
            TronWithdrawalIntent.status,
            TronWithdrawalIntent.transaction_id,
            TronWithdrawalIntent.resource_estimate,
        ).where(TronWithdrawalIntent.quote_id.in_(quote_ids))
    )
    intents_by_quote = {
        quote_id: {
            "status": intent_status,
            "transaction_id": transaction_id,
            "resource_estimate": resource_estimate,
        }
        for quote_id, intent_status, transaction_id, resource_estimate in intent_rows
    }
    items = [
        {
            "operation_id": str(operation.id),
            "quote_id": str(quote.id),
            "user_id": quote.user_id,
            "wallet_id": quote.wallet_id,
            "network": network.key,
            "asset": token.symbol.upper(),
            "amount": str(quote.amount),
            "recipient_address": quote.recipient_address,
            "estimated_network_fee": str(quote.estimated_network_fee),
            "estimated_network_fee_asset": (
                network_fee_token.symbol.upper()
                if network_fee_token is not None
                else None
            ),
            "maximum_network_fee": (
                str(quote.maximum_network_fee)
                if quote.maximum_network_fee is not None
                else None
            ),
            "platform_fee_amount": str(quote.platform_fee_amount),
            "platform_fee_asset": fee_token.symbol.upper(),
            "reserved_principal_amount": str(quote.amount),
            "reserved_principal_asset": token.symbol.upper(),
            "reserved_service_fee_amount": str(quote.platform_fee_amount),
            "reserved_service_fee_asset": fee_token.symbol.upper(),
            "status": operation.status,
            "review_status": operation.review_status,
            "withdrawal_intent": intents_by_quote.get(quote.id),
            "source": "payment_check" if quote.id in claims_by_quote else "withdrawal",
            "payment_check": (
                {
                    "id": claims_by_quote[quote.id][1].id,
                    "code": claims_by_quote[quote.id][1].code,
                    "claimant_user_id": claims_by_quote[quote.id][2].id,
                    "claimant_username": claims_by_quote[quote.id][2].username,
                    "claim_created_at": (
                        claims_by_quote[quote.id][0].created_at.isoformat()
                        if claims_by_quote[quote.id][0].created_at is not None
                        else None
                    ),
                    "check_expires_at": (
                        claims_by_quote[quote.id][1].expires_at.isoformat()
                        if claims_by_quote[quote.id][1].expires_at is not None
                        else None
                    ),
                }
                if quote.id in claims_by_quote
                else None
            ),
            "created_at": (
                operation.created_at.isoformat()
                if operation.created_at is not None
                else None
            ),
        }
        for operation, quote, network, token, fee_token, network_fee_token in rows
    ]
    return {"items": items, "total": total or 0, "limit": limit, "offset": offset}


@router.post("/withdrawals/{quote_id}/approve")
async def approve_reviewed_withdrawal(
    quote_id: UUID,
    body: WithdrawalReviewBody,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
) -> dict:
    try:
        transaction = await _reviewed_withdrawal_service(
            session,
            settings,
            PriceService(settings, await get_redis()),
        ).approve(
            quote_id=quote_id,
            actor="operator-api",
            idempotency_key=body.idempotency_key,
            reason=body.reason,
        )
    except financial_execution.FinancialExecutionDisabledError as exc:
        raise HTTPException(503, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except FinancialLedgerConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if isinstance(transaction, TronWithdrawalIntent):
        return {
            "quote_id": str(quote_id),
            "review_status": "approved",
            "withdrawal_status": transaction.status,
            "operation_status": "reserved",
            "transaction_id": transaction.transaction_id,
            "execution_enabled": financial_execution.FINANCIAL_EXECUTION_ENABLED,
        }
    return {
        "quote_id": str(quote_id),
        "review_status": "approved",
        "transaction": {
            "id": transaction.id,
            "status": transaction.status.value,
            "tx_hash": transaction.tx_hash,
        },
    }


@router.post("/withdrawals/{quote_id}/reject")
async def reject_reviewed_withdrawal(
    quote_id: UUID,
    body: WithdrawalReviewBody,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
) -> dict:
    try:
        operation = await _reviewed_withdrawal_service(
            session,
            settings,
            PriceService(settings, await get_redis()),
        ).reject(
            quote_id=quote_id,
            actor="operator-api",
            idempotency_key=body.idempotency_key,
            reason=body.reason,
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except FinancialLedgerConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {
        "quote_id": str(quote_id),
        "operation_id": str(operation.id),
        "review_status": operation.review_status,
        "operation_status": operation.status,
    }


@router.get("/transactions")
async def list_transaction_status(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    user_id: int | None = Query(default=None, gt=0),
    network: str | None = Query(default=None, min_length=1, max_length=32),
    asset: str | None = Query(default=None, min_length=1, max_length=32),
    status: str | None = Query(default=None, min_length=1, max_length=24),
    created_after: datetime | None = Query(default=None),
    created_before: datetime | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
) -> dict:
    if created_after is not None and created_before is not None:
        if created_after > created_before:
            raise HTTPException(422, "created_after must not be later than created_before")

    network_key = network.strip().lower() if network is not None else None
    asset_symbol = asset.strip().upper() if asset is not None else None
    status_value = status.strip().lower() if status is not None else None
    tx_status = next(
        (item for item in TxStatus if item.value == status_value),
        None,
    )
    service_fee_token = aliased(SupportedToken)
    persisted_statuses = {
        *(item.value for item in TxStatus),
        "reserved",
        "uncertain",
        "succeeded",
        "failed",
        "cancelled",
        "not_required",
        "pending_review",
        "approved",
        "rejected",
        "legacy_confirmed",
        "pending",
        "credited",
        "reversed",
        "reorged",
        "review_required",
        "draft",
        "posted",
        "reservation",
        "accrual",
        "release",
        "reversal",
        "settlement",
        "deposit",
        "deposit_reversal",
        "internal_transfer",
        "withdrawal_reservation",
        "withdrawal_release",
        "withdrawal_settlement",
        "treasury_payout_source",
        "treasury_payout_dest",
        "treasury_payout_asset",
        "treasury_network_fee",
        "treasury_liquidity_funding",
    }
    if status_value is not None and status_value not in persisted_statuses:
        raise HTTPException(422, "Unsupported persisted transaction status")

    transaction_filters = []
    if user_id is not None:
        transaction_filters.append(Transaction.user_id == user_id)
    if network_key is not None:
        transaction_filters.append(SupportedNetwork.key == network_key)
    if asset_symbol is not None:
        transaction_filters.append(Transaction.asset_symbol == asset_symbol)
    if created_after is not None:
        transaction_filters.append(Transaction.created_at >= created_after)
    if created_before is not None:
        transaction_filters.append(Transaction.created_at <= created_before)
    if status_value is not None:
        transaction_status_filter = (
            Transaction.status == tx_status if tx_status is not None else False
        )
        journal_match = or_(
            select(FinancialJournal.id)
            .where(
                FinancialJournal.operation_id == FinancialOperation.id,
                or_(
                    FinancialJournal.status == status_value,
                    FinancialJournal.journal_type == status_value,
                ),
            )
            .exists(),
            select(FinancialJournal.id)
            .where(
                FinancialJournal.deposit_id == Deposit.id,
                or_(
                    FinancialJournal.status == status_value,
                    FinancialJournal.journal_type == status_value,
                ),
            )
            .exists(),
        )
        transaction_filters.append(
            or_(
                transaction_status_filter,
                FinancialOperation.status == status_value,
                FinancialOperation.review_status == status_value,
                Deposit.ledger_state == status_value,
                journal_match,
            )
        )

    transaction_from = (
        Transaction.__table__
        .join(
            SupportedNetwork.__table__,
            SupportedNetwork.id == Transaction.network_id,
        )
        .outerjoin(
            TransferQuote.__table__,
            TransferQuote.id == Transaction.transfer_quote_id,
        )
        .outerjoin(
            FinancialOperation.__table__,
            FinancialOperation.quote_id == TransferQuote.id,
        )
        .outerjoin(
            Deposit.__table__,
            Deposit.transaction_id == Transaction.id,
        )
        .outerjoin(Wallet.__table__, Wallet.id == Transaction.wallet_id)
        .outerjoin(
            service_fee_token,
            service_fee_token.id == Transaction.service_fee_token_id,
        )
    )
    transaction_total = await session.scalar(
        select(func.count())
        .select_from(transaction_from)
        .where(*transaction_filters)
    )
    transaction_rows = await session.execute(
        select(
            Transaction,
            SupportedNetwork.key,
            SupportedNetwork.native_symbol,
            TransferQuote,
            FinancialOperation,
            Deposit,
            Wallet.id,
            Wallet.label,
            service_fee_token.symbol,
        )
        .select_from(transaction_from)
        .where(*transaction_filters)
        .order_by(Transaction.created_at.desc(), Transaction.id.desc())
        .limit(offset + limit)
    )
    transactions = list(transaction_rows)
    execution_by_transaction: dict[int, EthereumWithdrawalExecution] = {}
    if transactions:
        execution_rows = await session.scalars(
            select(EthereumWithdrawalExecution).where(
                EthereumWithdrawalExecution.transaction_id.in_(
                    [row[0].id for row in transactions]
                )
            )
        )
        execution_by_transaction = {
            execution.transaction_id: execution for execution in execution_rows
        }

    operation_filters = [Transaction.id.is_(None)]
    if user_id is not None:
        operation_filters.append(TransferQuote.user_id == user_id)
    if network_key is not None:
        operation_filters.append(SupportedNetwork.key == network_key)
    if asset_symbol is not None:
        operation_filters.append(SupportedToken.symbol == asset_symbol)
    if created_after is not None:
        operation_filters.append(FinancialOperation.created_at >= created_after)
    if created_before is not None:
        operation_filters.append(FinancialOperation.created_at <= created_before)
    if status_value is not None:
        operation_filters.append(
            or_(
                FinancialOperation.status == status_value,
                FinancialOperation.review_status == status_value,
                select(FinancialJournal.id)
                .where(
                    FinancialJournal.operation_id == FinancialOperation.id,
                    or_(
                        FinancialJournal.status == status_value,
                        FinancialJournal.journal_type == status_value,
                    ),
                )
                .exists(),
            )
        )
    operation_from = (
        FinancialOperation.__table__
        .join(TransferQuote.__table__, TransferQuote.id == FinancialOperation.quote_id)
        .join(SupportedNetwork.__table__, SupportedNetwork.id == TransferQuote.network_id)
        .join(SupportedToken.__table__, SupportedToken.id == TransferQuote.asset_token_id)
        .outerjoin(
            Transaction.__table__,
            Transaction.transfer_quote_id == TransferQuote.id,
        )
        .outerjoin(Wallet.__table__, Wallet.id == TransferQuote.wallet_id)
    )
    operation_total = await session.scalar(
        select(func.count())
        .select_from(operation_from)
        .where(*operation_filters)
    )
    operation_rows = await session.execute(
        select(
            FinancialOperation,
            TransferQuote,
            SupportedNetwork.key,
            SupportedToken.symbol,
            Wallet.id,
            Wallet.label,
        )
        .select_from(operation_from)
        .where(*operation_filters)
        .order_by(FinancialOperation.created_at.desc(), FinancialOperation.id.desc())
        .limit(offset + limit)
    )
    operations = list(operation_rows)

    operation_ids = {
        operation.id
        for _, _, _, _, operation, _, _, _, _ in transactions
        if operation is not None
    }
    operation_ids.update(operation.id for operation, _, _, _, _, _ in operations)
    deposit_ids = {
        deposit.id
        for _, _, _, _, _, deposit, _, _, _ in transactions
        if deposit is not None
    }
    journals_by_operation: dict[UUID, list[dict[str, str | None]]] = {}
    journals_by_deposit: dict[int, list[dict[str, str | None]]] = {}
    if operation_ids or deposit_ids:
        journal_filters = []
        if operation_ids:
            journal_filters.append(FinancialJournal.operation_id.in_(operation_ids))
        if deposit_ids:
            journal_filters.append(FinancialJournal.deposit_id.in_(deposit_ids))
        journal_rows = await session.execute(
            select(
                FinancialJournal.operation_id,
                FinancialJournal.deposit_id,
                FinancialJournal.journal_type,
                FinancialJournal.status,
                FinancialJournal.posted_at,
            )
            .where(or_(*journal_filters))
            .order_by(FinancialJournal.created_at, FinancialJournal.id)
        )
        for operation_id, deposit_id, journal_type, journal_status, posted_at in journal_rows:
            journal = {
                "type": journal_type,
                "status": journal_status,
                "posted_at": posted_at.isoformat() if posted_at is not None else None,
            }
            if operation_id is not None:
                journals_by_operation.setdefault(operation_id, []).append(journal)
            if deposit_id is not None:
                journals_by_deposit.setdefault(deposit_id, []).append(journal)

    items = []
    for (
        tx,
        network_name,
        native_symbol,
        quote,
        operation,
        deposit,
        wallet_id,
        wallet_label,
        service_fee_symbol,
    ) in transactions:
        execution = execution_by_transaction.get(tx.id)
        quote_id = quote.id if quote is not None else None
        fees = []
        service_fee_usd = Decimal(str(getattr(tx, "service_fee_usd", 0) or 0))
        if service_fee_usd > 0:
            fees.append(
                {
                    "type": "service",
                    "amount": str(getattr(tx, "service_fee_amount", 0)),
                    "asset": service_fee_symbol,
                    "amount_usd": str(service_fee_usd),
                }
            )
        if getattr(tx, "fee_amount", None) is not None:
            fees.append(
                {
                    "type": (
                        "network_actual"
                        if getattr(tx, "network_fee_is_actual", False)
                        else "network_estimate"
                    ),
                    "amount": str(tx.fee_amount),
                    "asset": native_symbol,
                    "amount_usd": (
                        str(tx.network_fee_usd)
                        if getattr(tx, "network_fee_usd", None) is not None
                        else None
                    ),
                }
            )
        elif quote is not None:
            estimated_network_fee_usd = Decimal(
                str(getattr(quote, "estimated_network_fee_usd", 0) or 0)
            )
            if estimated_network_fee_usd > 0:
                fees.append(
                    {
                        "type": "network_estimate",
                        "amount_usd": str(estimated_network_fee_usd),
                    }
                )
        if operation is not None and operation.review_status in {
            "pending_review",
            "approved",
            "legacy_confirmed",
        }:
            display_status = reviewed_withdrawal_display_status(
                operation.review_status,
                operation.status,
                tx.status,
                execution.recovery_status if execution is not None else None,
            )
        elif deposit is not None:
            display_status = deposit_display_status(tx.status, deposit.ledger_state)
        else:
            display_status = tx.status.value
        items.append(
            {
                "record_type": "transaction",
                "transaction_id": tx.id,
                "operation_id": str(operation.id) if operation is not None else None,
                "quote_id": str(quote_id) if quote_id is not None else None,
                "user_id": tx.user_id,
                "wallet_id": wallet_id,
                "wallet_label": wallet_label,
                "network": network_name,
                "asset": tx.asset_symbol,
                "direction": tx.direction.value,
                "amount": str(tx.amount),
                "transaction_status": tx.status.value,
                "display_status": display_status,
                "operation_status": operation.status if operation is not None else None,
                "review_status": (
                    operation.review_status if operation is not None else None
                ),
                "ethereum_execution_status": (
                    execution.recovery_status if execution is not None else None
                ),
                "evm_execution_status": (
                    execution.recovery_status if execution is not None else None
                ),
                "deposit_ledger_state": (
                    deposit.ledger_state if deposit is not None else None
                ),
                "fees": fees,
                "ledger_journals": (
                    journals_by_deposit.get(deposit.id, [])
                    if deposit is not None
                    else journals_by_operation.get(operation.id, [])
                    if operation is not None
                    else []
                ),
                "tx_hash": tx.tx_hash,
                "created_at": tx.created_at.isoformat() if tx.created_at else None,
            }
        )
    for operation, quote, network_name, asset_symbol, wallet_id, wallet_label in operations:
        fees = []
        platform_fee_usd = Decimal(
            str(getattr(quote, "platform_fee_usd", 0) or 0)
        )
        if platform_fee_usd > 0:
            fees.append(
                {
                    "type": "service",
                    "amount_usd": str(platform_fee_usd),
                }
            )
        estimated_network_fee_usd = Decimal(
            str(getattr(quote, "estimated_network_fee_usd", 0) or 0)
        )
        if estimated_network_fee_usd > 0:
            fees.append(
                {
                    "type": "network_estimate",
                    "amount_usd": str(estimated_network_fee_usd),
                }
            )
        items.append(
            {
                "record_type": "financial_operation",
                "transaction_id": None,
                "operation_id": str(operation.id),
                "quote_id": str(quote.id),
                "user_id": quote.user_id,
                "wallet_id": wallet_id,
                "wallet_label": wallet_label,
                "network": network_name,
                "asset": asset_symbol.upper(),
                "direction": operation.operation_type,
                "amount": str(quote.amount),
                "transaction_status": None,
                "display_status": (
                    reviewed_withdrawal_display_status(
                        operation.review_status,
                        operation.status,
                    )
                    if operation.operation_type == "withdrawal"
                    else operation.status
                ),
                "operation_status": operation.status,
                "review_status": operation.review_status,
                "deposit_ledger_state": None,
                "ledger_journals": journals_by_operation.get(operation.id, []),
                "fees": fees,
                "tx_hash": None,
                "created_at": (
                    operation.created_at.isoformat()
                    if operation.created_at is not None
                    else None
                ),
            }
        )
    items.sort(
        key=lambda item: (
            item["created_at"] or "",
            item["record_type"],
            item["transaction_id"] or 0,
            item["operation_id"] or "",
        ),
        reverse=True,
    )
    total = (transaction_total or 0) + (operation_total or 0)
    return {
        "items": items[offset : offset + limit],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/tron/legacy-unresolved")
async def list_legacy_tron_withdrawals(
    session: AsyncSession = Depends(get_session),
) -> dict:
    rows = await session.scalars(
        select(Transaction)
        .join(SupportedNetwork, SupportedNetwork.id == Transaction.network_id)
        .where(
            SupportedNetwork.key == "tron_shasta",
            SupportedNetwork.network_family == "tron",
            Transaction.direction == TxDirection.WITHDRAWAL,
            Transaction.status.in_(
                [
                    TxStatus.CREATED,
                    TxStatus.PENDING,
                    TxStatus.SIGNED,
                    TxStatus.BROADCASTED,
                    TxStatus.CONFIRMING,
                ]
            ),
            Transaction.tx_hash.is_not(None),
            Transaction.tx_expiration_ms.is_(None),
        )
        .order_by(Transaction.created_at, Transaction.id)
        .limit(100)
    )
    transactions = list(rows)
    return {
        "transactions": [
            {
                "id": tx.id,
                "tx_hash": tx.tx_hash,
                "status": tx.status.value,
                "amount": str(tx.amount),
                "asset": tx.asset_symbol,
                "from_address": tx.from_address,
                "to_address": tx.to_address,
                "created_at": tx.created_at.isoformat() if tx.created_at else None,
            }
            for tx in transactions
        ]
    }


@router.post("/tron/legacy-unresolved/{transaction_id}/mark-failed")
async def mark_legacy_tron_withdrawal_failed(
    transaction_id: int,
) -> dict:
    raise HTTPException(
        status_code=503,
        detail=(
            "Manual legacy TRON reconciliation is disabled pending "
            "verified dual-operator approval."
        ),
    )
