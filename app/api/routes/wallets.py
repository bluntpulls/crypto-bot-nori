from __future__ import annotations

import hashlib
import json
import uuid
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.dependencies.auth import (
    reject_init_data_replay,
    require_telegram_user,
    settings_dep,
)
from app.blockchain.services.registry import AdapterRegistry
from app.core import financial_execution
from app.core.config import Settings, get_settings
from app.core.redis import get_redis
from app.database.enums import TxDirection
from app.database.models import (
    SupportedNetwork,
    SupportedToken,
    Transaction,
    TransferQuote,
    User,
    Wallet,
)
from app.database.repositories import NetworkRepository
from app.database.session import get_session
from app.services.balance_service import BalanceService
from app.services.financial_ledger_service import (
    FinancialLedgerConflict,
    FinancialLedgerService,
)
from app.services.price_service import PriceService
from app.services.transfer_quote_service import (
    TransferQuoteIntegrityError,
    TransferQuoteService,
    TransferQuoteUnavailable,
)
from app.services.ledger_status import canonical_ledger_status
from app.services.wallet_service import WalletService, available_wallet_routes

router = APIRouter()


class WithdrawalIn(BaseModel):
    wallet_id: int
    network_key: str
    symbol: str
    to_address: str
    amount: Decimal = Field(gt=0)
    idempotency_key: str


class TransferQuoteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    wallet_id: int = Field(gt=0)
    operation_type: Literal["withdrawal", "ledger_transfer"]
    network_key: str = Field(min_length=1, max_length=32)
    symbol: str = Field(min_length=1, max_length=32)
    amount: Decimal = Field(gt=0)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    recipient_address: str | None = Field(default=None, max_length=128)
    recipient_username: str | None = Field(default=None, max_length=64)

    @field_validator("network_key")
    @classmethod
    def normalize_network_key(cls, value: str) -> str:
        return value.strip().lower()

    @field_validator("symbol")
    @classmethod
    def normalize_symbol(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator("idempotency_key")
    @classmethod
    def normalize_idempotency_key(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("Idempotency key cannot be empty")
        return value

    @field_validator("recipient_address")
    @classmethod
    def normalize_address(cls, value: str | None) -> str | None:
        return value.strip() if value is not None else None

    @field_validator("recipient_username")
    @classmethod
    def normalize_username(cls, value: str | None) -> str | None:
        return value.strip().lstrip("@").lower() if value is not None else None

    @field_validator("amount")
    @classmethod
    def require_finite_amount(cls, value: Decimal) -> Decimal:
        if not value.is_finite():
            raise ValueError("Amount must be finite")
        return value

    @model_validator(mode="after")
    def require_operation_recipient(self) -> TransferQuoteIn:
        if self.operation_type == "withdrawal":
            if not self.recipient_address or self.recipient_username:
                raise ValueError("Withdrawal quotes require a recipient address only")
        elif not self.recipient_username or self.recipient_address:
            raise ValueError("Internal transfer quotes require a recipient username only")
        return self


class TransferQuoteConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idempotency_key: str = Field(min_length=1, max_length=128)
    pin: str | None = Field(default=None, min_length=4, max_length=4)

    @field_validator("idempotency_key")
    @classmethod
    def normalize_idempotency_key(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Idempotency key cannot be empty")
        return value

    @field_validator("pin")
    @classmethod
    def require_numeric_pin(cls, value: str | None) -> str | None:
        if value is not None and (not value.isascii() or not value.isdigit() or len(value) != 4):
            raise ValueError("Withdrawal PIN must contain four ASCII digits")
        return value


class TronWithdrawalConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirm: Literal[True]
    pin: str = Field(min_length=4, max_length=4)

    @field_validator("pin")
    @classmethod
    def require_numeric_pin(cls, value: str) -> str:
        if not value.isascii() or not value.isdigit():
            raise ValueError("Withdrawal PIN must contain four ASCII digits")
        return value


class TronWithdrawalCancelIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cancel: Literal[True]


class WalletCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, max_length=64)
    network_key: str = Field(min_length=1, max_length=32)
    asset_token_id: int = Field(gt=0)
    idempotency_key: str = Field(
        default_factory=lambda: str(uuid.uuid4()),
        min_length=1,
        max_length=128,
    )


class WalletRenameIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)


def _wallet_metadata(wallet: Wallet) -> dict:
    return {
        "id": wallet.id,
        "user_id": wallet.user_id,
        "name": wallet.label,
        "status": wallet.status,
        "wallet_type": wallet.wallet_type,
        "is_selected": wallet.is_selected,
        "mode": wallet.mode.value,
        "network_id": wallet.network_id,
        "asset_token_id": wallet.asset_token_id,
        "addresses": [
            {"network_id": address.network_id, "address": address.address}
            for address in wallet.addresses
        ],
    }


@router.get("/wallets")
async def list_wallets(
    session: AsyncSession = Depends(get_session),
    user: User = Depends(require_telegram_user),
    include_archived: bool = False,
) -> list[dict]:
    settings = get_settings()
    service = WalletService(session, settings, AdapterRegistry(settings))
    rows = await service.list_wallets(user.id, include_archived)
    return [_wallet_metadata(wallet) for wallet in rows]


@router.get("/wallet-options")
async def wallet_options(
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
    user: User = Depends(require_telegram_user),
) -> list[dict]:
    if not settings.is_testnet:
        return []
    networks = await NetworkRepository(session).list_active(True)
    routes = available_wallet_routes(
        networks,
        settings,
        AdapterRegistry(settings),
    )
    return [
        {
            "network_key": network.key,
            "network_name": network.name,
            "network_id": network.id,
            "asset_token_id": token.id,
            "symbol": token.symbol,
            "decimals": token.decimals,
        }
        for network, token in routes
    ]


@router.post("/wallets")
async def create_wallet(
    body: WalletCreateIn,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
    user: User = Depends(require_telegram_user),
) -> dict:
    service = WalletService(session, settings, AdapterRegistry(settings))
    try:
        wallet = await service.create_wallet(
            user,
            name=body.name,
            idempotency_key=body.idempotency_key,
            network_key=body.network_key,
            asset_token_id=body.asset_token_id,
            select_new=True,
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    wallet = await service.get_wallet(wallet.id, user.id)
    if wallet is None:
        raise HTTPException(500, "Created wallet could not be reloaded")
    return _wallet_metadata(wallet)


@router.get("/wallets/{wallet_id}")
async def get_wallet(
    wallet_id: int,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(require_telegram_user),
) -> dict:
    wallet = await session.scalar(
        select(Wallet)
        .where(Wallet.id == wallet_id, Wallet.user_id == user.id)
        .options(selectinload(Wallet.addresses))
    )
    if wallet is None:
        raise HTTPException(404, "Wallet not found")
    return _wallet_metadata(wallet)


@router.post("/wallets/{wallet_id}/provision/tron")
async def provision_tron_address(
    wallet_id: int,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
    user: User = Depends(require_telegram_user),
) -> dict:
    service = WalletService(session, settings, AdapterRegistry(settings))
    try:
        address = await service.provision_tron_address(wallet_id, user.id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(500, "TRON address provisioning failed") from exc
    return {"address": address}


@router.post("/wallets/{wallet_id}/select")
async def select_wallet(
    wallet_id: int,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
    user: User = Depends(require_telegram_user),
) -> dict:
    service = WalletService(session, settings, AdapterRegistry(settings))
    try:
        wallet = await service.select_wallet(wallet_id, user.id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return _wallet_metadata(wallet)


@router.patch("/wallets/{wallet_id}")
async def rename_wallet(
    wallet_id: int,
    body: WalletRenameIn,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
    user: User = Depends(require_telegram_user),
) -> dict:
    service = WalletService(session, settings, AdapterRegistry(settings))
    try:
        wallet = await service.rename_wallet(wallet_id, user.id, body.name)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return _wallet_metadata(wallet)


@router.post("/wallets/{wallet_id}/archive")
async def archive_wallet(
    wallet_id: int,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
    user: User = Depends(require_telegram_user),
) -> dict:
    service = WalletService(session, settings, AdapterRegistry(settings))
    try:
        wallet = await service.archive_wallet(wallet_id, user.id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    return _wallet_metadata(wallet)


@router.get("/wallets/{wallet_id}/balance")
async def wallet_balance(
    wallet_id: int,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
    user: User = Depends(require_telegram_user),
) -> dict:
    wallet = await session.scalar(
        select(Wallet)
        .where(Wallet.id == wallet_id, Wallet.user_id == user.id)
        .options(selectinload(Wallet.addresses))
    )
    if wallet is None:
        raise HTTPException(404, "Wallet not found")
    redis = await get_redis()
    adapters = AdapterRegistry(settings)
    prices = PriceService(settings, redis)
    service = BalanceService(session, settings, adapters, prices, redis)
    catalog = await NetworkRepository(session).list_active(settings.is_testnet)
    lines = await service.get_wallet_balances(wallet)
    accounting_balances, accounting_total = (
        await service.get_wallet_accounting_balances(wallet.id, catalog=catalog)
    )
    return {
        "wallet_id": wallet_id,
        "accounting_total_usd": str(accounting_total),
        "balances": [
            {
                "network": line.network_key,
                "symbol": line.symbol,
                "amount": str(line.amount),
                "usd": str(line.usd) if line.usd is not None else None,
            }
            for line in lines
        ],
        "accounting_balances": [
            {
                "network": network_key,
                "symbol": symbol,
                "amount": str(amount),
            }
            for network_key, symbol, amount in accounting_balances
        ],
    }


@router.get("/transactions")
async def list_transactions(
    session: AsyncSession = Depends(get_session),
    user: User = Depends(require_telegram_user),
    limit: int = 50,
) -> list[dict]:
    rows = list(
        await session.scalars(
            select(Transaction)
            .where(Transaction.user_id == user.id)
            .order_by(Transaction.id.desc())
            .limit(min(limit, 200))
        )
    )
    return [
        {
            "id": tx.id,
            "user_id": tx.user_id,
            "direction": tx.direction.value,
            "status": tx.status.value,
            "ledger_status": canonical_ledger_status(tx.status),
            "amount": str(tx.amount),
            "asset": tx.asset_symbol,
            "tx_hash": tx.tx_hash,
        }
        for tx in rows
    ]


@router.get("/transactions/{tx_id}")
async def get_transaction(
    tx_id: int,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(require_telegram_user),
) -> dict:
    tx = await session.scalar(
        select(Transaction).where(
            Transaction.id == tx_id,
            Transaction.user_id == user.id,
        )
    )
    if tx is None:
        raise HTTPException(404, "Not found")
    return {
        "id": tx.id,
        "status": tx.status.value,
        "ledger_status": canonical_ledger_status(tx.status),
        "direction": tx.direction.value,
        "amount": str(tx.amount),
        "asset": tx.asset_symbol,
        "tx_hash": tx.tx_hash,
        "error": tx.error_message,
    }


@router.post("/transfer-quotes", status_code=status.HTTP_201_CREATED)
async def create_transfer_quote(
    body: TransferQuoteIn,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
    user: User = Depends(require_telegram_user),
) -> dict:
    prices = PriceService(settings, await get_redis())
    service = TransferQuoteService(
        session,
        settings,
        AdapterRegistry(settings),
        prices,
    )
    try:
        quote = await service.create_quote(
            user=user,
            wallet_id=body.wallet_id,
            operation_type=body.operation_type,
            network_key=body.network_key,
            symbol=body.symbol,
            amount=body.amount,
            recipient_address=body.recipient_address,
            recipient_username=body.recipient_username,
            idempotency_key=body.idempotency_key,
        )
        return await service.response(quote)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except TransferQuoteUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    except TransferQuoteIntegrityError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/transfer-quotes/{quote_id}")
async def get_transfer_quote(
    quote_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
    user: User = Depends(require_telegram_user),
) -> dict:
    service = TransferQuoteService(
        session,
        settings,
        AdapterRegistry(settings),
    )
    try:
        quote = await service.get_quote(quote_id=quote_id, user_id=user.id)
        return await service.response(quote)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except TransferQuoteIntegrityError as exc:
        raise HTTPException(500, "Stored quote failed integrity validation") from exc


@router.post("/transfer-quotes/{quote_id}/confirm")
async def confirm_transfer_quote(
    quote_id: uuid.UUID,
    body: TransferQuoteConfirmIn,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
    user: User = Depends(require_telegram_user),
) -> dict:
    quote = await session.scalar(
        select(TransferQuote).where(
            TransferQuote.id == quote_id,
            TransferQuote.user_id == user.id,
        )
    )
    if quote is None:
        raise HTTPException(404, "Transfer quote not found")
    if quote.operation_type == "withdrawal":
        network = await session.get(SupportedNetwork, quote.network_id)
        if network is not None and network.key == "tron_mainnet":
            from app.services.tron_withdrawal import TronWithdrawalIntentService
            from app.services.withdrawal_pin_service import (
                WithdrawalPinLocked,
                WithdrawalPinError,
                WithdrawalPinService,
            )

            if body.idempotency_key != quote.idempotency_key:
                raise HTTPException(409, "Withdrawal confirmation key does not match the quote")
            if not body.pin:
                raise HTTPException(403, "Withdrawal PIN is required")
            try:
                valid = await WithdrawalPinService(session).verify_pin(user, body.pin)
            except WithdrawalPinLocked as exc:
                raise HTTPException(423, str(exc)) from exc
            except WithdrawalPinError as exc:
                raise HTTPException(403, str(exc)) from exc
            if not valid:
                raise HTTPException(403, "Withdrawal PIN is incorrect")
            tron_service = TronWithdrawalIntentService(
                session,
                resource_max_age_seconds=settings.tron_withdrawal_resource_max_age_seconds,
            )
            try:
                await tron_service.prepare(quote_id=quote_id, user_id=user.id)
                intent = await tron_service.confirm(
                    quote_id=quote_id,
                    user_id=user.id,
                )
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from exc
            except FinancialLedgerConflict as exc:
                raise HTTPException(409, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            quote_payload = await TransferQuoteService(
                session,
                settings,
                AdapterRegistry(settings),
            ).response(quote)
            return {
                "quote_id": str(quote_id),
                "intent_id": str(intent.id),
                "status": "pending_review",
                "review_status": "pending_review",
                "operation_status": "reserved",
                "execution_status": "pending_review",
                "withdrawal_status": intent.status,
                "transaction_id": intent.transaction_id,
                "quote": quote_payload,
                "transaction": None,
            }
        from app.services.reviewed_withdrawal_service import ReviewedWithdrawalService

        service = ReviewedWithdrawalService(
            session,
            settings,
            AdapterRegistry(settings),
            PriceService(settings, await get_redis()),
        )
        try:
            operation, confirmed_quote = await service.request_review(
                quote_id=quote_id,
                user_id=user.id,
                idempotency_key=body.idempotency_key,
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
        quote_payload = await TransferQuoteService(
            session,
            settings,
            AdapterRegistry(settings),
        ).response(confirmed_quote)
        return {
            "quote_id": str(quote_id),
            "status": operation.review_status,
            "review_status": operation.review_status,
            "operation_status": operation.status,
            "execution_status": quote_payload["execution_status"],
            "quote": quote_payload,
            "transaction": quote_payload["transaction"],
        }

    try:
        financial_execution.assert_financial_execution_allowed(
            "internal USDT transfer"
        )
    except financial_execution.FinancialExecutionDisabledError as exc:
        raise HTTPException(503, str(exc)) from exc

    try:
        result = await FinancialLedgerService(session).execute_internal_transfer(
            quote_id=quote_id,
            user_id=user.id,
            idempotency_key=body.idempotency_key,
            expected_is_testnet=settings.is_testnet,
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except FinancialLedgerConflict as exc:
        raise HTTPException(409, str(exc)) from exc

    if result.status == "failed":
        raise HTTPException(
            409,
            "Insufficient posted USDT balance for principal plus platform fee",
        )
    if result.status == "expired":
        raise HTTPException(409, "Transfer quote expired; create a new quote")
    if result.status != "completed":
        raise HTTPException(409, "Transfer is not in a completed state")
    return {
        "operation_id": str(result.operation_id),
        "quote_id": str(result.quote_id),
        "status": result.status,
        "recipient_user_id": result.recipient_user_id,
        "amount": format(result.amount, "f"),
        "asset": result.asset_symbol,
        "network": result.network_key,
        "platform_fee": format(result.fee_amount, "f"),
        "network_fee": "0",
    }


@router.post("/tron-withdrawal-quotes/{quote_id}/prepare", status_code=201)
async def prepare_tron_withdrawal_quote(
    quote_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
    user: User = Depends(require_telegram_user),
) -> dict:
    from app.services.tron_withdrawal import (
        TronWithdrawalError,
        TronWithdrawalIntentService,
    )

    service = TronWithdrawalIntentService(
        session,
        resource_max_age_seconds=settings.tron_withdrawal_resource_max_age_seconds,
    )
    try:
        intent = await service.prepare(quote_id=quote_id, user_id=user.id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except TronWithdrawalError as exc:
        raise HTTPException(409, str(exc)) from exc
    quote_service = TransferQuoteService(
        session,
        settings,
        AdapterRegistry(settings),
    )
    quote = await quote_service.get_quote(quote_id=quote_id, user_id=user.id)
    return {
        "intent_id": str(intent.id),
        "status": intent.status,
        "quote": await quote_service.response(quote),
        "execution_enabled": False,
    }


@router.get("/tron-withdrawal-quotes/{quote_id}")
async def get_tron_withdrawal_quote(
    quote_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
    user: User = Depends(require_telegram_user),
) -> dict:
    from app.services.tron_withdrawal import TronWithdrawalIntentService

    service = TronWithdrawalIntentService(
        session,
        resource_max_age_seconds=settings.tron_withdrawal_resource_max_age_seconds,
    )
    intent = await service.get_for_user(quote_id=quote_id, user_id=user.id)
    if intent is None:
        raise HTTPException(404, "Withdrawal quote not found")
    quote_service = TransferQuoteService(
        session,
        settings,
        AdapterRegistry(settings),
    )
    quote = await quote_service.get_quote(quote_id=quote_id, user_id=user.id)
    return {
        "intent_id": str(intent.id),
        "status": intent.status,
        "transaction_id": intent.transaction_id,
        "quote": await quote_service.response(quote),
        "execution_enabled": False,
    }


@router.post("/tron-withdrawal-quotes/{quote_id}/confirm")
async def confirm_tron_withdrawal_quote(
    quote_id: uuid.UUID,
    body: TronWithdrawalConfirmIn,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
    user: User = Depends(require_telegram_user),
) -> dict:
    if body.confirm is not True:
        raise HTTPException(422, "Explicit withdrawal confirmation is required")
    from app.services.withdrawal_pin_service import (
        WithdrawalPinLocked,
        WithdrawalPinError,
        WithdrawalPinService,
    )

    try:
        valid = await WithdrawalPinService(session).verify_pin(user, body.pin)
    except WithdrawalPinLocked as exc:
        raise HTTPException(423, str(exc)) from exc
    except WithdrawalPinError as exc:
        raise HTTPException(403, str(exc)) from exc
    if not valid:
        raise HTTPException(403, "Withdrawal PIN is incorrect")

    from app.services.tron_withdrawal import (
        TronWithdrawalError,
        TronWithdrawalIntentService,
        TronWithdrawalUnavailable,
    )

    service = TronWithdrawalIntentService(
        session,
        resource_max_age_seconds=settings.tron_withdrawal_resource_max_age_seconds,
    )
    try:
        intent = await service.confirm(quote_id=quote_id, user_id=user.id)
    except financial_execution.FinancialExecutionDisabledError as exc:
        raise HTTPException(503, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except TronWithdrawalUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    except FinancialLedgerConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except TronWithdrawalError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {
        "intent_id": str(intent.id),
        "status": intent.status,
        "transaction_id": intent.transaction_id,
    }


@router.post("/tron-withdrawal-quotes/{quote_id}/cancel")
async def cancel_tron_withdrawal_quote(
    quote_id: uuid.UUID,
    body: TronWithdrawalCancelIn,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
    user: User = Depends(require_telegram_user),
) -> dict:
    if body.cancel is not True:
        raise HTTPException(422, "Explicit withdrawal cancellation is required")
    from app.services.tron_withdrawal import (
        TronWithdrawalError,
        TronWithdrawalIntentService,
    )

    service = TronWithdrawalIntentService(
        session,
        resource_max_age_seconds=settings.tron_withdrawal_resource_max_age_seconds,
    )
    try:
        intent = await service.cancel(quote_id=quote_id, user_id=user.id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except TronWithdrawalError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {
        "intent_id": str(intent.id),
        "status": intent.status,
        "transaction_id": intent.transaction_id,
    }


@router.post("/withdrawals")
async def create_withdrawal(
    body: WithdrawalIn,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
    user: User = Depends(require_telegram_user),
    x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
) -> dict:
    wallet = await session.scalar(
        select(Wallet)
        .where(Wallet.id == body.wallet_id, Wallet.user_id == user.id)
        .options(selectinload(Wallet.addresses))
    )
    if wallet is None:
        raise HTTPException(404, "Wallet not found")
    try:
        WalletService(session, settings, AdapterRegistry(settings)).validate_financial_wallet(
            wallet,
            user_id=user.id,
        )
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    redis = await get_redis()
    fingerprint = hashlib.sha256(
        json.dumps(body.model_dump(mode="json"), sort_keys=True).encode()
    ).hexdigest()
    await reject_init_data_replay(
        x_telegram_init_data or "",
        redis,
        settings.telegram_init_data_max_age_seconds,
        request_fingerprint=fingerprint,
    )
    adapters = AdapterRegistry(settings)
    prices = PriceService(settings, redis)
    quote_service = TransferQuoteService(
        session,
        settings,
        adapters,
        prices,
    )
    try:
        quote = await quote_service.create_quote(
            user=user,
            wallet_id=wallet.id,
            operation_type="withdrawal",
            network_key=body.network_key,
            symbol=body.symbol,
            amount=body.amount,
            recipient_address=body.to_address,
            idempotency_key=body.idempotency_key,
        )
    except TransferQuoteUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    except TransferQuoteIntegrityError as exc:
        raise HTTPException(409, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except FinancialLedgerConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return await quote_service.response(quote)


@router.get("/withdrawals/{tx_id}")
async def get_withdrawal(
    tx_id: int,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(require_telegram_user),
) -> dict:
    tx = await session.scalar(
        select(Transaction).where(
            Transaction.id == tx_id,
            Transaction.user_id == user.id,
            Transaction.direction == TxDirection.WITHDRAWAL,
        )
    )
    if tx is None:
        raise HTTPException(404, "Not found")
    service_fee_token = (
        await session.get(SupportedToken, tx.service_fee_token_id)
        if tx.service_fee_token_id is not None
        else None
    )
    return {
        "id": tx.id,
        "status": tx.status.value,
        "ledger_status": canonical_ledger_status(tx.status),
        "tx_hash": tx.tx_hash,
        "network_fee": str(tx.fee_amount) if tx.fee_amount is not None else None,
        "network_fee_usd": (
            str(tx.network_fee_usd) if tx.network_fee_usd is not None else None
        ),
        "network_fee_is_actual": tx.network_fee_is_actual,
        "service_fee": {
            "amount": str(tx.service_fee_amount),
            "asset": (
                service_fee_token.symbol.upper()
                if service_fee_token is not None
                else None
            ),
            "usd": str(tx.service_fee_usd),
        },
    }


@router.post("/webhooks/{network}")
async def webhook_placeholder(network: str) -> dict:
    """Provider webhooks are unused; reject unauthenticated ingress."""
    del network
    raise HTTPException(status_code=404, detail="Webhook ingress is disabled")
