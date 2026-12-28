"""NoriX operator panel — searchable ops feed. Never returns key material."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import secrets
from decimal import Decimal
from pathlib import Path
from threading import Lock
from time import monotonic, time
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import String, cast, func, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from app.api.dependencies.auth import settings_dep, validate_telegram_init_data
from app.blockchain.services.registry import AdapterRegistry
from app.core import financial_execution
from app.core.config import Settings
from app.core.redis import get_redis
from app.database.enums import TxDirection, TxStatus
from app.database.models import (
    AuditLog,
    Deposit,
    EthereumWithdrawalExecution,
    FinancialOperation,
    LedgerEntry,
    OperationalAlert,
    PaymentCheck,
    PaymentCheckClaim,
    PaymentInvoice,
    SupportedNetwork,
    SupportedToken,
    TelegramUserAccess,
    Transaction,
    TransferQuote,
    TreasuryAccount,
    TreasuryCrossNetworkClearing,
    TreasuryCrossNetworkClearingEvent,
    TreasuryLiquidityPosition,
    TreasuryLiquidityReservation,
    TreasurySettlement,
    TreasurySettlementApproval,
    TreasurySettlementAuditEvent,
    TreasurySettlementIntent,
    TreasurySettlementItem,
    TreasuryTronPayoutAuditEvent,
    TreasuryTronPayoutExecution,
    TronDepositObservation,
    TronWithdrawalIntent,
    User,
    Wallet,
    WalletAddress,
)
from app.database.session import get_session
from app.services.check_service import payment_check_claim_status
from app.services.fee_policy_service import (
    MAX_SERVICE_FEE_PERCENT,
    MAX_SERVICE_FEE_USD,
    FeePolicyService,
    FeeRuleConflict,
)
from app.services.financial_history import (
    deposit_display_status,
    reviewed_withdrawal_display_status,
)
from app.services.financial_ledger_service import (
    FinancialLedgerConflict,
    FinancialLedgerService,
)
from app.services.price_service import PriceService
from app.services.reviewed_withdrawal_service import ReviewedWithdrawalService
from app.services.treasury_liquidity import (
    TreasuryLiquidityError,
    TreasuryLiquidityService,
)

router = APIRouter(tags=["panel"])
PANEL_DIR = Path(__file__).resolve().parents[2] / "admin_panel"
COOKIE = "norix_admin"
PANEL_SESSION_SECONDS = 60 * 60 * 8
LOCAL_LOGIN_WINDOW_SECONDS = 15 * 60
LOCAL_LOGIN_MAX_FAILURES = 5
_LOCAL_LOGIN_FAILURES: dict[str, list[float]] = {}
_LOCAL_LOGIN_LOCK = Lock()
_PANEL_SCHEMA_REVISION_ORDER = {
    "0041_treasury_cross_network_clearing": 41,
    "0045_telegram_user_access": 45,
    "0046_saved_recipients": 46,
    "0047_admin_fee_rules": 47,
    "0048_reviewed_withdrawals": 48,
    "0049_quote_key_reuse": 49,
    "0050_zero_fee_reviewed": 50,
    "0051_schema_drift_alignment": 51,
    "0052_fee_payout_policy_alignment": 52,
    "0053_scoped_wallet_creation": 53,
    "0054_hash_check_passwords": 54,
    "0055_bind_quote_wallet": 55,
    "0056_testnet_deposit_ledger": 56,
    "0057_testnet_deposit_guard": 57,
    "0058_solana_deposit_guard": 58,
    "0059_wallet_scan_bootstrap": 59,
    "0060_admin_withdrawal_review": 60,
    "0061_review_guard": 61,
    "0062_check_reviewed_claims": 62,
    "0063_ethereum_mainnet": 63,
    "0064_ethereum_withdrawal_recovery": 64,
    "0066_bsc_polygon_mainnet": 66,
    "0067_tron_native_deposits": 67,
    "0068_tron_withdrawal_rejection": 68,
}


class LoginBody(BaseModel):
    token: str


class PanelWithdrawalReviewBody(BaseModel):
    reason: str | None = Field(default=None, max_length=512)


class FeeRuleFields(BaseModel):
    percentage_rate: Decimal
    fixed_service_fee_usd: Decimal
    minimum_service_fee_usd: Decimal
    maximum_service_fee_usd: Decimal
    enabled: bool = True
    reason: str | None = Field(default=None, max_length=500)


class FeeRuleCreateBody(FeeRuleFields):
    network_id: int
    asset_token_id: int
    transaction_type: str


class FeeRuleDeactivateBody(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


def _money(value: object | None) -> str:
    if value is None:
        return ""
    text = format(Decimal(str(value)), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _base_units(value: int | None, decimals: int) -> str | None:
    if value is None:
        return None
    return _money(Decimal(value) / (Decimal(10) ** decimals))


def _iso(value: object | None) -> str | None:
    if value is None:
        return None
    return value.isoformat()  # type: ignore[union-attr]


def _enum(value: object | None) -> str:
    if value is None:
        return ""
    return str(getattr(value, "value", value))


def _user_label(user: User | None) -> str:
    if user is None:
        return "—"
    name = f"@{user.username}" if user.username else "без username"
    return f"{name} · {user.telegram_id}"


def _panel_admin_id(init_data: str, settings: Settings) -> int:
    user = validate_telegram_init_data(
        init_data,
        settings.bot_token.get_secret_value(),
        settings.telegram_init_data_max_age_seconds,
    )
    telegram_id = user.get("id")
    if type(telegram_id) is not int or telegram_id <= 0:
        raise HTTPException(401, "Некорректный администратор")
    if telegram_id not in settings.admin_id_set:
        raise HTTPException(403, "Доступ разрешён только администраторам")
    return telegram_id


def _panel_token_matches(candidate: str, expected: str) -> bool:
    return bool(
        candidate
        and expected
        and hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))
    )


async def _require_panel_schema(
    session: AsyncSession,
    required_revision: str,
) -> None:
    current_revision = await session.scalar(
        text("SELECT version_num FROM alembic_version")
    )
    current_rank = _PANEL_SCHEMA_REVISION_ORDER.get(str(current_revision), 0)
    required_rank = _PANEL_SCHEMA_REVISION_ORDER[required_revision]
    if current_rank < required_rank:
        raise HTTPException(
            status_code=503,
            detail=(
                f"Раздел требует миграцию {required_revision}; "
                f"текущая ревизия базы: {current_revision or 'неизвестна'}."
            ),
        )


async def _panel_session(
    request: Request,
    norix_admin: str | None = Cookie(default=None),
    settings: Settings = Depends(settings_dep),
) -> int:
    telegram_id = _panel_session_admin_id(
        norix_admin,
        settings.operator_panel_token,
    )
    if telegram_id is None:
        raise HTTPException(401, "Нужен вход в панель")
    if settings.deployment_environment == "development":
        _require_loopback_panel_request(
            request,
            require_origin=request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"},
        )
    if telegram_id not in settings.admin_id_set:
        raise HTTPException(403, "Доступ разрешён только администраторам")
    return telegram_id


def _require_loopback_panel_request(
    request: Request,
    *,
    require_origin: bool,
) -> None:
    host = request.headers.get("host", "")
    parsed_host = urlsplit(f"//{host}")
    client = request.client
    try:
        client_is_loopback = (
            client is not None and ipaddress.ip_address(client.host).is_loopback
        )
    except ValueError:
        client_is_loopback = False

    forwarded = (
        request.headers.get("x-forwarded-for")
        or request.headers.get("x-forwarded-host")
        or request.headers.get("x-real-ip")
        or request.headers.get("forwarded")
    )
    if (
        request.url.scheme != "http"
        or parsed_host.hostname not in {"127.0.0.1", "localhost", "::1"}
        or parsed_host.username is not None
        or parsed_host.password is not None
        or parsed_host.path
        or parsed_host.query
        or parsed_host.fragment
        or not client_is_loopback
        or forwarded
    ):
        raise HTTPException(403, "Локальный доступ разрешён только с этого компьютера")

    if require_origin:
        origin = request.headers.get("origin", "")
        if origin.casefold() != f"http://{host}".casefold():
            raise HTTPException(403, "Недопустимый источник запроса")


def _record_local_login_attempt(client_host: str, *, succeeded: bool) -> None:
    now = monotonic()
    with _LOCAL_LOGIN_LOCK:
        recent = [
            attempt
            for attempt in _LOCAL_LOGIN_FAILURES.get(client_host, [])
            if now - attempt < LOCAL_LOGIN_WINDOW_SECONDS
        ]
        if len(recent) >= LOCAL_LOGIN_MAX_FAILURES:
            _LOCAL_LOGIN_FAILURES[client_host] = recent
            raise HTTPException(429, "Слишком много попыток входа")
        if succeeded:
            _LOCAL_LOGIN_FAILURES.pop(client_host, None)
            return
        recent.append(now)
        _LOCAL_LOGIN_FAILURES[client_host] = recent


def _panel_login_response(settings: Settings, telegram_id: int) -> JSONResponse:
    response = JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})
    response.set_cookie(
        COOKIE,
        _panel_session_value(settings.operator_panel_token, telegram_id),
        httponly=True,
        secure=settings.deployment_environment == "production",
        samesite="strict",
        max_age=PANEL_SESSION_SECONDS,
        path="/panel",
    )
    return response


def _panel_session_value(
    secret: str,
    telegram_id: int,
    *,
    now: int | None = None,
) -> str:
    issued_at = int(time()) if now is None else now
    expires_at = issued_at + PANEL_SESSION_SECONDS
    nonce = secrets.token_urlsafe(24)
    payload = f"{expires_at}.{telegram_id}.{nonce}"
    signature = hmac.new(
        secret.encode(),
        payload.encode(),
        hashlib.sha256,
    ).hexdigest()
    return f"{payload}.{signature}"


def _panel_session_admin_id(
    value: str | None,
    secret: str,
    *,
    now: int | None = None,
) -> int | None:
    if not value or not secret:
        return None
    try:
        expires_text, admin_text, nonce, signature = value.split(".", 3)
        expires_at = int(expires_text)
        telegram_id = int(admin_text)
    except (ValueError, TypeError):
        return None
    current_time = int(time()) if now is None else now
    if (
        not nonce
        or telegram_id <= 0
        or expires_at <= current_time
        or expires_at > current_time + PANEL_SESSION_SECONDS + 60
    ):
        return None
    payload = f"{expires_at}.{telegram_id}.{nonce}"
    expected = hmac.new(
        secret.encode(),
        payload.encode(),
        hashlib.sha256,
    ).hexdigest()
    return telegram_id if hmac.compare_digest(signature, expected) else None


def _like_blob(*parts: object | None) -> str:
    return " ".join(str(p) for p in parts if p not in (None, ""))


@router.get("/panel")
@router.get("/panel/")
async def panel_index() -> FileResponse:
    return FileResponse(
        PANEL_DIR / "index.html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@router.get("/panel/{asset_path}")
async def panel_asset(asset_path: str) -> FileResponse:
    if (
        asset_path.startswith("api")
        or "/" in asset_path
        or "\\" in asset_path
        or Path(asset_path).name != asset_path
    ):
        raise HTTPException(404)
    target = (PANEL_DIR / asset_path).resolve()
    root = PANEL_DIR.resolve()
    if target.parent != root or not target.is_file():
        raise HTTPException(404)
    return FileResponse(
        target,
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@router.post("/panel/api/login")
async def panel_login(
    body: LoginBody,
    x_telegram_init_data: str | None = Header(
        default=None,
        alias="X-Telegram-Init-Data",
    ),
    settings: Settings = Depends(settings_dep),
) -> JSONResponse:
    token = body.token.strip()
    if (
        not _panel_token_matches(token, settings.operator_panel_token)
    ):
        raise HTTPException(401, "Неверный ключ")
    telegram_id = _panel_admin_id(x_telegram_init_data or "", settings)
    return _panel_login_response(settings, telegram_id)


@router.post("/panel/api/login-local")
async def panel_login_local(
    body: LoginBody,
    request: Request,
    settings: Settings = Depends(settings_dep),
) -> JSONResponse:
    _require_loopback_panel_request(request, require_origin=True)
    if (
        settings.deployment_environment != "development"
        or settings.network_mode != "testnet"
    ):
        raise HTTPException(404, "Локальный вход отключён")
    if len(settings.admin_id_set) != 1:
        raise HTTPException(503, "Локальный вход требует ровно одного администратора")
    if len(settings.operator_panel_token) < 32:
        raise HTTPException(503, "Ключ локального входа не настроен безопасно")

    client_host = request.client.host if request.client else ""
    token = body.token.strip()
    succeeded = _panel_token_matches(token, settings.operator_panel_token)
    _record_local_login_attempt(client_host, succeeded=succeeded)
    if not succeeded:
        raise HTTPException(401, "Неверный ключ")

    admin_id = next(iter(settings.admin_id_set))
    return _panel_login_response(settings, admin_id)


@router.post("/panel/api/logout")
async def panel_logout() -> JSONResponse:
    res = JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})
    res.delete_cookie(COOKIE, path="/panel", samesite="strict")
    return res


@router.get("/panel/api/me")
async def panel_me(admin_telegram_id: int = Depends(_panel_session)) -> dict:
    return {"ok": True, "admin_telegram_id": admin_telegram_id}


@router.post("/panel/api/withdrawals/{quote_id}/approve")
async def panel_approve_withdrawal(
    quote_id: UUID,
    body: PanelWithdrawalReviewBody,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
    admin_telegram_id: int = Depends(_panel_session),
) -> dict:
    try:
        result = await ReviewedWithdrawalService(
            session,
            settings,
            AdapterRegistry(settings),
            PriceService(settings, await get_redis()),
        ).approve(
            quote_id=quote_id,
            actor=f"operator:{admin_telegram_id}",
            idempotency_key=f"panel:{quote_id}:approved",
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
    if isinstance(result, TronWithdrawalIntent):
        return {
            "quote_id": str(quote_id),
            "review_status": "approved",
            "withdrawal_status": result.status,
            "transaction_id": result.transaction_id,
            "execution_enabled": financial_execution.FINANCIAL_EXECUTION_ENABLED,
        }
    return {
        "quote_id": str(quote_id),
        "review_status": "approved",
        "transaction": {
            "id": result.id,
            "status": result.status.value,
            "tx_hash": result.tx_hash,
        },
    }


@router.post("/panel/api/withdrawals/{quote_id}/reject")
async def panel_reject_withdrawal(
    quote_id: UUID,
    body: PanelWithdrawalReviewBody,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
    admin_telegram_id: int = Depends(_panel_session),
) -> dict:
    try:
        operation = await ReviewedWithdrawalService(
            session,
            settings,
            AdapterRegistry(settings),
            PriceService(settings, await get_redis()),
        ).reject(
            quote_id=quote_id,
            actor=f"operator:{admin_telegram_id}",
            idempotency_key=f"panel:{quote_id}:rejected",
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


@router.get("/panel/api/status")
async def panel_status(
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
    admin_telegram_id: int = Depends(_panel_session),
) -> dict:
    pending_transactions = 0
    failed_transactions = 0
    backfill_addresses = 0
    try:
        database_ready = await session.scalar(select(1)) == 1
        pending_transactions = await session.scalar(
            select(func.count())
            .select_from(Transaction)
            .where(
                Transaction.status.in_((
                    TxStatus.CREATED,
                    TxStatus.PENDING,
                    TxStatus.SIGNED,
                    TxStatus.BROADCASTED,
                    TxStatus.CONFIRMING,
                ))
            )
        )
        failed_transactions = await session.scalar(
            select(func.count())
            .select_from(Transaction)
            .where(Transaction.status == TxStatus.FAILED)
        )
        backfill_addresses = await session.scalar(
            select(func.count())
            .select_from(WalletAddress)
            .where(
                WalletAddress.deposit_scan_state.in_((
                    "pending_bootstrap",
                    "bootstrapping",
                    "backfill_required",
                ))
            )
        )
    except SQLAlchemyError as exc:
        from app.core.logging import get_logger

        get_logger(__name__).error(
            "norix_panel_database_health_failed",
            error_type=type(exc).__name__,
        )
        database_ready = False
    return {
        "admin_telegram_id": admin_telegram_id,
        "database": "connected" if database_ready else "unavailable",
        "network_mode": settings.network_mode,
        "tron_shasta_usdt": (
            "configured"
            if settings.tron_shasta_usdt_contract
            else "unavailable - contract not configured"
        ),
        "pending_transactions": pending_transactions or 0,
        "failed_transactions": failed_transactions or 0,
        "backfill_addresses": backfill_addresses or 0,
        "adapter_status": {
            "evm": "configured for testnet RPCs",
            "solana": "configured for approved devnet RPC",
            "tron_shasta": (
                "configured"
                if settings.tron_shasta_usdt_contract
                else "USDT unavailable - contract not configured"
            ),
            "tron_mainnet": "disabled",
        },
        "financial_execution": (
            "enabled"
            if financial_execution.FINANCIAL_EXECUTION_ENABLED
            else "disabled by application policy"
        ),
        "mainnet_broadcast": "disabled",
        "rpc_connectivity": "not probed",
    }


@router.get("/panel/api/treasury")
async def panel_treasury(
    session: AsyncSession = Depends(get_session),
    _: int = Depends(_panel_session),
) -> dict:
    await _require_panel_schema(session, "0041_treasury_cross_network_clearing")

    account_rows = (
        await session.execute(
            select(
                TreasuryAccount,
                SupportedNetwork.key,
                SupportedToken.symbol,
                SupportedToken.decimals,
                TreasuryLiquidityPosition,
            )
            .join(SupportedNetwork, SupportedNetwork.id == TreasuryAccount.network_id)
            .join(SupportedToken, SupportedToken.id == TreasuryAccount.asset_token_id)
            .outerjoin(
                TreasuryLiquidityPosition,
                TreasuryLiquidityPosition.treasury_account_id == TreasuryAccount.id,
            )
            .order_by(TreasuryAccount.created_at.desc(), TreasuryAccount.id)
        )
    ).all()
    reserved_rows = (
        await session.execute(
            select(
                TreasuryLiquidityReservation.treasury_account_id,
                TreasuryLiquidityReservation.amount_base_units,
            ).where(TreasuryLiquidityReservation.status == "reserved")
        )
    ).all()
    reserved_by_account: dict[object, int] = {}
    for account_id, amount_base_units in reserved_rows:
        reserved_by_account[account_id] = (
            reserved_by_account.get(account_id, 0) + int(amount_base_units)
        )

    liquidity_service = TreasuryLiquidityService(session)
    accounts = []
    for account, network_key, symbol, decimals, position in account_rows:
        verified_amount = None
        reserved_amount = _base_units(
            reserved_by_account.get(account.id, 0),
            decimals,
        )
        available_amount = None
        availability = "unavailable"
        unavailable_reason = (
            "No verified liquidity position is recorded."
            if position is None
            else "Liquidity is not available for this account state."
        )
        if position is not None and account.status == "active":
            try:
                available_base_units = await liquidity_service.available_base_units(
                    treasury_account_id=account.id,
                    lock=False,
                )
            except TreasuryLiquidityError:
                unavailable_reason = (
                    "Verified liquidity evidence is stale or inconsistent; "
                    "availability cannot be confirmed."
                )
            else:
                verified_amount = _base_units(
                    position.verified_balance_base_units,
                    decimals,
                )
                available_amount = _base_units(available_base_units, decimals)
                availability = "verified"
                unavailable_reason = None
        accounts.append(
            {
                "id": str(account.id),
                "network": network_key,
                "asset": symbol.upper(),
                "address": account.address,
                "status": account.status,
                "verified_balance": verified_amount,
                "reserved_amount": reserved_amount,
                "available_amount": available_amount,
                "availability": availability,
                "unavailable_reason": unavailable_reason,
                "observed_block_number": (
                    position.observed_block_number if position is not None else None
                ),
                "evidence_hash": position.evidence_hash if position is not None else None,
                "requires_refresh": (
                    position.requires_refresh if position is not None else True
                ),
                "verified_at": _iso(position.verified_at) if position is not None else None,
            }
        )

    intent_rows = (
        await session.execute(
            select(
                TreasurySettlementIntent,
                SupportedNetwork.key,
                SupportedToken.symbol,
                SupportedToken.decimals,
            )
            .join(SupportedNetwork, SupportedNetwork.id == TreasurySettlementIntent.network_id)
            .join(SupportedToken, SupportedToken.id == TreasurySettlementIntent.asset_token_id)
            .order_by(
                TreasurySettlementIntent.created_at.desc(),
                TreasurySettlementIntent.id,
            )
            .limit(100)
        )
    ).all()
    intent_ids = [intent.id for intent, *_ in intent_rows]
    approval_rows = (
        (
            await session.execute(
                select(TreasurySettlementApproval)
                .where(TreasurySettlementApproval.intent_id.in_(intent_ids))
                .order_by(
                    TreasurySettlementApproval.approved_at.desc(),
                    TreasurySettlementApproval.id,
                )
            )
        ).scalars().all()
        if intent_ids
        else []
    )
    approvals_by_intent: dict[object, list[dict]] = {}
    for approval in approval_rows:
        approvals_by_intent.setdefault(approval.intent_id, []).append(
            {
                "actor": approval.actor_identity,
                "status": approval.status,
                "approved_at": _iso(approval.approved_at),
                "approval_expires_at": _iso(approval.approval_expires_at),
                "revoked_at": _iso(approval.revoked_at),
            }
        )
    intent_event_rows = (
        (
            await session.execute(
                select(TreasurySettlementAuditEvent)
                .where(TreasurySettlementAuditEvent.intent_id.in_(intent_ids))
                .order_by(
                    TreasurySettlementAuditEvent.created_at.desc(),
                    TreasurySettlementAuditEvent.id,
                )
                .limit(200)
            )
        ).scalars().all()
        if intent_ids
        else []
    )
    intents = [
        {
            "id": str(intent.id),
            "network": network_key,
            "asset": symbol.upper(),
            "amount": _base_units(intent.amount_base_units, decimals),
            "amount_base_units": str(intent.amount_base_units),
            "estimated_network_fee": None,
            "estimated_network_fee_reason": (
                "The stored estimate has no persisted fee-asset identity."
            ),
            "destination_address": intent.destination_address,
            "status": intent.status,
            "expires_at": _iso(intent.expires_at),
            "created_at": _iso(intent.created_at),
            "approvals": approvals_by_intent.get(intent.id, []),
        }
        for intent, network_key, symbol, decimals in intent_rows
    ]

    execution_rows = (
        await session.execute(
            select(TreasuryTronPayoutExecution)
            .order_by(
                TreasuryTronPayoutExecution.updated_at.desc(),
                TreasuryTronPayoutExecution.id,
            )
            .limit(100)
        )
    ).scalars().all()
    execution_ids = [execution.id for execution in execution_rows]
    payout_event_rows = (
        (
            await session.execute(
                select(TreasuryTronPayoutAuditEvent)
                .where(TreasuryTronPayoutAuditEvent.execution_id.in_(execution_ids))
                .order_by(
                    TreasuryTronPayoutAuditEvent.created_at.desc(),
                    TreasuryTronPayoutAuditEvent.id,
                )
                .limit(200)
            )
        ).scalars().all()
        if execution_ids
        else []
    )
    executions = [
        {
            "id": str(execution.id),
            "intent_id": (
                str(execution.treasury_intent_id)
                if execution.treasury_intent_id is not None
                else None
            ),
            "status": execution.status,
            "transaction_id": execution.transaction_id,
            "broadcast_status": execution.broadcast_status,
            "broadcast_attempt_count": execution.broadcast_attempt_count,
            "chain_confirmed_at": _iso(execution.chain_confirmed_at),
            "exchange_status_code": execution.bingx_status_code,
            "exchange_last_checked_at": _iso(execution.bingx_last_checked_at),
            "created_at": _iso(execution.created_at),
            "updated_at": _iso(execution.updated_at),
        }
        for execution in execution_rows
    ]

    settlement_rows = (
        await session.execute(
            select(
                TreasurySettlement,
                SupportedNetwork.key,
                SupportedToken.symbol,
            )
            .join(SupportedNetwork, SupportedNetwork.id == TreasurySettlement.network_id)
            .join(SupportedToken, SupportedToken.id == TreasurySettlement.asset_token_id)
            .order_by(
                TreasurySettlement.created_at.desc(),
                TreasurySettlement.id,
            )
            .limit(100)
        )
    ).all()
    settlement_ids = [settlement.id for settlement, *_ in settlement_rows]
    settlement_item_rows = (
        (
            await session.execute(
                select(TreasurySettlementItem)
                .where(TreasurySettlementItem.settlement_id.in_(settlement_ids))
                .order_by(
                    TreasurySettlementItem.created_at.desc(),
                    TreasurySettlementItem.id,
                )
            )
        ).scalars().all()
        if settlement_ids
        else []
    )
    items_by_settlement: dict[object, list[dict]] = {}
    for settlement_item in settlement_item_rows:
        items_by_settlement.setdefault(settlement_item.settlement_id, []).append(
            {
                "fee_assessment_id": settlement_item.fee_assessment_id,
                "amount": _money(settlement_item.amount),
                "created_at": _iso(settlement_item.created_at),
            }
        )
    settlements = [
        {
            "id": str(settlement.id),
            "treasury_account_id": str(settlement.treasury_account_id),
            "network": network_key,
            "asset": symbol.upper(),
            "expected_amount": _money(settlement.expected_amount),
            "expected_usd_amount": _money(settlement.expected_usd_amount),
            "status": settlement.status,
            "external_tx_hash": settlement.external_tx_hash,
            "reconciled_amount": _money(settlement.reconciled_amount),
            "reconciled_at": _iso(settlement.reconciled_at),
            "evidence_network_id": settlement.evidence_network_id,
            "evidence_asset_token_id": settlement.evidence_asset_token_id,
            "evidence_amount": _money(settlement.evidence_amount),
            "created_at": _iso(settlement.created_at),
            "items": items_by_settlement.get(settlement.id, []),
        }
        for settlement, network_key, symbol in settlement_rows
    ]

    clearing_rows = (
        await session.execute(
            select(TreasuryCrossNetworkClearing)
            .order_by(
                TreasuryCrossNetworkClearing.updated_at.desc(),
                TreasuryCrossNetworkClearing.id,
            )
            .limit(100)
        )
    ).scalars().all()
    clearing_ids = [clearing.id for clearing in clearing_rows]
    clearing_event_rows = (
        (
            await session.execute(
                select(TreasuryCrossNetworkClearingEvent)
                .where(TreasuryCrossNetworkClearingEvent.clearing_id.in_(clearing_ids))
                .order_by(
                    TreasuryCrossNetworkClearingEvent.created_at.desc(),
                    TreasuryCrossNetworkClearingEvent.id,
                )
                .limit(200)
            )
        ).scalars().all()
        if clearing_ids
        else []
    )
    clearings = [
        {
            "id": str(clearing.id),
            "source_fee_assessment_id": clearing.source_fee_assessment_id,
            "source_accrual_journal_id": clearing.source_accrual_journal_id,
            "destination_payout_id": clearing.destination_payout_id,
            "destination_intent_id": (
                str(clearing.destination_intent_id)
                if clearing.destination_intent_id is not None
                else None
            ),
            "destination_execution_id": (
                str(clearing.destination_execution_id)
                if clearing.destination_execution_id is not None
                else None
            ),
            "source_network_id": clearing.source_network_id,
            "source_asset_token_id": clearing.source_asset_token_id,
            "source_amount_base_units": str(clearing.source_amount_base_units),
            "destination_network_id": clearing.destination_network_id,
            "destination_asset_token_id": clearing.destination_asset_token_id,
            "destination_amount_base_units": str(
                clearing.destination_amount_base_units
            ),
            "status": clearing.reconciliation_status,
            "retry_count": clearing.retry_count,
            "last_error_code": clearing.last_error_code,
            "evidence_hash": clearing.last_evidence_hash,
            "reconciled_at": _iso(clearing.reconciled_at),
            "created_at": _iso(clearing.created_at),
            "updated_at": _iso(clearing.updated_at),
        }
        for clearing in clearing_rows
    ]

    return {
        "available": True,
        "balance_scope": "Verified TRON liquidity is available only for fresh Treasury positions.",
        "accounts": accounts,
        "intents": intents,
        "executions": executions,
        "settlements": settlements,
        "clearings": clearings,
        "audit": {
            "intent_events": [
                {
                    "intent_id": str(event.intent_id),
                    "event_type": event.event_type,
                    "actor": event.actor_identity,
                    "created_at": _iso(event.created_at),
                }
                for event in intent_event_rows
            ],
            "payout_events": [
                {
                    "execution_id": str(event.execution_id),
                    "from_state": event.from_state,
                    "to_state": event.to_state,
                    "event_type": event.event_type,
                    "actor": event.actor_identity,
                    "evidence_hash": event.evidence_hash,
                    "created_at": _iso(event.created_at),
                }
                for event in payout_event_rows
            ],
            "clearing_events": [
                {
                    "clearing_id": str(event.clearing_id),
                    "from_status": event.from_status,
                    "to_status": event.to_status,
                    "event_type": event.event_type,
                    "actor": event.actor_identity,
                    "evidence_hash": event.evidence_hash,
                    "created_at": _iso(event.created_at),
                }
                for event in clearing_event_rows
            ],
        },
        "read_only": True,
    }


@router.get("/panel/api/fees")
async def panel_fee_status(
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
    admin_telegram_id: int = Depends(_panel_session),
) -> dict:
    await _require_panel_schema(session, "0047_admin_fee_rules")
    from app.services.transfer_quote_service import PLATFORM_FEE_USDT

    service = FeePolicyService(session)
    return {
        "admin_telegram_id": admin_telegram_id,
        "editable": True,
        "limits": {
            "maximum_percentage_rate": str(MAX_SERVICE_FEE_PERCENT),
            "maximum_service_fee_usd": str(MAX_SERVICE_FEE_USD),
        },
        "compatible_routes": await service.list_compatible_routes(settings),
        "rules": await service.list_rules(),
        "audit_events": await service.list_audit_events(),
        "policies": [
            {
                "source": "Legacy USDT quote policy (unchanged)",
                "service_fee": f"{PLATFORM_FEE_USDT} USDT",
                "network_fee": "Estimated separately by the chain adapter",
            },
            {
                "source": "Legacy Mini App fee path (unchanged)",
                "service_fee_usd": str(settings.transfer_fee_usd),
                "network_fee": "Not modified by withdrawal fee rules",
            },
        ],
    }


@router.get("/panel/api/audit-logs")
async def panel_audit_logs(
    limit: int = Query(default=100, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
    admin_telegram_id: int = Depends(_panel_session),
) -> dict:
    events = list(
        await session.scalars(
            select(AuditLog)
            .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
            .limit(limit)
        )
    )
    return {
        "events": [
            {
                "id": event.id,
                "created_at": _iso(event.created_at),
                "user_id": event.user_id,
                "action": event.action,
                "details": event.details,
                "source": event.ip_or_source,
            }
            for event in events
        ]
    }


@router.post("/panel/api/fees", status_code=201)
async def create_panel_fee_rule(
    body: FeeRuleCreateBody,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
    admin_telegram_id: int = Depends(_panel_session),
) -> dict:
    await _require_panel_schema(session, "0047_admin_fee_rules")
    try:
        rule = await FeePolicyService(session).create_rule(
            settings=settings,
            network_id=body.network_id,
            asset_token_id=body.asset_token_id,
            transaction_type=body.transaction_type,
            percentage_rate=body.percentage_rate,
            fixed_service_fee_usd=body.fixed_service_fee_usd,
            minimum_service_fee_usd=body.minimum_service_fee_usd,
            maximum_service_fee_usd=body.maximum_service_fee_usd,
            enabled=body.enabled,
            admin_telegram_id=admin_telegram_id,
            reason=body.reason,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except FeeRuleConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "id": rule.id, "version": rule.version}


@router.put("/panel/api/fees/{rule_id}")
async def update_panel_fee_rule(
    rule_id: int,
    body: FeeRuleFields,
    session: AsyncSession = Depends(get_session),
    admin_telegram_id: int = Depends(_panel_session),
) -> dict:
    await _require_panel_schema(session, "0047_admin_fee_rules")
    try:
        rule = await FeePolicyService(session).update_rule(
            rule_id=rule_id,
            percentage_rate=body.percentage_rate,
            fixed_service_fee_usd=body.fixed_service_fee_usd,
            minimum_service_fee_usd=body.minimum_service_fee_usd,
            maximum_service_fee_usd=body.maximum_service_fee_usd,
            enabled=body.enabled,
            admin_telegram_id=admin_telegram_id,
            reason=body.reason,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if rule is None:
        raise HTTPException(404, "Fee rule not found")
    return {"ok": True, "id": rule.id, "version": rule.version}


@router.delete("/panel/api/fees/{rule_id}")
async def deactivate_panel_fee_rule(
    rule_id: int,
    body: FeeRuleDeactivateBody,
    session: AsyncSession = Depends(get_session),
    admin_telegram_id: int = Depends(_panel_session),
) -> dict:
    await _require_panel_schema(session, "0047_admin_fee_rules")
    rule = await FeePolicyService(session).deactivate_rule(
        rule_id=rule_id,
        admin_telegram_id=admin_telegram_id,
        reason=body.reason,
    )
    if rule is None:
        raise HTTPException(404, "Fee rule not found")
    return {"ok": True, "id": rule.id, "version": rule.version}


@router.get("/panel/api/feed")
async def panel_feed(
    q: str = "",
    kind: str = "all",
    limit: int = Query(default=80, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=5000),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
    _: int = Depends(_panel_session),
) -> dict:
    if kind not in {
        "all",
        "tx",
        "deposit",
        "withdrawal",
        "receipt",
        "ledger",
        "fee",
        "check",
        "invoice",
        "alerts",
        "people",
    }:
        raise HTTPException(422, "Unsupported panel feed kind")
    if kind != "people":
        await _require_panel_schema(session, "0056_testnet_deposit_ledger")
    needle = q.strip()
    pattern = f"%{needle}%"
    fetch_limit = offset + limit + 1
    items: list[dict[str, Any]] = []
    people: list[dict[str, Any]] = []

    users_stmt = select(User).order_by(User.last_activity.desc(), User.id.desc())
    if needle:
        wallet_user_ids = select(Wallet.user_id).join(
            WalletAddress,
            WalletAddress.wallet_id == Wallet.id,
        ).where(WalletAddress.address.ilike(pattern))
        users_stmt = select(User).where(
            or_(
                User.username.ilike(pattern),
                cast(User.telegram_id, String).ilike(pattern),
                cast(User.id, String) == needle,
                User.id.in_(wallet_user_ids),
            )
        ).limit(fetch_limit if kind == "people" else 40)
    elif kind != "people":
        users_stmt = users_stmt.limit(40)
    else:
        users_stmt = users_stmt.limit(fetch_limit)
    matched_users = list(await session.scalars(users_stmt))

    user_ids = [user.id for user in matched_users]
    access_stmt = select(TelegramUserAccess).order_by(
        TelegramUserAccess.requested_at.desc(),
        TelegramUserAccess.telegram_id.desc(),
    )
    if needle:
        access_stmt = access_stmt.where(
            or_(
                TelegramUserAccess.username.ilike(pattern),
                cast(TelegramUserAccess.telegram_id, String).ilike(pattern),
                TelegramUserAccess.telegram_id.in_(
                    [user.telegram_id for user in matched_users]
                ),
            )
        ).limit(fetch_limit if kind == "people" else 40)
    elif kind != "people":
        access_stmt = access_stmt.limit(40)
    else:
        access_stmt = access_stmt.limit(fetch_limit)
    access_rows = list(await session.scalars(access_stmt))
    access_by_telegram_id = {row.telegram_id: row.status for row in access_rows}
    people_by_telegram_id: dict[int, dict[str, Any]] = {}

    all_wallet_ids = set(await session.scalars(select(Wallet.id)))
    balances_by_wallet = (
        await FinancialLedgerService(session).wallet_account_balances_for_wallets(
            all_wallet_ids
        )
    )
    totals: dict[tuple[str, str], Decimal] = {}
    for wallet_balances in balances_by_wallet.values():
        for network_key, symbol, amount in wallet_balances:
            asset_key = (network_key, symbol)
            totals[asset_key] = totals.get(asset_key, Decimal("0")) + amount
    customer_balances = [
        {
            "network": network_key,
            "symbol": symbol,
            "amount": _money(amount),
        }
        for (network_key, symbol), amount in sorted(totals.items())
    ]

    if user_ids:
        wallets = list(
            await session.scalars(
                select(Wallet)
                .where(Wallet.user_id.in_(user_ids))
                .options(
                    selectinload(Wallet.addresses).selectinload(
                        WalletAddress.network
                    )
                )
                .order_by(Wallet.user_id, Wallet.id)
            )
        )
        wallets_by_user: dict[int, list[dict[str, Any]]] = {}
        for wallet in wallets:
            balances = balances_by_wallet.get(wallet.id, [])
            wallets_by_user.setdefault(wallet.user_id, []).append(
                {
                    "id": wallet.id,
                    "name": wallet.label,
                    "status": wallet.status,
                    "wallet_type": wallet.wallet_type,
                    "selected": wallet.is_selected,
                    "addresses": [
                        {
                            "network": address.network.key,
                            "address": address.address,
                        }
                        for address in wallet.addresses
                    ],
                    "balances": [
                        {
                            "network": network_key,
                            "symbol": symbol,
                            "amount": _money(amount),
                        }
                        for network_key, symbol, amount in balances
                    ],
                }
            )

        for user in matched_users:
            access_status = (
                "admin"
                if user.telegram_id in settings.admin_id_set
                else access_by_telegram_id.get(user.telegram_id, "unapproved")
            )
            people_by_telegram_id[user.telegram_id] = {
                "id": user.id,
                "telegram_id": user.telegram_id,
                "username": user.username,
                "status": _enum(user.status),
                "access_status": access_status,
                "label": _user_label(user),
                "last_activity": _iso(user.last_activity),
                "wallets": wallets_by_user.get(user.id, []),
            }

    for access in access_rows:
        if access.telegram_id in people_by_telegram_id:
            continue
        people_by_telegram_id[access.telegram_id] = {
            "id": None,
            "telegram_id": access.telegram_id,
            "username": access.username,
            "status": "not_registered",
            "access_status": (
                "admin"
                if access.telegram_id in settings.admin_id_set
                else access.status
            ),
            "label": (
                f"@{access.username}" if access.username else str(access.telegram_id)
            ),
            "last_activity": _iso(access.requested_at),
            "wallets": [],
        }
    people.extend(
        sorted(
            people_by_telegram_id.values(),
            key=lambda person: (
                person["last_activity"] or "",
                person["telegram_id"],
            ),
            reverse=True,
        )
    )
    people_has_more = len(people) > offset + limit
    if kind == "people":
        people = people[offset : offset + limit]

    transaction_direction = (
        TxDirection.DEPOSIT
        if kind == "deposit"
        else TxDirection.WITHDRAWAL
        if kind == "withdrawal"
        else None
    )
    want_tx = kind in {"all", "tx", "deposit", "withdrawal"}
    want_receipts = kind == "receipt"
    want_ledger = kind in {"all", "ledger", "fee"}
    want_check = kind in {"all", "check"}
    want_invoice = kind in {"all", "invoice"}

    if want_tx:
        items.extend(
            await _transactions(
                session,
                needle,
                pattern,
                fetch_limit,
                direction=transaction_direction,
            )
        )
    if want_receipts:
        items.extend(await _receipts(session, needle, pattern, fetch_limit))
    if kind in {"all", "deposit"}:
        items.extend(
            await _tron_deposit_observations(
                session,
                needle,
                pattern,
                fetch_limit,
            )
        )
    if kind in {"all", "withdrawal"}:
        items.extend(
            await _reviewed_withdrawal_items(
                session,
                needle,
                pattern,
                fetch_limit,
            )
        )
        items.extend(
            await _tron_withdrawal_intents(
                session,
                needle,
                pattern,
                fetch_limit,
            )
        )
    if kind in {"all", "alerts"}:
        items.extend(await _operational_alerts(session, needle, pattern, fetch_limit))
    if want_ledger:
        rows = await _ledger(session, needle, pattern, fetch_limit)
        if kind == "fee":
            rows = [row for row in rows if row.get("status") == "fee"]
        items.extend(rows)
    if want_check:
        items.extend(await _checks(session, needle, pattern, fetch_limit))
    if want_invoice:
        items.extend(await _invoices(session, needle, pattern, fetch_limit))

    items.sort(key=lambda row: row.get("when") or "", reverse=True)
    items_has_more = len(items) > offset + limit
    items = items[offset : offset + limit]

    return {
        "query": needle,
        "kind": kind,
        "pagination": {
            "offset": offset,
            "limit": limit,
            "has_more": items_has_more,
        },
        "people_pagination": {
            "offset": offset if kind == "people" else 0,
            "limit": limit,
            "has_more": people_has_more if kind == "people" else False,
        },
        "customer_balances": customer_balances,
        "stats": {
            "shown": len(items),
            "people": len(people),
            "onchain": sum(
                1 for row in items if row["kind"] in {"tx", "deposit", "withdrawal"}
            ),
            "ledger": sum(1 for row in items if row["kind"] == "ledger"),
            "checks": sum(1 for row in items if row["kind"] == "check"),
            "invoices": sum(1 for row in items if row["kind"] == "invoice"),
            "alerts": sum(1 for row in items if row["kind"] == "alert"),
        },
        "people": people if needle or kind == "people" else people[:8],
        "items": items,
    }


async def _transactions(
    session: AsyncSession,
    needle: str,
    pattern: str,
    limit: int,
    *,
    direction: TxDirection | None = None,
) -> list[dict]:
    service_fee_token = aliased(SupportedToken)
    network_fee_token = aliased(SupportedToken)
    stmt = (
        select(
            Transaction,
            User,
            SupportedNetwork,
            Deposit,
            Wallet,
            TransferQuote,
            FinancialOperation,
            service_fee_token,
            network_fee_token,
            EthereumWithdrawalExecution,
        )
        .join(User, User.id == Transaction.user_id)
        .join(SupportedNetwork, SupportedNetwork.id == Transaction.network_id)
        .join(Wallet, Wallet.id == Transaction.wallet_id)
        .outerjoin(Deposit, Deposit.transaction_id == Transaction.id)
        .outerjoin(TransferQuote, TransferQuote.id == Transaction.transfer_quote_id)
        .outerjoin(FinancialOperation, FinancialOperation.quote_id == TransferQuote.id)
        .outerjoin(
            network_fee_token,
            network_fee_token.id == TransferQuote.network_fee_token_id,
        )
        .outerjoin(
            service_fee_token,
            service_fee_token.id == Transaction.service_fee_token_id,
        )
        .outerjoin(
            EthereumWithdrawalExecution,
            EthereumWithdrawalExecution.transaction_id == Transaction.id,
        )
        .order_by(Transaction.created_at.desc())
        .limit(limit)
    )
    if direction is not None:
        stmt = stmt.where(Transaction.direction == direction)
    if needle:
        stmt = stmt.where(
            or_(
                Transaction.tx_hash.ilike(pattern),
                Transaction.from_address.ilike(pattern),
                Transaction.to_address.ilike(pattern),
                Transaction.asset_symbol.ilike(pattern),
                Transaction.error_message.ilike(pattern),
                Transaction.idempotency_key.ilike(pattern),
                EthereumWithdrawalExecution.signed_transaction_hash.ilike(pattern),
                EthereumWithdrawalExecution.replacement_tx_hash.ilike(pattern),
                EthereumWithdrawalExecution.recovery_status.ilike(pattern),
                Deposit.contract_address.ilike(pattern),
                Deposit.ledger_state.ilike(pattern),
                Deposit.credit_error_code.ilike(pattern),
                cast(Transaction.amount, String).ilike(pattern),
                cast(Transaction.id, String) == needle,
                cast(Transaction.direction, String).ilike(pattern),
                cast(Transaction.status, String).ilike(pattern),
                User.username.ilike(pattern),
                cast(User.telegram_id, String).ilike(pattern),
                Wallet.label.ilike(pattern),
                cast(Wallet.id, String) == needle,
                SupportedNetwork.key.ilike(pattern),
                SupportedNetwork.name.ilike(pattern),
                cast(TransferQuote.id, String) == needle,
                FinancialOperation.status.ilike(pattern),
                FinancialOperation.review_status.ilike(pattern),
            )
        )
    rows = (await session.execute(stmt)).all()
    out = []
    for (
        tx,
        user,
        network,
        deposit,
        wallet,
        quote,
        operation,
        service_fee_token,
        network_fee_token,
        execution,
    ) in rows:
        direction = _enum(tx.direction)
        transaction_status = _enum(tx.status)
        ledger_state = deposit.ledger_state if deposit else None
        if deposit is not None:
            status = deposit_display_status(tx.status, ledger_state)
        elif operation is not None and operation.operation_type == "withdrawal":
            status = reviewed_withdrawal_display_status(
                operation.review_status,
                operation.status,
                tx.status,
                execution.recovery_status if execution is not None else None,
            )
        else:
            status = transaction_status
        amount = _money(tx.amount)
        title = f"{'Ввод' if direction == 'deposit' else 'Вывод'} {amount} {tx.asset_symbol}"
        network_fee_label = (
            "Фактическая комиссия сети"
            if tx.network_fee_is_actual
            else "Оценка комиссии сети"
        )
        service_fee = (
            f"{_money(tx.service_fee_amount)} {service_fee_token.symbol.upper()} "
            f"(≈ ${_money(tx.service_fee_usd)})"
            if service_fee_token is not None
            and Decimal(str(tx.service_fee_amount)) > 0
            else "—"
        )
        network_fee = (
            f"{_money(tx.fee_amount)} {network.native_symbol}"
            if tx.fee_amount is not None
            else "—"
        )
        fields = [
            ("ID", tx.id),
            ("Котировка", tx.transfer_quote_id or "—"),
            ("Направление", direction),
            ("Статус", status),
            ("Статус транзакции", transaction_status),
            ("Статус операции", operation.status if operation else "—"),
            ("Статус проверки", operation.review_status if operation else "—"),
            ("Сумма", f"{amount} {tx.asset_symbol}"),
            ("Кошелёк", f"{wallet.label} #{wallet.id}"),
            ("Комиссия платформы", service_fee),
            (network_fee_label, network_fee),
            ("Сеть", f"{network.name} ({network.key})"),
            ("От", tx.from_address or "—"),
            ("Кому", tx.to_address or "—"),
            ("TX", tx.tx_hash or "—"),
            ("Блок", tx.block_number if tx.block_number is not None else "—"),
            ("Подтверждения", tx.confirmations),
            ("Ledger", ledger_state or "—"),
            (
                "Ошибка зачисления",
                deposit.credit_error_code if deposit and deposit.credit_error_code else "—",
            ),
            (
                "Контракт актива",
                deposit.contract_address if deposit and deposit.contract_address else "native / —",
            ),
            (
                "Зачислено",
                _iso(deposit.credited_at) if deposit and deposit.credited_at else "—",
            ),
            (
                "Отменено",
                _iso(deposit.reversed_at) if deposit and deposit.reversed_at else "—",
            ),
            ("Уведомлено", deposit.notified if deposit else "—"),
            ("Пользователь", _user_label(user)),
            ("Telegram ID", user.telegram_id),
            ("Ошибка", tx.error_message or "—"),
            ("Idempotency", tx.idempotency_key or "—"),
            ("Создано", _iso(tx.created_at)),
            ("Обновлено", _iso(tx.updated_at)),
            (
                "Explorer",
                f"{network.explorer_url.rstrip('/')}/tx/{tx.tx_hash}"
                if tx.tx_hash
                else "—",
            ),
        ]
        if quote is not None and quote.operation_type == "withdrawal":
            fields.extend(
                [
                    ("Зарезервированный principal", f"{_money(quote.amount)} {tx.asset_symbol}"),
                    (
                        "Максимальная комиссия сети",
                        (
                            f"{_money(quote.maximum_network_fee)} "
                            f"{network_fee_token.symbol.upper()}"
                            if quote.maximum_network_fee is not None
                            and network_fee_token is not None
                            else "—"
                        ),
                    ),
                    (
                        "Зарезервированная комиссия сервиса",
                        (
                            f"{_money(quote.platform_fee_amount)} "
                            f"{service_fee_token.symbol.upper()}"
                            if service_fee_token is not None
                            else "—"
                        ),
                    ),
                ]
            )
        if execution is not None:
            execution_prefix = (
                "Ethereum"
                if network.key in {"ethereum", "ethereum_mainnet"}
                else network.name
            )
            fields.extend(
                [
                    ("Статус исполнения EVM Mainnet", execution.recovery_status),
                    ("EVM Mainnet chain ID", execution.chain_id),
                    (
                        f"{execution_prefix} sender nonce",
                        execution.nonce if execution.nonce is not None else "—",
                    ),
                    (
                        f"{execution_prefix} signed hash",
                        execution.signed_transaction_hash or "—",
                    ),
                    (
                        f"{execution_prefix} broadcast state",
                        execution.broadcast_status or "not started",
                    ),
                    (
                        f"{execution_prefix} broadcast attempts",
                        execution.broadcast_attempt_count,
                    ),
                    (
                        f"{execution_prefix} broadcast attempted",
                        _iso(execution.broadcast_attempted_at)
                        if execution.broadcast_attempted_at
                        else "—",
                    ),
                    (
                        f"{execution_prefix} replacement hash",
                        execution.replacement_tx_hash or "—",
                    ),
                    (
                        f"{execution_prefix} recovery state",
                        execution.recovery_status,
                    ),
                    (
                        f"{execution_prefix} recovery details",
                        execution.recovery_error or "—",
                    ),
                ]
            )
        out.append(
            {
                "uid": f"tx:{tx.id}",
                "kind": "tx",
                "title": title,
                "subtitle": f"{_user_label(user)} · {network.name}",
                "amount": amount,
                "symbol": tx.asset_symbol,
                "status": status,
                "when": _iso(tx.created_at),
                "fields": fields,
            }
        )
    return [_pack(row) for row in out]


async def _reviewed_withdrawal_items(
    session: AsyncSession,
    needle: str,
    pattern: str,
    limit: int,
) -> list[dict]:
    fee_token = aliased(SupportedToken)
    network_fee_token = aliased(SupportedToken)
    stmt = (
        select(
            FinancialOperation,
            TransferQuote,
            User,
            Wallet,
            SupportedNetwork,
            SupportedToken,
            fee_token,
            network_fee_token,
        )
        .join(TransferQuote, TransferQuote.id == FinancialOperation.quote_id)
        .join(User, User.id == TransferQuote.user_id)
        .join(Wallet, Wallet.id == TransferQuote.wallet_id)
        .join(SupportedNetwork, SupportedNetwork.id == TransferQuote.network_id)
        .join(
            SupportedToken,
            SupportedToken.id == TransferQuote.asset_token_id,
        )
        .join(fee_token, fee_token.id == TransferQuote.fee_token_id)
        .outerjoin(
            network_fee_token,
            network_fee_token.id == TransferQuote.network_fee_token_id,
        )
        .outerjoin(
            Transaction,
            Transaction.transfer_quote_id == TransferQuote.id,
        )
        .outerjoin(
            PaymentCheckClaim,
            PaymentCheckClaim.quote_id == TransferQuote.id,
        )
        .outerjoin(
            TronWithdrawalIntent,
            TronWithdrawalIntent.quote_id == TransferQuote.id,
        )
        .where(
            TransferQuote.operation_type == "withdrawal",
            TransferQuote.status == "confirmed",
            FinancialOperation.review_status.in_(
                ("pending_review", "approved", "rejected", "legacy_confirmed")
            ),
            Transaction.id.is_(None),
            PaymentCheckClaim.id.is_(None),
            TronWithdrawalIntent.id.is_(None),
        )
        .order_by(FinancialOperation.created_at.desc())
        .limit(limit)
    )
    if needle:
        stmt = stmt.where(
            or_(
                cast(FinancialOperation.id, String) == needle,
                cast(TransferQuote.id, String) == needle,
                TransferQuote.recipient_address.ilike(pattern),
                TransferQuote.idempotency_key.ilike(pattern),
                cast(TransferQuote.amount, String).ilike(pattern),
                FinancialOperation.status.ilike(pattern),
                FinancialOperation.review_status.ilike(pattern),
                User.username.ilike(pattern),
                cast(User.telegram_id, String).ilike(pattern),
                Wallet.label.ilike(pattern),
                cast(Wallet.id, String) == needle,
                SupportedNetwork.key.ilike(pattern),
                SupportedNetwork.name.ilike(pattern),
                SupportedToken.symbol.ilike(pattern),
            )
        )
    rows = (await session.execute(stmt)).all()
    out = []
    for (
        operation,
        quote,
        user,
        wallet,
        network,
        token,
        platform_fee_token,
        network_cost_token,
    ) in rows:
        amount = _money(quote.amount)
        status = reviewed_withdrawal_display_status(
            operation.review_status,
            operation.status,
        )
        network_fee = (
            f"{_money(quote.estimated_network_fee)} "
            f"{network_cost_token.symbol.upper()}"
            if network_cost_token is not None
            else "—"
        )
        out.append(
            {
                "uid": f"operation:{operation.id}",
                "kind": "withdrawal",
                "title": f"Вывод {amount} {token.symbol.upper()}",
                "subtitle": f"{_user_label(user)} · {wallet.label} · {network.name}",
                "amount": amount,
                "symbol": token.symbol.upper(),
                "status": status,
                "when": _iso(operation.created_at),
                "fields": [
                    ("ID операции", operation.id),
                    ("ID котировки", quote.id),
                    ("Направление", "withdrawal"),
                    ("Пользователь", _user_label(user)),
                    ("Кошелёк", f"{wallet.label} #{wallet.id}"),
                    ("Сеть", f"{network.name} ({network.key})"),
                    ("Сумма", f"{amount} {token.symbol.upper()}"),
                    ("Зарезервированный principal", f"{amount} {token.symbol.upper()}"),
                    ("Статус проверки", operation.review_status),
                    ("Статус операции", operation.status),
                    (
                        "Комиссия платформы",
                        f"{_money(quote.platform_fee_amount)} "
                        f"{platform_fee_token.symbol.upper()} "
                        f"(≈ ${_money(quote.platform_fee_usd)})",
                    ),
                    (
                        "Оценка комиссии сети",
                        f"{network_fee} (≈ ${_money(quote.estimated_network_fee_usd)})",
                    ),
                    (
                        "Максимальная комиссия сети",
                        (
                            f"{_money(quote.maximum_network_fee)} "
                            f"{network_cost_token.symbol.upper()}"
                            if quote.maximum_network_fee is not None
                            and network_cost_token is not None
                            else "—"
                        ),
                    ),
                    ("Получатель", quote.recipient_address or "—"),
                    ("Создано", _iso(operation.created_at)),
                    ("Обновлено", _iso(operation.updated_at)),
                ],
            }
        )
    return [_pack(row) for row in out]


async def _receipts(
    session: AsyncSession,
    needle: str,
    pattern: str,
    limit: int,
) -> list[dict]:
    fee_token = aliased(SupportedToken)
    network_fee_token = aliased(SupportedToken)
    stmt = (
        select(
            TransferQuote,
            User,
            Wallet,
            SupportedNetwork,
            SupportedToken,
            fee_token,
            network_fee_token,
            Transaction,
            TronWithdrawalIntent,
            FinancialOperation,
            EthereumWithdrawalExecution,
        )
        .join(User, User.id == TransferQuote.user_id)
        .join(Wallet, Wallet.id == TransferQuote.wallet_id)
        .join(SupportedNetwork, SupportedNetwork.id == TransferQuote.network_id)
        .join(SupportedToken, SupportedToken.id == TransferQuote.asset_token_id)
        .join(fee_token, fee_token.id == TransferQuote.fee_token_id)
        .outerjoin(
            network_fee_token,
            network_fee_token.id == TransferQuote.network_fee_token_id,
        )
        .outerjoin(
            Transaction,
            (Transaction.idempotency_key == TransferQuote.idempotency_key)
            & (Transaction.user_id == TransferQuote.user_id)
            & (Transaction.wallet_id == TransferQuote.wallet_id)
            & (Transaction.network_id == TransferQuote.network_id),
        )
        .outerjoin(
            TronWithdrawalIntent,
            TronWithdrawalIntent.quote_id == TransferQuote.id,
        )
        .outerjoin(
            FinancialOperation,
            FinancialOperation.quote_id == TransferQuote.id,
        )
        .outerjoin(
            EthereumWithdrawalExecution,
            EthereumWithdrawalExecution.transaction_id == Transaction.id,
        )
        .order_by(TransferQuote.created_at.desc())
        .limit(limit)
    )
    if needle:
        wallet_ids = select(WalletAddress.wallet_id).where(
            WalletAddress.address.ilike(pattern)
        )
        stmt = stmt.where(
            or_(
                cast(TransferQuote.id, String) == needle,
                TransferQuote.recipient_address.ilike(pattern),
                TransferQuote.idempotency_key.ilike(pattern),
                Transaction.tx_hash.ilike(pattern),
                EthereumWithdrawalExecution.signed_transaction_hash.ilike(pattern),
                EthereumWithdrawalExecution.replacement_tx_hash.ilike(pattern),
                EthereumWithdrawalExecution.recovery_status.ilike(pattern),
                User.username.ilike(pattern),
                cast(User.telegram_id, String).ilike(pattern),
                Wallet.label.ilike(pattern),
                Wallet.id.in_(wallet_ids),
                SupportedNetwork.key.ilike(pattern),
                SupportedNetwork.name.ilike(pattern),
                SupportedToken.symbol.ilike(pattern),
            )
        )
    rows = (await session.execute(stmt)).all()
    out = []
    for (
        quote,
        user,
        wallet,
        network,
        token,
        platform_fee_token,
        network_cost_token,
        transaction,
        withdrawal_intent,
        operation,
        execution,
    ) in rows:
        amount = _money(quote.amount)
        service_fee = _money(quote.platform_fee_amount)
        estimated_network_fee = _money(quote.estimated_network_fee)
        tx_hash = (
            transaction.tx_hash
            if transaction is not None
            else (
                withdrawal_intent.transaction_id
                if withdrawal_intent is not None
                else None
            )
        )
        actual_network_fee = (
            _money(transaction.fee_amount)
            if transaction is not None and transaction.fee_amount is not None
            else None
        )
        status = (
            _enum(transaction.status)
            if transaction is not None
            else (
                withdrawal_intent.status
                if withdrawal_intent is not None
                else quote.status
            )
        )
        estimated_network_fee_detail = (
            f"{estimated_network_fee} {network_cost_token.symbol.upper()} "
            f"(≈ ${_money(quote.estimated_network_fee_usd)})"
            if network_cost_token is not None
            else "Not applicable"
        )
        recorded_network_fee_detail = (
            f"{actual_network_fee} {network_cost_token.symbol.upper()}"
            if actual_network_fee is not None and network_cost_token is not None
            else "Not recorded"
        )
        total_cost_usd = (
            Decimal(str(quote.amount_usd))
            + Decimal(str(quote.platform_fee_usd))
            + Decimal(str(quote.estimated_network_fee_usd))
        )
        last_updated = (
            transaction.updated_at
            if transaction is not None
            else (
                withdrawal_intent.updated_at
                if withdrawal_intent is not None
                else quote.confirmed_at
            )
        )
        fields = [
            ("Quote ID", quote.id),
            ("Transaction ID", transaction.id if transaction is not None else "—"),
            ("User", _user_label(user)),
            ("Telegram ID", user.telegram_id),
            ("Wallet", f"{wallet.label} #{wallet.id}"),
            ("Asset", token.symbol.upper()),
            ("Network", f"{network.name} ({network.key})"),
            ("Amount", f"{amount} {token.symbol.upper()}"),
            (
                "NORI service fee",
                f"{service_fee} {platform_fee_token.symbol.upper()} "
                f"(≈ ${_money(quote.platform_fee_usd)})",
            ),
            ("Estimated network fee", estimated_network_fee_detail),
            (
                "Reserved maximum network fee",
                (
                    f"{_money(quote.maximum_network_fee)} "
                    f"{network_cost_token.symbol.upper()}"
                    if quote.maximum_network_fee is not None
                    and network_cost_token is not None
                    else "Not reserved"
                ),
            ),
            (
                "Transaction fee field (not verified final)",
                recorded_network_fee_detail,
            ),
            ("Total quoted cost (USD)", _money(total_cost_usd)),
            ("Destination", quote.recipient_address or "Internal transfer"),
            ("Source wallet", transaction.from_address if transaction else "—"),
            ("Transaction hash", tx_hash or "—"),
            ("Status", status),
            (
                "Confirmation count",
                transaction.confirmations if transaction is not None else "—",
            ),
            (
                "Approval state",
                operation.review_status if operation is not None else "—",
            ),
            (
                "Operation state",
                operation.status if operation is not None else "—",
            ),
            ("Created", _iso(quote.created_at)),
            ("Confirmed / last updated", _iso(last_updated)),
            (
                "Failure / uncertainty",
                (
                    transaction.error_message
                    if transaction is not None and transaction.error_message
                    else (
                        execution.recovery_error
                        if execution is not None and execution.recovery_error
                        else "—"
                    )
                ),
            ),
        ]
        if execution is not None:
            fields.extend(
                [
                    ("Chain ID", execution.chain_id),
                    ("Sender nonce", execution.nonce if execution.nonce is not None else "—"),
                    ("Signed transaction hash", execution.signed_transaction_hash or "—"),
                    ("Broadcast state", execution.broadcast_status or "not started"),
                    ("Broadcast attempts", execution.broadcast_attempt_count),
                    (
                        "Broadcast attempted",
                        _iso(execution.broadcast_attempted_at)
                        if execution.broadcast_attempted_at
                        else "—",
                    ),
                    ("Replacement transaction hash", execution.replacement_tx_hash or "—"),
                    ("Recovery state", execution.recovery_status),
                ]
            )
        out.append(
            {
                "uid": f"receipt:{quote.id}",
                "kind": "receipt",
                "title": f"{quote.operation_type} {amount} {token.symbol}",
                "subtitle": f"{_user_label(user)} · {wallet.label} · {network.name}",
                "amount": amount,
                "symbol": token.symbol.upper(),
                "status": status,
                "when": _iso(
                    transaction.created_at
                    if transaction is not None
                    else quote.created_at
                ),
                "fields": fields,
            }
        )
    return [_pack(row) for row in out]


async def _ledger(session: AsyncSession, needle: str, pattern: str, limit: int) -> list[dict]:
    other = aliased(User)
    stmt = (
        select(LedgerEntry, User, other, SupportedNetwork)
        .join(User, User.id == LedgerEntry.user_id)
        .outerjoin(other, other.id == LedgerEntry.counterparty_user_id)
        .join(SupportedNetwork, SupportedNetwork.id == LedgerEntry.network_id)
        .order_by(LedgerEntry.created_at.desc())
        .limit(limit)
    )
    if needle:
        stmt = stmt.where(
            or_(
                LedgerEntry.asset_symbol.ilike(pattern),
                LedgerEntry.ref.ilike(pattern),
                LedgerEntry.note.ilike(pattern),
                cast(LedgerEntry.amount, String).ilike(pattern),
                cast(LedgerEntry.id, String) == needle,
                cast(LedgerEntry.kind, String).ilike(pattern),
                User.username.ilike(pattern),
                cast(User.telegram_id, String).ilike(pattern),
                other.username.ilike(pattern),
                cast(other.telegram_id, String).ilike(pattern),
                SupportedNetwork.key.ilike(pattern),
                SupportedNetwork.name.ilike(pattern),
            )
        )
    rows = (await session.execute(stmt)).all()
    out = []
    labels = {
        "transfer": "Перевод",
        "check_claim": "Чек",
        "invoice_pay": "Счёт",
        "fee": "Комиссия",
        "adjust": "Корректировка",
    }
    for entry, user, counter, network in rows:
        kind = _enum(entry.kind)
        amount = _money(entry.amount)
        out.append(
            {
                "uid": f"ledger:{entry.id}",
                "kind": "ledger",
                "title": f"{labels.get(kind, kind)} {amount} {entry.asset_symbol}",
                "subtitle": f"{_user_label(user)} → {_user_label(counter)} · {network.name}",
                "amount": amount,
                "symbol": entry.asset_symbol,
                "status": kind,
                "when": _iso(entry.created_at),
                "fields": [
                    ("ID", entry.id),
                    ("Тип", kind),
                    ("Сумма", f"{amount} {entry.asset_symbol}"),
                    ("Сеть", f"{network.name} ({network.key})"),
                    ("От", _user_label(user)),
                    ("Telegram отправителя", user.telegram_id),
                    ("Кому", _user_label(counter)),
                    ("Telegram получателя", counter.telegram_id if counter else "—"),
                    ("Ref", entry.ref or "—"),
                    ("Заметка", entry.note or "—"),
                    ("Создано", _iso(entry.created_at)),
                ],
            }
        )
    return [_pack(row) for row in out]


async def _tron_deposit_observations(
    session: AsyncSession,
    needle: str,
    pattern: str,
    limit: int,
) -> list[dict]:
    stmt = (
        select(TronDepositObservation, User, Wallet, SupportedNetwork, SupportedToken)
        .join(
            WalletAddress,
            WalletAddress.id == TronDepositObservation.wallet_address_id,
        )
        .join(Wallet, Wallet.id == WalletAddress.wallet_id)
        .join(User, User.id == Wallet.user_id)
        .join(SupportedNetwork, SupportedNetwork.id == TronDepositObservation.network_id)
        .join(
            SupportedToken,
            (SupportedToken.id == TronDepositObservation.token_id)
            & (SupportedToken.network_id == TronDepositObservation.network_id),
        )
        .order_by(TronDepositObservation.updated_at.desc())
        .limit(limit)
    )
    if needle:
        stmt = stmt.where(
            or_(
                TronDepositObservation.transaction_hash.ilike(pattern),
                TronDepositObservation.token_contract_address.ilike(pattern),
                TronDepositObservation.sender_address.ilike(pattern),
                TronDepositObservation.recipient_address.ilike(pattern),
                TronDepositObservation.state.ilike(pattern),
                TronDepositObservation.credit_error_code.ilike(pattern),
                User.username.ilike(pattern),
                cast(User.telegram_id, String).ilike(pattern),
                Wallet.label.ilike(pattern),
            )
        )
    rows = (await session.execute(stmt)).all()
    out = []
    for observation, user, wallet, network, token in rows:
        amount = Decimal(str(observation.amount_base_units)).scaleb(
            -observation.token_decimals
        )
        amount_text = _money(amount)
        state = observation.state
        out.append(
            {
                "uid": f"deposit:{observation.id}",
                "kind": "deposit",
                "title": f"Deposit {amount_text} {token.symbol}",
                "subtitle": f"{_user_label(user)} · {wallet.label} · {network.name}",
                "amount": amount_text,
                "symbol": token.symbol,
                "status": state,
                "when": _iso(observation.updated_at),
                "fields": [
                    ("Статус", state),
                    ("Кошелёк", f"{wallet.label} #{wallet.id}"),
                    ("Сеть", f"{network.name} ({network.key})"),
                    ("Транзакция", observation.transaction_hash),
                    ("Событие", observation.event_index),
                    ("Сумма", f"{amount_text} {token.symbol}"),
                    ("Контракт", observation.token_contract_address),
                    ("От", observation.sender_address),
                    ("Кому", observation.recipient_address),
                    ("Блок", observation.block_number),
                    ("Подтверждения", observation.confirmations),
                    ("Согласие провайдеров", observation.provider_agreement),
                    ("Ошибка зачисления", observation.credit_error_code or "—"),
                    ("Пользователь", _user_label(user)),
                ],
            }
        )
    return [_pack(row) for row in out]


async def _tron_withdrawal_intents(
    session: AsyncSession,
    needle: str,
    pattern: str,
    limit: int,
) -> list[dict]:
    stmt = (
        select(
            TronWithdrawalIntent,
            TransferQuote,
            User,
            Wallet,
            SupportedNetwork,
            SupportedToken,
            FinancialOperation,
        )
        .join(TransferQuote, TransferQuote.id == TronWithdrawalIntent.quote_id)
        .join(User, User.id == TransferQuote.user_id)
        .join(Wallet, Wallet.id == TransferQuote.wallet_id)
        .join(SupportedNetwork, SupportedNetwork.id == TransferQuote.network_id)
        .join(
            SupportedToken,
            (SupportedToken.id == TransferQuote.asset_token_id)
            & (SupportedToken.network_id == TransferQuote.network_id),
        )
        .outerjoin(
            FinancialOperation,
            FinancialOperation.quote_id == TransferQuote.id,
        )
        .where(TransferQuote.operation_type == "withdrawal")
        .order_by(TronWithdrawalIntent.updated_at.desc())
        .limit(limit)
    )
    if needle:
        stmt = stmt.where(
            or_(
                TronWithdrawalIntent.status.ilike(pattern),
                TronWithdrawalIntent.transaction_id.ilike(pattern),
                TransferQuote.recipient_address.ilike(pattern),
                TransferQuote.idempotency_key.ilike(pattern),
                User.username.ilike(pattern),
                cast(User.telegram_id, String).ilike(pattern),
                Wallet.label.ilike(pattern),
                SupportedNetwork.key.ilike(pattern),
            )
        )
    rows = (await session.execute(stmt)).all()
    out = []
    for intent, quote, user, wallet, network, token, operation in rows:
        amount = _money(quote.amount)
        fee = _money(quote.platform_fee_amount)
        resource_estimate = intent.resource_estimate or {}
        estimated_network_fee = (
            _money(quote.estimated_network_fee)
            if quote.estimated_network_fee is not None
            else "—"
        )
        maximum_network_fee = (
            _money(quote.maximum_network_fee)
            if quote.maximum_network_fee is not None
            else "—"
        )
        out.append(
            {
                "uid": f"withdrawal:{intent.id}",
                "kind": "withdrawal",
                "title": f"Withdrawal request {amount} {token.symbol}",
                "subtitle": (
                    f"Intent · {_user_label(user)} · {wallet.label} · {network.name}"
                ),
                "amount": amount,
                "symbol": token.symbol,
                "status": intent.status,
                "when": _iso(intent.updated_at),
                "review_quote_id": str(quote.id),
                "can_review": (
                    intent.status == "RESERVED"
                    and operation is not None
                    and operation.status == "reserved"
                    and operation.review_status == "pending_review"
                ),
                "fields": [
                    ("Статус", intent.status),
                    ("Кошелёк", f"{wallet.label} #{wallet.id}"),
                    ("Сеть", f"{network.name} ({network.key})"),
                    ("Сумма principal", f"{amount} {token.symbol}"),
                    ("Комиссия платформы", f"{fee} USDT"),
                    (
                        "Сетевой сбор (оценка / резерв)",
                        f"{estimated_network_fee} / "
                        f"{maximum_network_fee} TRX",
                    ),
                    (
                        "Energy / Bandwidth",
                        f"{resource_estimate.get('energy_required', '—')} / "
                        f"{resource_estimate.get('bandwidth_required', '—')}",
                    ),
                    (
                        "Доступные ресурсы",
                        f"Energy {resource_estimate.get('energy_available', '—')} · "
                        f"Bandwidth {resource_estimate.get('bandwidth_available', '—')}",
                    ),
                    ("Получатель", quote.recipient_address or "—"),
                    ("Транзакция", intent.transaction_id or "—"),
                    ("Статус котировки", quote.status),
                    ("Пользователь", _user_label(user)),
                ],
            }
        )
    return [_pack(row) for row in out]


async def _operational_alerts(
    session: AsyncSession,
    needle: str,
    pattern: str,
    limit: int,
) -> list[dict]:
    stmt = select(OperationalAlert).order_by(OperationalAlert.last_seen_at.desc()).limit(limit)
    if needle:
        stmt = stmt.where(
            or_(
                OperationalAlert.alert_type.ilike(pattern),
                OperationalAlert.severity.ilike(pattern),
                OperationalAlert.delivery_state.ilike(pattern),
                OperationalAlert.last_error_category.ilike(pattern),
                cast(OperationalAlert.id, String) == needle,
            )
        )
    rows = list(await session.scalars(stmt))
    out = []
    for alert in rows:
        out.append(
            {
                "uid": f"alert:{alert.id}",
                "kind": "alert",
                "title": f"{alert.severity.upper()} · {alert.alert_type}",
                "subtitle": alert.last_error_category or alert.delivery_state,
                "amount": "",
                "symbol": "",
                "status": alert.delivery_state,
                "when": _iso(alert.last_seen_at),
                "fields": [
                    ("Тип", alert.alert_type),
                    ("Серьёзность", alert.severity),
                    ("Состояние доставки", alert.delivery_state),
                    ("Повторения", alert.occurrence_count),
                    ("Последняя категория ошибки", alert.last_error_category or "—"),
                    ("Впервые", _iso(alert.first_seen_at)),
                    ("Последний раз", _iso(alert.last_seen_at)),
                ],
            }
        )
    return [_pack(row) for row in out]


async def _checks(session: AsyncSession, needle: str, pattern: str, limit: int) -> list[dict]:
    creator = aliased(User)
    claimer = aliased(User)
    stmt = (
        select(PaymentCheck, creator, claimer, SupportedNetwork)
        .join(creator, creator.id == PaymentCheck.creator_user_id)
        .outerjoin(claimer, claimer.id == PaymentCheck.claimer_user_id)
        .join(SupportedNetwork, SupportedNetwork.id == PaymentCheck.network_id)
        .order_by(PaymentCheck.created_at.desc())
        .limit(limit)
    )
    if needle:
        stmt = stmt.where(
            or_(
                PaymentCheck.code.ilike(pattern),
                PaymentCheck.asset_symbol.ilike(pattern),
                PaymentCheck.note.ilike(pattern),
                PaymentCheck.allowed_username.ilike(pattern),
                cast(PaymentCheck.amount, String).ilike(pattern),
                cast(PaymentCheck.id, String) == needle,
                cast(PaymentCheck.status, String).ilike(pattern),
                creator.username.ilike(pattern),
                cast(creator.telegram_id, String).ilike(pattern),
                claimer.username.ilike(pattern),
                cast(claimer.telegram_id, String).ilike(pattern),
                SupportedNetwork.name.ilike(pattern),
                SupportedNetwork.key.ilike(pattern),
            )
        )
    rows = (await session.execute(stmt)).all()
    if not rows:
        return []
    claim_rows = await session.execute(
        select(
            PaymentCheckClaim,
            FinancialOperation,
            TransferQuote,
            User,
            Transaction,
        )
        .join(TransferQuote, TransferQuote.id == PaymentCheckClaim.quote_id)
        .join(
            FinancialOperation,
            FinancialOperation.quote_id == TransferQuote.id,
        )
        .join(User, User.id == PaymentCheckClaim.claimant_user_id)
        .outerjoin(Transaction, Transaction.transfer_quote_id == TransferQuote.id)
        .where(
            PaymentCheckClaim.payment_check_id.in_(
                [check.id for check, *_ in rows]
            )
        )
        .order_by(PaymentCheckClaim.created_at.desc())
    )
    claims_by_check: dict[int, list[tuple]] = {}
    for claim, operation, quote, claimant, transaction in claim_rows:
        claims_by_check.setdefault(claim.payment_check_id, []).append(
            (
                claim,
                operation,
                quote,
                claimant,
                transaction,
            )
        )
    out = []
    for check, creator_user, claimer_user, network in rows:
        amount = _money(check.amount)
        status = _enum(check.status)
        out.append(
            {
                "uid": f"check:{check.id}",
                "kind": "check",
                "title": f"Чек {amount} {check.asset_symbol}",
                "subtitle": f"{check.code} · {_user_label(creator_user)}",
                "amount": amount,
                "symbol": check.asset_symbol,
                "status": status,
                "when": _iso(check.created_at),
                "fields": [
                    ("ID", check.id),
                    ("Код", check.code),
                    ("Статус", status),
                    ("Сумма", f"{amount} {check.asset_symbol}"),
                    ("Сеть", f"{network.name} ({network.key})"),
                    ("Создал", _user_label(creator_user)),
                    ("Забрал", _user_label(claimer_user) if claimer_user else "—"),
                    ("Активации", f"{check.activations_used}/{check.max_activations}"),
                    ("Только для", f"@{check.allowed_username}" if check.allowed_username else "—"),
                    ("Чат", check.required_chat_id or "—"),
                    ("Заметка", check.note or "—"),
                    ("Истекает", _iso(check.expires_at) or "—"),
                    ("Забран", _iso(check.claimed_at) or "—"),
                    ("Создано", _iso(check.created_at)),
                ],
            }
        )
        for claim, operation, quote, claimant, transaction in claims_by_check.get(
            check.id,
            [],
        ):
            out[-1]["fields"].extend(
                [
                    ("Заявка ID", claim.id),
                    ("Operation ID", operation.id),
                    ("Quote ID", quote.id),
                    ("Заявка", payment_check_claim_status(
                        operation,
                        transaction,
                        claim.terminal_reason,
                    )),
                    ("Статус проверки", operation.review_status),
                    ("Статус исполнения", operation.status),
                    ("Заявитель", _user_label(claimant)),
                    ("Адрес выплаты", quote.recipient_address or "—"),
                    ("Сумма заявки", f"{_money(quote.amount)} {check.asset_symbol}"),
                    ("Котировка комиссии сервиса (USD)", _money(quote.platform_fee_usd)),
                    ("Котировка комиссии сети (USD)", _money(quote.estimated_network_fee_usd)),
                    ("Transaction ID", transaction.id if transaction is not None else "—"),
                    (
                        "Transaction hash",
                        transaction.tx_hash if transaction is not None and transaction.tx_hash else "—",
                    ),
                    ("Заявка создана", _iso(claim.created_at) or "—"),
                    ("Выполнена", _iso(claim.completed_at) or "—"),
                ]
            )
    return [_pack(row) for row in out]


async def _invoices(session: AsyncSession, needle: str, pattern: str, limit: int) -> list[dict]:
    creator = aliased(User)
    payer = aliased(User)
    stmt = (
        select(PaymentInvoice, creator, payer, SupportedNetwork)
        .join(creator, creator.id == PaymentInvoice.creator_user_id)
        .outerjoin(payer, payer.id == PaymentInvoice.payer_user_id)
        .join(SupportedNetwork, SupportedNetwork.id == PaymentInvoice.network_id)
        .order_by(PaymentInvoice.created_at.desc())
        .limit(limit)
    )
    if needle:
        stmt = stmt.where(
            or_(
                PaymentInvoice.code.ilike(pattern),
                PaymentInvoice.asset_symbol.ilike(pattern),
                PaymentInvoice.note.ilike(pattern),
                cast(PaymentInvoice.amount, String).ilike(pattern),
                cast(PaymentInvoice.id, String) == needle,
                cast(PaymentInvoice.status, String).ilike(pattern),
                creator.username.ilike(pattern),
                cast(creator.telegram_id, String).ilike(pattern),
                payer.username.ilike(pattern),
                cast(payer.telegram_id, String).ilike(pattern),
                SupportedNetwork.name.ilike(pattern),
            )
        )
    rows = (await session.execute(stmt)).all()
    out = []
    for invoice, creator_user, payer_user, network in rows:
        amount = _money(invoice.amount)
        status = _enum(invoice.status)
        out.append(
            {
                "uid": f"invoice:{invoice.id}",
                "kind": "invoice",
                "title": f"Счёт {amount} {invoice.asset_symbol}",
                "subtitle": f"{invoice.code} · {_user_label(creator_user)}",
                "amount": amount,
                "symbol": invoice.asset_symbol,
                "status": status,
                "when": _iso(invoice.created_at),
                "fields": [
                    ("ID", invoice.id),
                    ("Код", invoice.code),
                    ("Статус", status),
                    ("Сумма", f"{amount} {invoice.asset_symbol}"),
                    ("Сеть", f"{network.name} ({network.key})"),
                    ("Создал", _user_label(creator_user)),
                    ("Оплатил", _user_label(payer_user) if payer_user else "—"),
                    ("Заметка", invoice.note or "—"),
                    ("Оплачен", _iso(invoice.paid_at) or "—"),
                    ("Истекает", _iso(invoice.expires_at) or "—"),
                    ("Создано", _iso(invoice.created_at)),
                ],
            }
        )
    return [_pack(row) for row in out]


def _pack(row: dict) -> dict:
    fields = [{"k": str(k), "v": "" if v is None else str(v)} for k, v in row.pop("fields")]
    row["fields"] = fields
    row["haystack"] = _like_blob(row.get("title"), row.get("subtitle"), row.get("status"), *(f["v"] for f in fields))
    return row
