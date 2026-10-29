"""NoriX operator panel — searchable ops feed. Never returns key material."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Cookie, Depends, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from pathlib import Path
from pydantic import BaseModel
from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.api.dependencies.auth import settings_dep
from app.core.config import Settings
from app.database.models import (
    LedgerEntry,
    PaymentCheck,
    PaymentInvoice,
    SupportedNetwork,
    Transaction,
    User,
)
from app.database.session import get_session

router = APIRouter(tags=["panel"])
PANEL_DIR = Path(__file__).resolve().parents[2] / "admin_panel"
COOKIE = "norix_admin"


class LoginBody(BaseModel):
    token: str


def _money(value: object | None) -> str:
    if value is None:
        return ""
    text = format(Decimal(str(value)), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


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


async def _panel_session(
    norix_admin: str | None = Cookie(default=None),
    settings: Settings = Depends(settings_dep),
) -> None:
    token = (norix_admin or "").strip()
    if not token or token != settings.api_auth_token:
        raise HTTPException(401, "Нужен вход в панель")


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
    if asset_path.startswith("api"):
        raise HTTPException(404)
    target = (PANEL_DIR / asset_path).resolve()
    root = PANEL_DIR.resolve()
    if not str(target).startswith(str(root)) or not target.is_file():
        raise HTTPException(404)
    return FileResponse(
        target,
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@router.post("/panel/api/login")
async def panel_login(body: LoginBody, settings: Settings = Depends(settings_dep)) -> JSONResponse:
    token = body.token.strip()
    if not token or token != settings.api_auth_token:
        raise HTTPException(401, "Неверный ключ")
    res = JSONResponse({"ok": True})
    res.set_cookie(
        COOKIE,
        token,
        httponly=True,
        samesite="lax",
        max_age=60 * 60 * 24 * 30,
        path="/",
    )
    return res


@router.post("/panel/api/logout")
async def panel_logout() -> JSONResponse:
    res = JSONResponse({"ok": True})
    res.delete_cookie(COOKIE, path="/")
    return res


@router.get("/panel/api/me")
async def panel_me(_: None = Depends(_panel_session)) -> dict:
    return {"ok": True}


@router.get("/panel/api/feed")
async def panel_feed(
    q: str = "",
    kind: str = "all",
    limit: int = Query(default=80, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
    _: None = Depends(_panel_session),
) -> dict:
    needle = q.strip()
    pattern = f"%{needle}%"
    items: list[dict[str, Any]] = []
    people: list[dict[str, Any]] = []

    users_stmt = select(User).order_by(User.last_activity.desc()).limit(40)
    if needle:
        users_stmt = select(User).where(
            or_(
                User.username.ilike(pattern),
                cast(User.telegram_id, String).ilike(pattern),
                cast(User.id, String) == needle,
            )
        ).limit(40)
    matched_users = list(await session.scalars(users_stmt))
    for user in matched_users:
        people.append(
            {
                "id": user.id,
                "telegram_id": user.telegram_id,
                "username": user.username,
                "status": _enum(user.status),
                "label": _user_label(user),
                "last_activity": _iso(user.last_activity),
            }
        )

    want_tx = kind in {"all", "tx"}
    want_ledger = kind in {"all", "ledger", "fee"}
    want_check = kind in {"all", "check"}
    want_invoice = kind in {"all", "invoice"}

    if want_tx:
        items.extend(await _transactions(session, needle, pattern, limit))
    if want_ledger:
        rows = await _ledger(session, needle, pattern, limit)
        if kind == "fee":
            rows = [row for row in rows if row.get("status") == "fee"]
        items.extend(rows)
    if want_check:
        items.extend(await _checks(session, needle, pattern, limit))
    if want_invoice:
        items.extend(await _invoices(session, needle, pattern, limit))

    items.sort(key=lambda row: row.get("when") or "", reverse=True)
    items = items[:limit]

    return {
        "query": needle,
        "kind": kind,
        "stats": {
            "shown": len(items),
            "people": len(people),
            "onchain": sum(1 for row in items if row["kind"] == "tx"),
            "ledger": sum(1 for row in items if row["kind"] == "ledger"),
            "checks": sum(1 for row in items if row["kind"] == "check"),
            "invoices": sum(1 for row in items if row["kind"] == "invoice"),
        },
        "people": people if needle or kind == "people" else people[:8],
        "items": items,
    }


async def _transactions(session: AsyncSession, needle: str, pattern: str, limit: int) -> list[dict]:
    stmt = (
        select(Transaction, User, SupportedNetwork)
        .join(User, User.id == Transaction.user_id)
        .join(SupportedNetwork, SupportedNetwork.id == Transaction.network_id)
        .order_by(Transaction.created_at.desc())
        .limit(limit)
    )
    if needle:
        stmt = stmt.where(
            or_(
                Transaction.tx_hash.ilike(pattern),
                Transaction.from_address.ilike(pattern),
                Transaction.to_address.ilike(pattern),
                Transaction.asset_symbol.ilike(pattern),
                Transaction.error_message.ilike(pattern),
                Transaction.idempotency_key.ilike(pattern),
                cast(Transaction.amount, String).ilike(pattern),
                cast(Transaction.id, String) == needle,
                cast(Transaction.direction, String).ilike(pattern),
                cast(Transaction.status, String).ilike(pattern),
                User.username.ilike(pattern),
                cast(User.telegram_id, String).ilike(pattern),
                SupportedNetwork.key.ilike(pattern),
                SupportedNetwork.name.ilike(pattern),
            )
        )
    rows = (await session.execute(stmt)).all()
    out = []
    for tx, user, network in rows:
        direction = _enum(tx.direction)
        status = _enum(tx.status)
        amount = _money(tx.amount)
        title = f"{'Ввод' if direction == 'deposit' else 'Вывод'} {amount} {tx.asset_symbol}"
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
                "fields": [
                    ("ID", tx.id),
                    ("Направление", direction),
                    ("Статус", status),
                    ("Сумма", f"{amount} {tx.asset_symbol}"),
                    ("Комиссия сети", _money(tx.fee_amount) or "—"),
                    ("Сеть", f"{network.name} ({network.key})"),
                    ("От", tx.from_address or "—"),
                    ("Кому", tx.to_address or "—"),
                    ("TX", tx.tx_hash or "—"),
                    ("Блок", tx.block_number if tx.block_number is not None else "—"),
                    ("Подтверждения", tx.confirmations),
                    ("Пользователь", _user_label(user)),
                    ("Telegram ID", user.telegram_id),
                    ("Ошибка", tx.error_message or "—"),
                    ("Idempotency", tx.idempotency_key or "—"),
                    ("Создано", _iso(tx.created_at)),
                    ("Обновлено", _iso(tx.updated_at)),
                    ("Explorer", f"{network.explorer_url.rstrip('/')}/tx/{tx.tx_hash}" if tx.tx_hash else "—"),
                ],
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
                PaymentCheck.password.ilike(pattern),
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
                    ("Пароль", check.password or "—"),
                    ("Только для", f"@{check.allowed_username}" if check.allowed_username else "—"),
                    ("Чат", check.required_chat_id or "—"),
                    ("Заметка", check.note or "—"),
                    ("Истекает", _iso(check.expires_at) or "—"),
                    ("Забран", _iso(check.claimed_at) or "—"),
                    ("Создано", _iso(check.created_at)),
                ],
            }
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
