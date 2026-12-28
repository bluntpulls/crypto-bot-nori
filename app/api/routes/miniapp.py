"""Telegram Mini App initData validation + wallet payload."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.dependencies.auth import validate_telegram_init_data
from app.blockchain.services.registry import AdapterRegistry
from app.core import financial_execution
from app.core.config import Settings, get_settings
from app.core.redis import get_redis
from app.core.tron_mainnet import (
    TRON_MAINNET_NETWORK_KEY,
    TRON_MAINNET_TRX_DECIMALS,
    TRON_MAINNET_USDT_CONTRACT,
    TRON_MAINNET_USDT_DECIMALS,
)
from app.database.enums import AssetKind, CheckStatus, LedgerKind, TxStatus, UserStatus
from app.database.models import (
    Deposit,
    EthereumWithdrawalExecution,
    FinancialAccount,
    FinancialJournal,
    FinancialOperation,
    FinancialPosting,
    LedgerEntry,
    MiniAppOperation,
    PaymentCheck,
    PaymentCheckClaim,
    SupportedNetwork,
    SupportedToken,
    Transaction,
    TransferQuote,
    TronDepositObservation,
    TronWithdrawalIntent,
    User,
    Wallet,
    WalletAddress,
)
from app.database.repositories import NetworkRepository, UserRepository
from app.database.session import SessionLocal
from app.services.balance_service import BalanceService
from app.services.check_service import payment_check_claim_status
from app.services.financial_history import (
    deposit_display_status,
    reviewed_withdrawal_display_status,
    tron_withdrawal_display_status,
)
from app.services.miniapp_operation_service import (
    MiniAppOperationConflict,
    MiniAppOperationService,
)
from app.services.price_service import PriceService
from app.services.telegram_access_service import get_approved_telegram_user
from app.services.wallet_service import WalletService

router = APIRouter(tags=["miniapp"])
MINIAPP_DIR = Path(__file__).resolve().parents[2] / "miniapp"


class MiniAppTransferIn(BaseModel):
    wallet_id: int = Field(gt=0)
    amount: Decimal = Field(gt=0)
    symbol: str = Field(min_length=1, max_length=32)
    network_key: str = Field(min_length=1, max_length=32)
    idempotency_key: str = Field(min_length=1, max_length=128)
    username: str | None = Field(default=None, max_length=64)
    to_address: str | None = Field(default=None, max_length=128)

    @field_validator("idempotency_key")
    @classmethod
    def require_nonempty_idempotency_key(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Idempotency key cannot be empty")
        return value

    @model_validator(mode="after")
    def require_one_recipient(self) -> MiniAppTransferIn:
        username = (self.username or "").strip().lstrip("@").lower()
        address = (self.to_address or "").strip()
        if bool(username) == bool(address):
            raise ValueError("Provide exactly one username or wallet address")
        self.username = username or None
        self.to_address = address or None
        return self


def _validate_init_data(init_data: str, bot_token: str) -> dict:
    settings = get_settings()
    return validate_telegram_init_data(
        init_data,
        bot_token,
        settings.telegram_init_data_max_age_seconds,
    )


async def _require_approved_user(
    session: AsyncSession,
    init_data: str,
    settings: Settings,
) -> User:
    user_data = _validate_init_data(
        init_data,
        settings.bot_token.get_secret_value(),
    )
    user = await get_approved_telegram_user(
        session,
        int(user_data["id"]),
        settings.admin_id_set,
    )
    if user is None:
        raise HTTPException(403, "Telegram account access is not approved.")
    return user


async def _operation_response(
    session: AsyncSession,
    operation: MiniAppOperation,
) -> dict:
    fee = str(operation.platform_fee_amount or Decimal("0"))
    fee_usd = str(operation.platform_fee_usd or Decimal("0"))
    if operation.operation_type == "ledger_transfer":
        return {
            "ok": True,
            "mode": "telegram",
            "status": operation.status,
            "ref": operation.ledger_ref,
            "fee": fee,
            "fee_usd": fee_usd,
        }

    if operation.transaction_id is None:
        raise RuntimeError("Withdrawal operation has no persisted transaction")
    tx = await session.get(Transaction, operation.transaction_id)
    if tx is None:
        raise RuntimeError("Withdrawal operation transaction is missing")
    return {
        "ok": (
            operation.status != "failed"
            and tx.status not in {TxStatus.FAILED, TxStatus.CANCELLED}
        ),
        "mode": "wallet",
        "status": (
            "pending"
            if operation.status == "pending"
            else tx.status.value
        ),
        "tx_hash": tx.tx_hash,
        "ref": operation.idempotency_key,
        "fee": fee,
        "fee_usd": fee_usd,
    }


@router.get("/miniapp/api/wallet")
async def miniapp_wallet(x_telegram_init_data: str | None = Header(default=None)) -> dict:
    settings = get_settings()
    async with SessionLocal() as session:
        user = await _require_approved_user(
            session,
            x_telegram_init_data or "",
            settings,
        )
        telegram_id = user.telegram_id
        adapters = AdapterRegistry(settings)
        wallet_service = WalletService(session, settings, adapters)
        wallet = await wallet_service.get_selected_wallet(user.id)
        if wallet is None:
            has_wallets = bool(await wallet_service.list_wallets(user.id))
            wallet_message = (
                "Выберите кошелёк в Telegram, затем обновите Mini App."
                if has_wallets
                else "Создайте кошелёк в Telegram, затем обновите Mini App."
            )
            return {
                "user": {
                    "id": telegram_id,
                    "username": user.username,
                },
                "wallet_id": None,
                "wallet_name": None,
                "wallet_status": "selection_required",
                "wallet_message": wallet_message,
                "bot_username": (settings.bot_username or "").lstrip("@") or None,
                "address": "",
                "sol_address": "",
                "addresses": {},
                "asset_networks": {},
                "tron_deposit_enabled": False,
                "tron_deposits": [],
                "total_usd": "0",
                "onchain_total_usd": "0",
                "accounting_total_usd": "0",
                "balances": [],
                "accounting_balances": [],
            }
        wallet = await session.scalar(
            select(Wallet)
            .where(Wallet.id == wallet.id)
            .options(selectinload(Wallet.addresses))
        )
        assert wallet is not None
        redis = await get_redis()
        prices = PriceService(settings, redis)
        catalog = await NetworkRepository(session).list_active(settings.is_testnet)
        balance_service = BalanceService(session, settings, adapters, prices, redis)
        balances = await balance_service.get_wallet_balances(wallet)
        onchain_total = sum(
            (line.usd or Decimal("0") for line in balances),
            Decimal("0"),
        )
        accounting_balances, accounting_total = (
            await balance_service.get_wallet_accounting_balances(
                wallet.id,
                catalog=catalog,
            )
        )
        # Opening Mini App completes CryptoBot-style account setup
        from app.services.prefs_service import PrefsService

        prefs = PrefsService(redis)
        await prefs.set_flag(telegram_id, "onboarded", True)
        networks = {n.id: n for n in catalog}
        addresses: dict[str, str] = {}
        evm = ""
        sol = ""
        for item in wallet.addresses:
            net = networks.get(item.network_id)
            key = net.key if net else ("solana" if not item.address.startswith("0x") else "evm")
            addresses[key] = item.address
            if item.address.startswith("0x"):
                evm = item.address
            else:
                sol = item.address
        if wallet.network_id is None and evm:
            for net in catalog:
                if net.network_family == "evm" and net.key not in addresses:
                    addresses[net.key] = evm

        # A scoped wallet is only available for its persisted asset/network pair.
        asset_networks: dict[str, list[dict[str, str]]] = {}
        wallet_network = networks.get(wallet.network_id) if wallet.network_id else None
        if wallet.network_id is None:
            route_networks = [net for net in catalog if net.key in addresses]
        elif wallet_network is None:
            route_networks = []
        else:
            route_networks = [wallet_network]
        for net in route_networks:
            for token in net.tokens:
                if not token.is_active:
                    continue
                if (
                    wallet.network_id is not None
                    and token.id != wallet.asset_token_id
                ):
                    continue
                if token.kind != AssetKind.NATIVE and not token.contract_address:
                    continue
                sym = (token.symbol or "").upper()
                if not sym:
                    continue
                bucket = asset_networks.setdefault(sym, [])
                if any(x["network_key"] == net.key for x in bucket):
                    continue
                bucket.append({"network_key": net.key, "network": net.name})
        for _, nets in asset_networks.items():
            nets.sort(key=lambda n: (0 if n["network_key"] == "solana" else 1, n["network"]))

        tron_deposits = []
        mainnet = await session.scalar(
            select(SupportedNetwork).where(
                SupportedNetwork.key == TRON_MAINNET_NETWORK_KEY
            )
        )
        if mainnet is not None:
            observations = await session.execute(
                select(TronDepositObservation, SupportedToken)
                .join(
                    WalletAddress,
                    WalletAddress.id == TronDepositObservation.wallet_address_id,
                )
                .join(
                    SupportedToken,
                    SupportedToken.id == TronDepositObservation.token_id,
                )
                .where(
                    WalletAddress.wallet_id == wallet.id,
                    TronDepositObservation.network_id == mainnet.id,
                    or_(
                        and_(
                            SupportedToken.symbol == "USDT",
                            SupportedToken.kind == AssetKind.TRC20,
                            SupportedToken.contract_address
                            == TRON_MAINNET_USDT_CONTRACT,
                            SupportedToken.decimals == TRON_MAINNET_USDT_DECIMALS,
                        ),
                        and_(
                            SupportedToken.symbol == "TRX",
                            SupportedToken.kind == AssetKind.NATIVE,
                            SupportedToken.contract_address.is_(None),
                            SupportedToken.decimals == TRON_MAINNET_TRX_DECIMALS,
                        ),
                    ),
                )
                .order_by(TronDepositObservation.block_number.desc())
                .limit(50)
            )
            tron_deposits = [
                {
                    "tx_hash": observation.transaction_hash,
                    "event_index": observation.event_index,
                    "status": observation.state,
                    "confirmation_status": (
                        "confirmed"
                        if observation.confirmed_at is not None
                        else "pending"
                    ),
                    "crediting_status": (
                        "credited"
                        if observation.state == "CREDITED"
                        else "pending"
                        if observation.state in {"CONFIRMED", "CREDIT_PENDING"}
                        else "review_required"
                        if observation.state
                        in {"CREDIT_REVIEW_REQUIRED", "REORG_DETECTED", "MANUALLY_REVIEWED"}
                        else "rejected"
                        if observation.state == "CREDIT_REJECTED"
                        else "not_eligible"
                    ),
                    "amount": format(
                        Decimal(str(observation.amount_base_units)).scaleb(
                            -observation.token_decimals
                        ),
                        "f",
                    ),
                    "asset": token.symbol,
                    "network": (
                        "TRON Mainnet · TRC-20"
                        if token.kind == AssetKind.TRC20
                        else "TRON Mainnet"
                    ),
                    "block_number": observation.block_number,
                    "confirmations": observation.confirmations,
                    "created_at": observation.created_at.isoformat(),
                }
                for observation, token in observations
            ]

        return {
            "user": {
                "id": telegram_id,
                "username": user.username,
            },
            "wallet_id": wallet.id,
            "wallet_name": wallet.label,
            "bot_username": (settings.bot_username or "").lstrip("@") or None,
            "address": evm or (wallet.addresses[0].address if wallet.addresses else ""),
            "sol_address": sol,
            "addresses": addresses,
            "asset_networks": asset_networks,
            "tron_deposit_enabled": False,
            "tron_deposits": tron_deposits,
            "total_usd": str(accounting_total),
            "onchain_total_usd": str(onchain_total),
            "accounting_total_usd": str(accounting_total),
            "balances": [
                {
                    "symbol": line.symbol,
                    "network": line.network_name,
                    "network_key": line.network_key,
                    "amount": str(line.amount),
                    "usd": str(line.usd) if line.usd is not None else None,
                }
                for line in balances
            ],
            "accounting_balances": [
                {
                    "symbol": symbol,
                    "network": network_key,
                    "amount": str(amount),
                }
                for network_key, symbol, amount in accounting_balances
            ],
        }


@router.get("/miniapp/api/qr.png")
async def miniapp_qr_png(
    data: str = "",
    x_telegram_init_data: str | None = Header(default=None),
) -> Response:
    """Server-side QR — reliable inside Telegram WebView (no CDN needed)."""
    payload = (data or "").strip()
    if not payload or len(payload) > 256:
        raise HTTPException(400, "Invalid QR payload")
    settings = get_settings()
    async with SessionLocal() as session:
        await _require_approved_user(
            session,
            x_telegram_init_data or "",
            settings,
        )
    import io

    import qrcode

    qr = qrcode.QRCode(version=None, box_size=8, border=2)
    qr.add_data(payload)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#0a1a14", back_color="#ffffff")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return Response(
        content=buf.getvalue(),
        media_type="image/png",
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/miniapp/api/checks")
async def miniapp_checks(x_telegram_init_data: str | None = Header(default=None)) -> dict:
    settings = get_settings()
    async with SessionLocal() as session:
        user = await _require_approved_user(
            session,
            x_telegram_init_data or "",
            settings,
        )
        rows = list(
            await session.scalars(
                select(PaymentCheck)
                .where(PaymentCheck.creator_user_id == user.id)
                .order_by(PaymentCheck.id.desc())
                .limit(20)
            )
        )
        claim_rows = await session.execute(
            select(
                PaymentCheckClaim,
                FinancialOperation,
                TransferQuote,
                Transaction,
                SupportedToken,
            )
            .join(
                TransferQuote,
                TransferQuote.id == PaymentCheckClaim.quote_id,
            )
            .join(
                FinancialOperation,
                FinancialOperation.quote_id == TransferQuote.id,
            )
            .outerjoin(
                Transaction,
                Transaction.transfer_quote_id == TransferQuote.id,
            )
            .join(
                SupportedToken,
                SupportedToken.id == TransferQuote.asset_token_id,
            )
            .where(
                PaymentCheckClaim.payment_check_id.in_(
                    [check.id for check in rows]
                )
            )
            .order_by(PaymentCheckClaim.created_at.desc())
        )
        claims_by_check: dict[int, list[dict]] = {}
        for claim, operation, quote, transaction, token in claim_rows:
            claims_by_check.setdefault(claim.payment_check_id, []).append(
                {
                    "status": payment_check_claim_status(
                        operation,
                        transaction,
                        claim.terminal_reason,
                    ),
                    "created_at": (
                        claim.created_at.isoformat()
                        if claim.created_at is not None
                        else None
                    ),
                    "completed_at": (
                        claim.completed_at.isoformat()
                        if claim.completed_at is not None
                        else None
                    ),
                    "amount": str(quote.amount),
                    "symbol": token.symbol,
                }
            )
        items = []
        for c in rows:
            items.append(
                {
                    "code": c.code,
                    "amount": str(c.amount),
                    "symbol": c.asset_symbol,
                    "status": c.status.value,
                    "max_activations": int(c.max_activations or 1),
                    "activations_used": int(c.activations_used or 0),
                    "claims": claims_by_check.get(c.id, []),
                }
            )
        return {"checks": items}


@router.post("/miniapp/api/checks")
async def miniapp_create_check(
    body: dict,
    x_telegram_init_data: str | None = Header(default=None),
) -> dict:
    settings = get_settings()
    async with SessionLocal() as session:
        user = await _require_approved_user(
            session,
            x_telegram_init_data or "",
            settings,
        )
        try:
            amount = Decimal(str(body.get("amount", "0")))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise HTTPException(422, "amount must be a positive decimal") from exc
        if not amount.is_finite() or amount <= 0:
            raise HTTPException(422, "amount must be a positive decimal")
        symbol = str(body.get("symbol", "USDT")).upper()
        network_key = str(body.get("network_key", "solana")).lower()
        raw_wallet_id = body.get("wallet_id")
        try:
            if isinstance(raw_wallet_id, bool):
                raise ValueError
            wallet_id = int(raw_wallet_id)
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(422, "wallet_id is required") from exc
        if wallet_id <= 0:
            raise HTTPException(422, "wallet_id is required")
        adapters = AdapterRegistry(settings)
        wallets = WalletService(session, settings, adapters)
        wallet = await wallets.get_wallet(wallet_id, user.id)
        if wallet is None:
            raise HTTPException(404, "Wallet not found")
        redis = await get_redis()
        prices = PriceService(settings, redis)
        balances = BalanceService(session, settings, adapters, prices, redis)
        from app.services.check_service import CheckService
        from app.services.transaction_service import TransactionService

        txs = TransactionService(session, settings, adapters, prices)
        checks = CheckService(session, settings, wallets, balances, txs)
        try:
            check = await checks.create(
                user=user,
                wallet=wallet,
                network_key=network_key,
                symbol=symbol,
                amount=amount,
            )
        except LookupError as exc:
            raise HTTPException(409, str(exc)) from exc
        except financial_execution.FinancialExecutionDisabledError as exc:
            raise HTTPException(503, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        bot = (settings.bot_username or "bot").lstrip("@")
        return {
            "code": check.code,
            "amount": str(check.amount),
            "symbol": check.asset_symbol,
            "link": f"https://t.me/{bot}?start=check_{check.code}",
            "card_url": f"{_public_base(settings)}/check-card/{check.code}.png"
            if _public_base(settings)
            else None,
            "bot_username": bot,
        }


@router.get("/miniapp/api/history")
async def miniapp_history(x_telegram_init_data: str | None = Header(default=None)) -> dict:
    """On-chain txs + internal ledger for Mini App activity feed."""
    settings = get_settings()
    async with SessionLocal() as session:
        user = await _require_approved_user(
            session,
            x_telegram_init_data or "",
            settings,
        )
        from app.database.models import LedgerEntry
        from app.database.repositories import TransactionRepository

        txs = await TransactionRepository(session).list_for_user(user.id, limit=30)
        deposit_by_transaction: dict[int, Deposit] = {}
        execution_by_transaction: dict[int, EthereumWithdrawalExecution] = {}
        if txs:
            deposit_rows = await session.scalars(
                select(Deposit).where(
                    Deposit.transaction_id.in_([tx.id for tx in txs])
                )
            )
            deposit_by_transaction = {
                deposit.transaction_id: deposit for deposit in deposit_rows
            }
            execution_rows = await session.scalars(
                select(EthereumWithdrawalExecution).where(
                    EthereumWithdrawalExecution.transaction_id.in_(
                        [tx.id for tx in txs]
                    )
                )
            )
            execution_by_transaction = {
                execution.transaction_id: execution for execution in execution_rows
            }
        reviewed_withdrawals = await session.execute(
            select(
                FinancialOperation,
                TransferQuote,
                SupportedNetwork,
                SupportedToken,
                Transaction,
                Wallet,
                TronWithdrawalIntent,
            )
            .join(
                TransferQuote,
                TransferQuote.id == FinancialOperation.quote_id,
            )
            .join(
                SupportedNetwork,
                SupportedNetwork.id == TransferQuote.network_id,
            )
            .join(
                SupportedToken,
                SupportedToken.id == TransferQuote.asset_token_id,
            )
            .join(Wallet, Wallet.id == TransferQuote.wallet_id)
            .outerjoin(
                PaymentCheckClaim,
                PaymentCheckClaim.quote_id == TransferQuote.id,
            )
            .outerjoin(
                Transaction,
                Transaction.transfer_quote_id == TransferQuote.id,
            )
            .outerjoin(
                TronWithdrawalIntent,
                TronWithdrawalIntent.operation_id == FinancialOperation.id,
            )
            .where(
                TransferQuote.user_id == user.id,
                TransferQuote.operation_type == "withdrawal",
                TransferQuote.status == "confirmed",
                FinancialOperation.review_status.in_(
                    ("pending_review", "approved", "rejected", "legacy_confirmed")
                ),
                PaymentCheckClaim.id.is_(None),
            )
            .order_by(FinancialOperation.created_at.desc())
            .limit(30)
        )
        reviewed_withdrawal_metadata: dict[UUID, dict] = {}
        reviewed_withdrawal_items: list[dict] = []
        for (
            operation,
            quote,
            network,
            token,
            transaction,
            wallet,
            tron_intent,
        ) in reviewed_withdrawals:
            execution = (
                execution_by_transaction.get(transaction.id)
                if transaction is not None
                else None
            )
            status = reviewed_withdrawal_display_status(
                operation.review_status,
                operation.status,
                transaction.status if transaction is not None else None,
                execution.recovery_status if execution is not None else None,
            )
            tron_status = None
            if tron_intent is not None:
                tron_status = tron_withdrawal_display_status(tron_intent.status)
                if tron_status != "unknown":
                    status = tron_status
            fees = []
            if Decimal(str(getattr(quote, "platform_fee_usd", 0) or 0)) > 0:
                fees.append(
                    {
                        "type": "service",
                        "amount_usd": str(quote.platform_fee_usd),
                    }
                )
            if Decimal(str(getattr(quote, "estimated_network_fee_usd", 0) or 0)) > 0:
                fees.append(
                    {
                        "type": "network_estimate",
                        "amount_usd": str(quote.estimated_network_fee_usd),
                    }
                )
            if transaction is not None:
                reviewed_withdrawal_metadata[quote.id] = {
                    "status": status,
                    "fees": fees,
                    "wallet": f"{wallet.label} #{wallet.id}",
                    **(
                        {"withdrawal_status": tron_intent.status}
                        if tron_intent is not None
                        else {}
                    ),
                }
                continue
            reviewed_withdrawal_items.append(
                {
                    "kind": "reviewed_withdrawal",
                    "direction": "withdrawal",
                    "amount": str(quote.amount),
                    "symbol": token.symbol,
                    "network": network.name,
                    "status": status,
                    "ref": (
                        tron_intent.transaction_id
                        if tron_intent is not None and tron_intent.transaction_id
                        else str(quote.id)
                    ),
                    "transaction_id": None,
                    "operation_id": str(operation.id),
                    "quote_id": str(quote.id),
                    "wallet": f"{wallet.label} #{wallet.id}",
                    "fees": fees,
                    **(
                        {"withdrawal_status": tron_intent.status}
                        if tron_intent is not None
                        else {}
                    ),
                    "at": (
                        operation.created_at.isoformat()
                        if operation.created_at is not None
                        else None
                    ),
                }
            )
        ledger_rows = list(
            await session.scalars(
                select(LedgerEntry)
                .where(LedgerEntry.user_id == user.id)
                .order_by(LedgerEntry.id.desc())
                .limit(30)
            )
        )
        items: list[dict] = []
        for tx in txs:
            deposit = deposit_by_transaction.get(tx.id)
            execution = execution_by_transaction.get(tx.id)
            operation_data = (
                reviewed_withdrawal_metadata.get(tx.transfer_quote_id)
                if tx.transfer_quote_id is not None
                else None
            )
            status = (
                operation_data["status"]
                if operation_data is not None
                else deposit_display_status(
                    tx.status,
                    deposit.ledger_state if deposit is not None else None,
                )
                if tx.direction.value == "deposit"
                else tx.status.value
            )
            fees = []
            service_fee_usd = Decimal(str(getattr(tx, "service_fee_usd", 0) or 0))
            if service_fee_usd > 0:
                fees.append(
                    {"type": "service", "amount_usd": str(service_fee_usd)}
                )
            if tx.fee_amount is not None:
                fees.append(
                    {
                        "type": (
                            "network_actual"
                            if getattr(tx, "network_fee_is_actual", False)
                            else "network_estimate"
                        ),
                        "amount": str(tx.fee_amount),
                        "asset": getattr(
                            getattr(tx, "network", None),
                            "native_symbol",
                            None,
                        ),
                        "amount_usd": (
                            str(tx.network_fee_usd)
                            if getattr(tx, "network_fee_usd", None) is not None
                            else None
                        ),
                    }
                )
            if operation_data is not None:
                fees = operation_data["fees"]
            items.append(
                {
                    "kind": "chain",
                    "direction": tx.direction.value,
                    "amount": str(tx.amount),
                    "symbol": tx.asset_symbol,
                    "status": status,
                    "ref": tx.tx_hash,
                    "transaction_id": tx.id,
                    "quote_id": (
                        str(tx.transfer_quote_id)
                        if tx.transfer_quote_id is not None
                        else None
                    ),
                    "wallet": (
                        operation_data["wallet"]
                        if operation_data is not None
                        else (
                            f"{tx.wallet.label} #{tx.wallet.id}"
                            if getattr(tx, "wallet", None) is not None
                            else None
                        )
                    ),
                    "fees": fees,
                    **(
                        {"withdrawal_status": operation_data["withdrawal_status"]}
                        if operation_data is not None
                        and "withdrawal_status" in operation_data
                        else {}
                    ),
                    "deposit_ledger_state": (
                        deposit.ledger_state if deposit is not None else None
                    ),
                    "at": tx.created_at.isoformat() if tx.created_at else None,
                }
            )
        for row in ledger_rows:
            direction = "out" if Decimal(str(row.amount)) < 0 else "in"
            items.append(
                {
                    "kind": "ledger",
                    "direction": direction,
                    "amount": str(abs(Decimal(str(row.amount)))),
                    "symbol": row.asset_symbol,
                    "status": row.kind.value,
                    "ref": row.ref,
                    "at": row.created_at.isoformat() if row.created_at else None,
                }
            )
        claim_rows = await session.execute(
            select(
                PaymentCheckClaim,
                FinancialOperation,
                TransferQuote,
                SupportedNetwork,
                SupportedToken,
                Transaction,
            )
            .join(
                TransferQuote,
                TransferQuote.id == PaymentCheckClaim.quote_id,
            )
            .join(
                FinancialOperation,
                FinancialOperation.quote_id == TransferQuote.id,
            )
            .join(
                SupportedNetwork,
                SupportedNetwork.id == TransferQuote.network_id,
            )
            .join(
                SupportedToken,
                SupportedToken.id == TransferQuote.asset_token_id,
            )
            .outerjoin(
                Transaction,
                Transaction.transfer_quote_id == TransferQuote.id,
            )
            .where(PaymentCheckClaim.claimant_user_id == user.id)
            .order_by(PaymentCheckClaim.created_at.desc())
            .limit(30)
        )
        for claim, operation, quote, network, token, transaction in claim_rows:
            items.append(
                {
                    "kind": "check_claim",
                    "direction": "in",
                    "amount": str(quote.amount),
                    "symbol": token.symbol,
                    "network": network.name,
                    "status": payment_check_claim_status(
                        operation,
                        transaction,
                        claim.terminal_reason,
                    ),
                    "ref": (
                        transaction.tx_hash
                        if transaction is not None and transaction.tx_hash
                        else str(quote.id)
                    ),
                    "at": (
                        transaction.created_at.isoformat()
                        if transaction is not None
                        and transaction.created_at is not None
                        else claim.created_at.isoformat()
                        if claim.created_at is not None
                        else None
                    ),
                }
            )
        financial_rows = await session.execute(
                select(
                    FinancialJournal,
                    FinancialPosting,
                    TransferQuote,
                    SupportedNetwork,
                    SupportedToken,
                )
                .join(
                    FinancialPosting,
                    FinancialPosting.journal_id == FinancialJournal.id,
                )
                .join(
                    FinancialAccount,
                    FinancialAccount.id == FinancialPosting.account_id,
                )
                .join(Wallet, Wallet.id == FinancialAccount.wallet_id)
                .join(
                    FinancialOperation,
                    FinancialOperation.id == FinancialJournal.operation_id,
                )
                .join(
                    TransferQuote,
                    TransferQuote.id == FinancialOperation.quote_id,
                )
                .join(
                    SupportedNetwork,
                    SupportedNetwork.id == TransferQuote.network_id,
                )
                .join(
                    SupportedToken,
                    SupportedToken.id == TransferQuote.asset_token_id,
                )
                .where(
                    Wallet.user_id == user.id,
                    FinancialAccount.account_type == "customer_wallet",
                    FinancialJournal.journal_type == "internal_transfer",
                    FinancialJournal.status == "posted",
                )
                .order_by(FinancialJournal.posted_at.desc())
                .limit(30)
        )
        for journal, posting, quote, network, token in financial_rows:
            is_incoming = posting.side == "credit"
            counterparty = quote.user_id if is_incoming else quote.recipient_user_id
            items.append(
                {
                    "kind": "internal_transfer",
                    "direction": "in" if is_incoming else "out",
                    "amount": str(posting.amount),
                    "symbol": token.symbol,
                    "network": network.name,
                    "status": "completed",
                    "counterparty_user_id": counterparty,
                    "ref": str(quote.id),
                    "at": journal.posted_at.isoformat() if journal.posted_at else None,
                }
            )
        deposits = await session.execute(
            select(TronDepositObservation, SupportedToken, SupportedNetwork)
            .join(
                WalletAddress,
                WalletAddress.id == TronDepositObservation.wallet_address_id,
            )
            .join(Wallet, Wallet.id == WalletAddress.wallet_id)
            .join(SupportedToken, SupportedToken.id == TronDepositObservation.token_id)
            .join(
                SupportedNetwork,
                SupportedNetwork.id == TronDepositObservation.network_id,
            )
            .where(Wallet.user_id == user.id)
            .order_by(TronDepositObservation.created_at.desc())
            .limit(30)
        )
        for deposit, token, network in deposits:
            items.append(
                {
                    "kind": "tron_deposit",
                    "direction": "in",
                    "amount": format(
                        Decimal(str(deposit.amount_base_units)).scaleb(
                            -deposit.token_decimals
                        ),
                        "f",
                    ),
                    "symbol": token.symbol,
                    "network": network.name,
                    "status": deposit.state,
                    "confirmation_status": (
                        "confirmed" if deposit.confirmed_at is not None else "pending"
                    ),
                    "crediting_status": (
                        "credited"
                        if deposit.state == "CREDITED"
                        else "pending"
                        if deposit.state in {"CONFIRMED", "CREDIT_PENDING"}
                        else "review_required"
                        if deposit.state
                        in {"CREDIT_REVIEW_REQUIRED", "REORG_DETECTED", "MANUALLY_REVIEWED"}
                        else "rejected"
                        if deposit.state == "CREDIT_REJECTED"
                        else "not_eligible"
                    ),
                    "ref": deposit.transaction_hash,
                    "event_index": deposit.event_index,
                    "confirmations": deposit.confirmations,
                    "at": deposit.created_at.isoformat(),
                }
            )
        items.extend(reviewed_withdrawal_items)
        items.sort(key=lambda x: x.get("at") or "", reverse=True)
        return {"items": items[:40]}


@router.post("/miniapp/api/checks/{code}/cancel")
async def miniapp_cancel_check(
    code: str,
    x_telegram_init_data: str | None = Header(default=None),
) -> dict:
    settings = get_settings()
    async with SessionLocal() as session:
        user = await _require_approved_user(
            session,
            x_telegram_init_data or "",
            settings,
        )
        adapters = AdapterRegistry(settings)
        redis = await get_redis()
        prices = PriceService(settings, redis)
        wallets = WalletService(session, settings, adapters)
        balances = BalanceService(session, settings, adapters, prices, redis)
        from app.services.check_service import CheckService
        from app.services.transaction_service import TransactionService

        txs = TransactionService(session, settings, adapters, prices)
        checks = CheckService(session, settings, wallets, balances, txs)
        check = await session.scalar(
            select(PaymentCheck).where(PaymentCheck.code == code.upper().strip())
        )
        if check is None:
            raise HTTPException(404, "Чек не найден")
        try:
            await checks.cancel(check, user.id)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"ok": True, "code": code.upper()}


@router.post("/miniapp/api/transfer")
async def miniapp_transfer(
    body: MiniAppTransferIn,
    x_telegram_init_data: str | None = Header(default=None),
) -> dict:
    settings = get_settings()
    username = body.username
    amount = body.amount
    symbol = body.symbol.upper()
    network_key = body.network_key.lower()

    try:
        financial_execution.assert_financial_execution_allowed("Mini App transfer")
    except financial_execution.FinancialExecutionDisabledError as exc:
        raise HTTPException(503, str(exc)) from exc

    async with SessionLocal() as session:
        sender = await _require_approved_user(
            session,
            x_telegram_init_data or "",
            settings,
        )
        if sender.status != UserStatus.ACTIVE:
            raise HTTPException(403, "User account is not eligible for financial operations")
        if username:
            raise HTTPException(
                409,
                "Internal transfers require a saved quote and explicit confirmation",
            )

        adapters = AdapterRegistry(settings)
        wallets = WalletService(session, settings, adapters)
        wallet = await wallets.get_wallet(body.wallet_id, sender.id)
        if wallet is None:
            raise HTTPException(404, "Wallet not found")
        try:
            wallet = wallets.validate_financial_wallet(wallet, user_id=sender.id)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc

        networks = NetworkRepository(session)
        network = await networks.get_by_key(network_key)
        if (
            network is None
            or not network.is_active
            or network.is_testnet != settings.is_testnet
        ):
            raise HTTPException(400, "Unknown or inactive network")
        token = await networks.get_token(network.id, symbol)
        if token is None:
            raise HTTPException(400, "Unknown asset for this network")

        operation_type = "ledger_transfer" if username else "withdrawal"
        if operation_type == "withdrawal" and token.symbol.upper() != "USDT":
            raise HTTPException(
                400,
                "This non-USDT withdrawal requires a reviewed quote",
            )
        if operation_type == "withdrawal":
            raise HTTPException(
                409,
                "USDT withdrawals require a saved quote and admin review",
            )
        recipient = username
        internal_recipient: User | None = None
        checksum_address: str | None = None
        if username:
            internal_recipient = await UserRepository(session).get_by_username(username)
            if internal_recipient is None:
                raise HTTPException(404, "Recipient user was not found")
            recipient = f"user:{internal_recipient.id}"
        else:
            assert body.to_address is not None
            adapter = adapters.get(network.key, network.chain_id, network.native_symbol)
            try:
                checksum_address = adapter.validate_address(body.to_address)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            recipient = f"address:{checksum_address}"

        operation_fingerprint = MiniAppOperationService.fingerprint(
            user_id=sender.id,
            wallet_id=wallet.id,
            operation_type=operation_type,
            network_id=network.id,
            token_id=token.id,
            symbol=token.symbol.upper(),
            recipient=recipient,
            amount=format(amount.normalize(), "f"),
        )
        operation_service = MiniAppOperationService(session)
        try:
            operation, _ = await operation_service.reserve(
                idempotency_key=body.idempotency_key,
                user_id=sender.id,
                wallet_id=wallet.id,
                operation_type=operation_type,
                request_fingerprint=operation_fingerprint,
            )
        except MiniAppOperationConflict as exc:
            raise HTTPException(409, str(exc)) from exc

        if operation.status == "completed":
            return await _operation_response(session, operation)
        if operation.status == "failed":
            return await _operation_response(session, operation)

        already_broadcast = False
        if operation.transaction_id is not None:
            previous_tx = await session.get(Transaction, operation.transaction_id)
            if previous_tx is None:
                raise RuntimeError("Withdrawal operation transaction is missing")
            if previous_tx.status in {
                TxStatus.CREATED,
                TxStatus.PENDING,
                TxStatus.SIGNED,
            }:
                return await _operation_response(session, operation)
            if previous_tx.status in {TxStatus.FAILED, TxStatus.CANCELLED}:
                operation.status = "failed"
                await session.commit()
                raise HTTPException(409, "Withdrawal failed before completion; it was not resent")
            already_broadcast = True

        from app.services.check_service import CheckService
        from app.services.fee_service import FeeService
        from app.services.ledger_service import LedgerService
        from app.services.transaction_service import (
            BroadcastOutcomeUncertainError,
            TransactionService,
        )

        redis = await get_redis()
        prices = PriceService(settings, redis)
        balances_svc = BalanceService(session, settings, adapters, prices, redis)
        txs = TransactionService(session, settings, adapters, prices)
        checks = CheckService(session, settings, wallets, balances_svc, txs)
        fee_svc = FeeService(session, settings)

        if operation_type == "withdrawal" and operation.transaction_id is None:
            existing_tx = await txs.get_existing_withdrawal(
                idempotency_key=body.idempotency_key,
                user_id=sender.id,
                wallet=wallet,
                network_key=network_key,
                symbol=symbol,
                to_address=checksum_address or "",
                amount=amount,
            )
            if existing_tx is not None:
                operation.transaction_id = existing_tx.id
                if existing_tx.status in {
                    TxStatus.CREATED,
                    TxStatus.PENDING,
                    TxStatus.SIGNED,
                }:
                    await session.commit()
                    return await _operation_response(session, operation)
                if existing_tx.status in {TxStatus.FAILED, TxStatus.CANCELLED}:
                    operation.status = "failed"
                    await session.commit()
                    raise HTTPException(
                        409,
                        "Withdrawal failed before completion; it was not resent",
                    )
                already_broadcast = True
                await session.commit()

        if operation_type == "ledger_transfer" and operation.ledger_ref:
            debit = await session.scalar(
                select(LedgerEntry).where(
                    LedgerEntry.user_id == sender.id,
                    LedgerEntry.ref == operation.ledger_ref,
                    LedgerEntry.kind == LedgerKind.TRANSFER,
                )
            )
            if debit is not None:
                credit = await session.scalar(
                    select(LedgerEntry).where(
                        LedgerEntry.user_id == internal_recipient.id,
                        LedgerEntry.ref == operation.ledger_ref,
                        LedgerEntry.kind == LedgerKind.TRANSFER,
                    )
                )
                if (
                    credit is None
                    or debit.counterparty_user_id != internal_recipient.id
                    or credit.counterparty_user_id != sender.id
                    or Decimal(str(debit.amount)) != -amount
                    or Decimal(str(credit.amount)) != amount
                    or debit.network_id != network.id
                    or credit.network_id != network.id
                    or debit.asset_symbol != symbol
                    or credit.asset_symbol != symbol
                ):
                    raise RuntimeError("Persisted transfer does not match its operation identity")
                operation.status = "completed"
                await session.commit()
                return await _operation_response(session, operation)

        lines = await balances_svc.get_wallet_balances(wallet)
        on_chain = Decimal("0")
        for line in lines:
            if line.network_key == network_key and line.symbol == symbol:
                on_chain = line.amount
                break
        reserved = await checks.reserved_amount(sender.id, network.id, symbol)

        unit_price = None
        for line in lines:
            if line.network_key == network_key and line.symbol == symbol:
                if line.usd is not None and line.amount and Decimal(str(line.amount)) > 0:
                    unit_price = Decimal(str(line.usd)) / Decimal(str(line.amount))
                break

        if operation.platform_fee_amount is None:
            try:
                proposed_fee = fee_svc.fee_in_asset(
                    symbol=symbol,
                    unit_price_usd=unit_price,
                )
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            proposed_fee_usd = fee_svc.fee_usd
            proposed_collector = (
                await fee_svc.collector_user() if proposed_fee > 0 else None
            )
            if proposed_fee > 0 and proposed_collector is None:
                raise HTTPException(400, "Platform fee collector is not configured")
            proposed_ledger_ref = None
            if operation_type == "ledger_transfer":
                proposed_ledger_ref = (
                    "miniapp:"
                    + hashlib.sha256(body.idempotency_key.encode()).hexdigest()
                )
            operation = await operation_service.set_fee_quote(
                operation_id=operation.id,
                fee_amount=proposed_fee,
                fee_usd=proposed_fee_usd,
                fee_collector_user_id=(
                    proposed_collector.id if proposed_collector else None
                ),
                ledger_ref=proposed_ledger_ref,
            )

        fee_amt = Decimal(str(operation.platform_fee_amount or 0))
        fee_usd = Decimal(str(operation.platform_fee_usd or 0))
        collector = (
            await session.get(User, operation.fee_collector_user_id)
            if operation.fee_collector_user_id is not None
            else None
        )
        if fee_amt > 0 and collector is None:
            raise HTTPException(409, "Stored platform fee collector is unavailable")

        if operation_type == "ledger_transfer":
            assert internal_recipient is not None
            assert operation.ledger_ref is not None
            try:
                debit, _ = await LedgerService(session).transfer(
                    sender=sender,
                    recipient=internal_recipient,
                    network_key=network_key,
                    symbol=symbol,
                    amount=amount,
                    on_chain_available=on_chain,
                    check_reserved=reserved,
                    platform_fee=fee_amt,
                    fee_collector=collector,
                    fee_usd=fee_usd,
                    idempotency_key=operation.ledger_ref,
                )
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            operation.status = "completed"
            await session.commit()
            return await _operation_response(session, operation)

        assert checksum_address is not None
        ledger_net = await LedgerService(session).net_balance(sender.id, network.id, symbol)
        free = on_chain + ledger_net - reserved
        if not already_broadcast and amount + fee_amt > free:
            raise HTTPException(
                400,
                f"Insufficient balance for amount + platform fee; available {free} {symbol}",
            )

        try:
            tx = await txs.create_and_broadcast(
                user_id=sender.id,
                wallet=wallet,
                network_key=network_key,
                symbol=symbol,
                to_address=checksum_address,
                amount=amount,
                idempotency_key=body.idempotency_key,
                block_other_pending_withdrawals=True,
            )
            if tx.status in {
                TxStatus.CREATED,
                TxStatus.PENDING,
                TxStatus.SIGNED,
            }:
                operation.transaction_id = tx.id
                operation.status = "pending"
                await session.commit()
                return await _operation_response(session, operation)
            if fee_amt > 0 and collector is not None:
                await fee_svc.collect(
                    payer=sender,
                    network_key=network_key,
                    symbol=symbol,
                    fee_amount=fee_amt,
                    fee_usd=fee_usd,
                    collector_override=collector,
                    transfer_ref=getattr(tx, "idempotency_key", None) or f"tx:{tx.id}",
                    on_chain_available=(
                        on_chain
                        if already_broadcast
                        else max(on_chain - amount, Decimal("0"))
                    ),
                    check_reserved=reserved,
                    already_debited=Decimal("0"),
                )
            operation.transaction_id = tx.id
            operation.status = (
                "pending"
                if tx.status in {
                    TxStatus.CREATED,
                    TxStatus.PENDING,
                    TxStatus.SIGNED,
                    TxStatus.BROADCASTED,
                    TxStatus.CONFIRMING,
                }
                else "failed"
                if tx.status in {TxStatus.FAILED, TxStatus.CANCELLED}
                else "completed"
            )
            await session.commit()
        except BroadcastOutcomeUncertainError as exc:
            tx = await txs.txs.get_by_idempotency(body.idempotency_key)
            if tx is None or tx.status != TxStatus.PENDING:
                raise RuntimeError(
                    "Uncertain withdrawal has no persisted pending transaction"
                ) from exc
            await txs.get_existing_withdrawal(
                idempotency_key=body.idempotency_key,
                user_id=sender.id,
                wallet=wallet,
                network_key=network_key,
                symbol=symbol,
                to_address=checksum_address,
                amount=amount,
            )
            operation.transaction_id = tx.id
            operation.status = "pending"
            await session.commit()
            return await _operation_response(session, operation)
        except ValueError as exc:
            tx = await txs.txs.get_by_idempotency(body.idempotency_key)
            if tx is not None:
                try:
                    tx = await txs.get_existing_withdrawal(
                        idempotency_key=body.idempotency_key,
                        user_id=sender.id,
                        wallet=wallet,
                        network_key=network_key,
                        symbol=symbol,
                        to_address=checksum_address,
                        amount=amount,
                    )
                except ValueError:
                    raise HTTPException(400, str(exc)) from exc
            if tx is not None and tx.status in {TxStatus.FAILED, TxStatus.CANCELLED}:
                operation.transaction_id = tx.id
                operation.status = "failed"
                await session.commit()
                return await _operation_response(session, operation)
            if tx is not None and tx.status in {TxStatus.CONFIRMING, TxStatus.CONFIRMED}:
                operation.transaction_id = tx.id
                operation.status = "pending"
                await session.commit()
                return await _operation_response(session, operation)
            raise HTTPException(400, str(exc)) from exc
        return await _operation_response(session, operation)


@router.get("/miniapp/api/fee")
async def miniapp_fee_info(
    symbol: str = "USDT",
    x_telegram_init_data: str | None = Header(default=None),
) -> dict:
    """Fee quote for Mini App send form."""
    settings = get_settings()
    async with SessionLocal() as session:
        await _require_approved_user(
            session,
            x_telegram_init_data or "",
            settings,
        )
    fee_usd = Decimal(str(settings.transfer_fee_usd or 0)).quantize(Decimal("0.01"))
    sym = (symbol or "USDT").upper()
    # Stablecoins: $1 fee == 1 token. Others shown as USD; exact amount computed on send.
    fee_amount = fee_usd if sym in {"USDT", "USDC", "USD"} else fee_usd
    return {
        "fee_usd": str(fee_usd),
        "fee_amount": str(fee_amount),
        "symbol": sym if sym in {"USDT", "USDC", "USD"} else "USD",
        "enabled": fee_usd > 0 and bool(settings.fee_collector_id),
    }


@router.get("/miniapp")
@router.get("/miniapp/")
async def miniapp_index() -> FileResponse:
    return FileResponse(
        MINIAPP_DIR / "index.html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


def _public_base(settings) -> str:
    raw = (settings.miniapp_url or "").rstrip("/")
    if raw.endswith("/miniapp"):
        return raw[: -len("/miniapp")]
    return raw


@router.get("/check-card/{code}.png")
async def check_card_image(code: str) -> Response:
    """Public PNG for Telegram previews + inline photo_url."""
    async with SessionLocal() as session:
        check = await session.scalar(
            select(PaymentCheck).where(PaymentCheck.code == code.upper().strip())
        )
        if check is None or check.status != CheckStatus.ACTIVE:
            raise HTTPException(404, "Check not found")
        from app.bot.render_async import check_card_png

        png = await check_card_png(
            amount=Decimal(str(check.amount)),
            symbol=check.asset_symbol,
        )
    return Response(content=png, media_type="image/png", headers={"Cache-Control": "public, max-age=300"})


@router.get("/check/{code}")
async def check_landing(code: str) -> HTMLResponse:
    """Share landing with OG image so Telegram shows the card preview."""
    settings = get_settings()
    async with SessionLocal() as session:
        check = await session.scalar(
            select(PaymentCheck).where(PaymentCheck.code == code.upper().strip())
        )
        if check is None or check.status != CheckStatus.ACTIVE:
            raise HTTPException(404, "Чек не найден или уже неактивен")
        amount = Decimal(str(check.amount))
        symbol = check.asset_symbol

    from app.bot.ui.texts import format_amount

    base = _public_base(settings) or "http://127.0.0.1:8000"
    img = f"{base}/check-card/{check.code}.png"
    bot = (settings.bot_username or "bot").lstrip("@")
    # Prefer configured bot username for deep links
    deep = f"https://t.me/{bot}?start=check_{check.code}"
    amt = format_amount(amount)
    title = f"Чек NoriX · {amt} {symbol}"
    desc = f"Открой и получи {amt} {symbol} в NoriX"
    html = f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width, initial-scale=1"/>
  <title>{title}</title>
  <meta property="og:title" content="{title}"/>
  <meta property="og:description" content="{desc}"/>
  <meta property="og:image" content="{img}"/>
  <meta property="og:image:width" content="1080"/>
  <meta property="og:image:height" content="640"/>
  <meta property="og:type" content="website"/>
  <meta name="twitter:card" content="summary_large_image"/>
  <meta name="twitter:image" content="{img}"/>
  <style>
    :root {{ color-scheme: dark; }}
    body {{
      margin: 0; min-height: 100vh; display: grid; place-items: center;
      font-family: "Outfit", system-ui, sans-serif;
      background: radial-gradient(ellipse at 50% 20%, #0d3a28, #050a08 70%);
      color: #f4f7f5; padding: 24px;
    }}
    .wrap {{ max-width: 420px; width: 100%; text-align: center; }}
    img {{ width: 100%; border-radius: 20px; box-shadow: 0 20px 60px rgba(0,255,136,.12); }}
    a.btn {{
      display: inline-block; margin-top: 22px; padding: 14px 28px;
      border-radius: 999px; background: #00ff88; color: #04140c;
      font-weight: 700; text-decoration: none; letter-spacing: .02em;
      box-shadow: 0 0 28px rgba(0,255,136,.35);
    }}
    p {{ opacity: .75; margin: 14px 0 0; }}
  </style>
</head>
<body>
  <div class="wrap">
    <img src="{img}" alt="{title}" width="1080" height="640"/>
    <p>{desc}</p>
    <a class="btn" href="{deep}">Получить в Telegram</a>
  </div>
  <script>setTimeout(function(){{ location.replace({json.dumps(deep)}); }}, 1200);</script>
</body>
</html>"""
    return HTMLResponse(html)


@router.get("/miniapp/{asset_path}")
async def miniapp_asset(asset_path: str) -> FileResponse:
    root = MINIAPP_DIR.resolve()
    target = (root / asset_path).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise HTTPException(404) from exc
    if "/" in asset_path or "\\" in asset_path:
        raise HTTPException(404)
    if not target.exists() or not target.is_file():
        raise HTTPException(404)
    return FileResponse(
        target,
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )
