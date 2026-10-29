"""Telegram Mini App initData validation + wallet payload."""

from __future__ import annotations

import hashlib
import hmac
import json
from decimal import Decimal
from urllib.parse import parse_qsl

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, Response
from pathlib import Path
from sqlalchemy.orm import selectinload
from sqlalchemy import select

from app.blockchain.services.registry import AdapterRegistry
from app.core.config import get_settings
from app.core.redis import get_redis
from app.database.enums import AssetKind, CheckStatus
from app.database.models import PaymentCheck, User, Wallet
from app.database.repositories import NetworkRepository
from app.database.session import SessionLocal
from app.services.balance_service import BalanceService
from app.services.price_service import PriceService
from app.services.wallet_service import WalletService

router = APIRouter(tags=["miniapp"])
MINIAPP_DIR = Path(__file__).resolve().parents[2] / "miniapp"


def _validate_init_data(init_data: str, bot_token: str) -> dict:
    if not init_data:
        raise HTTPException(401, "Missing Telegram initData")
    parsed = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = parsed.pop("hash", None)
    if not received_hash:
        raise HTTPException(401, "Invalid initData")
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, received_hash):
        raise HTTPException(401, "initData signature mismatch")
    user_raw = parsed.get("user")
    if not user_raw:
        raise HTTPException(401, "No user in initData")
    return json.loads(user_raw)


@router.get("/miniapp/api/wallet")
async def miniapp_wallet(x_telegram_init_data: str | None = Header(default=None)) -> dict:
    settings = get_settings()
    user_data = _validate_init_data(x_telegram_init_data or "", settings.bot_token)
    telegram_id = int(user_data["id"])

    async with SessionLocal() as session:
        user = await session.scalar(select(User).where(User.telegram_id == telegram_id))
        if user is None:
            raise HTTPException(404, "User not found. Open /start in the bot first.")
        adapters = AdapterRegistry(settings)
        wallet_service = WalletService(session, settings, adapters)
        wallet = await wallet_service.ensure_user_wallet(user)
        wallet = await session.scalar(
            select(Wallet)
            .where(Wallet.id == wallet.id)
            .options(selectinload(Wallet.addresses))
        )
        assert wallet is not None
        redis = await get_redis()
        prices = PriceService(settings, redis)
        balances = await BalanceService(
            session, settings, adapters, prices, redis
        ).get_wallet_balances(wallet)
        total = sum((line.usd or Decimal("0") for line in balances), Decimal("0"))
        # Opening Mini App completes CryptoBot-style account setup
        from app.services.prefs_service import PrefsService

        prefs = PrefsService(redis)
        await prefs.set_flag(telegram_id, "onboarded", True)
        catalog = await NetworkRepository(session).list_active(settings.is_testnet)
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
        # Same EVM key for all EVM nets if only one 0x exists
        if evm:
            for n in networks.values():
                if n.key != "solana" and n.key not in addresses:
                    addresses[n.key] = evm

        # Symbol → networks that actually support the token (catalog, not balances)
        asset_networks: dict[str, list[dict[str, str]]] = {}
        for net in catalog:
            for token in net.tokens:
                if not token.is_active:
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
        for sym, nets in asset_networks.items():
            nets.sort(key=lambda n: (0 if n["network_key"] == "solana" else 1, n["network"]))

        return {
            "user": {
                "id": telegram_id,
                "username": user.username,
            },
            "bot_username": (settings.bot_username or "").lstrip("@") or None,
            "address": evm or (wallet.addresses[0].address if wallet.addresses else ""),
            "sol_address": sol,
            "addresses": addresses,
            "asset_networks": asset_networks,
            "total_usd": str(total),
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
        }


@router.get("/miniapp/api/qr.png")
async def miniapp_qr_png(data: str = "") -> Response:
    """Server-side QR — reliable inside Telegram WebView (no CDN needed)."""
    payload = (data or "").strip()
    if not payload or len(payload) > 256:
        raise HTTPException(400, "Invalid QR payload")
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
        headers={"Cache-Control": "public, max-age=300"},
    )


@router.get("/miniapp/api/checks")
async def miniapp_checks(x_telegram_init_data: str | None = Header(default=None)) -> dict:
    settings = get_settings()
    user_data = _validate_init_data(x_telegram_init_data or "", settings.bot_token)
    telegram_id = int(user_data["id"])
    async with SessionLocal() as session:
        user = await session.scalar(select(User).where(User.telegram_id == telegram_id))
        if user is None:
            raise HTTPException(404, "User not found")
        rows = await session.scalars(
            select(PaymentCheck)
            .where(PaymentCheck.creator_user_id == user.id)
            .order_by(PaymentCheck.id.desc())
            .limit(20)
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
                }
            )
        return {"checks": items}


@router.post("/miniapp/api/checks")
async def miniapp_create_check(
    body: dict,
    x_telegram_init_data: str | None = Header(default=None),
) -> dict:
    settings = get_settings()
    user_data = _validate_init_data(x_telegram_init_data or "", settings.bot_token)
    telegram_id = int(user_data["id"])
    amount = Decimal(str(body.get("amount", "0")))
    symbol = str(body.get("symbol", "USDT")).upper()
    network_key = str(body.get("network_key", "solana")).lower()
    async with SessionLocal() as session:
        user = await session.scalar(select(User).where(User.telegram_id == telegram_id))
        if user is None:
            raise HTTPException(404, "User not found")
        adapters = AdapterRegistry(settings)
        redis = await get_redis()
        prices = PriceService(settings, redis)
        wallets = WalletService(session, settings, adapters)
        balances = BalanceService(session, settings, adapters, prices, redis)
        from app.services.transaction_service import TransactionService
        from app.services.check_service import CheckService

        txs = TransactionService(session, settings, adapters, prices)
        checks = CheckService(session, settings, wallets, balances, txs)
        wallet = await wallets.ensure_user_wallet(user)
        try:
            check = await checks.create(
                user=user,
                wallet=wallet,
                network_key=network_key,
                symbol=symbol,
                amount=amount,
            )
        except Exception as exc:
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
    user_data = _validate_init_data(x_telegram_init_data or "", settings.bot_token)
    telegram_id = int(user_data["id"])
    async with SessionLocal() as session:
        user = await session.scalar(select(User).where(User.telegram_id == telegram_id))
        if user is None:
            raise HTTPException(404, "User not found")
        from app.database.models import LedgerEntry
        from app.database.repositories import TransactionRepository

        txs = await TransactionRepository(session).list_for_user(user.id, limit=30)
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
            items.append(
                {
                    "kind": "chain",
                    "direction": tx.direction.value,
                    "amount": str(tx.amount),
                    "symbol": tx.asset_symbol,
                    "status": tx.status.value,
                    "ref": tx.tx_hash,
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
        items.sort(key=lambda x: x.get("at") or "", reverse=True)
        return {"items": items[:40]}


@router.post("/miniapp/api/checks/{code}/cancel")
async def miniapp_cancel_check(
    code: str,
    x_telegram_init_data: str | None = Header(default=None),
) -> dict:
    settings = get_settings()
    user_data = _validate_init_data(x_telegram_init_data or "", settings.bot_token)
    telegram_id = int(user_data["id"])
    async with SessionLocal() as session:
        user = await session.scalar(select(User).where(User.telegram_id == telegram_id))
        if user is None:
            raise HTTPException(404, "User not found")
        adapters = AdapterRegistry(settings)
        redis = await get_redis()
        prices = PriceService(settings, redis)
        wallets = WalletService(session, settings, adapters)
        balances = BalanceService(session, settings, adapters, prices, redis)
        from app.services.transaction_service import TransactionService
        from app.services.check_service import CheckService

        txs = TransactionService(session, settings, adapters, prices)
        checks = CheckService(session, settings, wallets, balances, txs)
        check = await session.scalar(
            select(PaymentCheck).where(PaymentCheck.code == code.upper().strip())
        )
        if check is None:
            raise HTTPException(404, "Чек не найден")
        try:
            await checks.cancel(check, user.id)
        except Exception as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"ok": True, "code": code.upper()}


@router.post("/miniapp/api/transfer")
async def miniapp_transfer(
    body: dict,
    x_telegram_init_data: str | None = Header(default=None),
) -> dict:
    settings = get_settings()
    user_data = _validate_init_data(x_telegram_init_data or "", settings.bot_token)
    telegram_id = int(user_data["id"])
    username = str(body.get("username", "")).lstrip("@").strip().lower()
    to_address = str(body.get("to_address", "")).strip()
    amount = Decimal(str(body.get("amount", "0")))
    symbol = str(body.get("symbol", "USDT")).upper()
    network_key = str(body.get("network_key", "solana")).lower()
    if amount <= 0:
        raise HTTPException(400, "Сумма должна быть больше нуля")
    if username and to_address:
        raise HTTPException(400, "Укажи либо @username, либо адрес кошелька")
    if not username and not to_address:
        raise HTTPException(400, "Укажи @username или адрес кошелька")

    async with SessionLocal() as session:
        sender = await session.scalar(select(User).where(User.telegram_id == telegram_id))
        if sender is None:
            raise HTTPException(404, "User not found")
        from app.database.repositories import NetworkRepository, UserRepository

        adapters = AdapterRegistry(settings)
        redis = await get_redis()
        prices = PriceService(settings, redis)
        wallets = WalletService(session, settings, adapters)
        balances_svc = BalanceService(session, settings, adapters, prices, redis)
        from app.services.transaction_service import TransactionService
        from app.services.check_service import CheckService
        from app.services.ledger_service import LedgerService

        txs = TransactionService(session, settings, adapters, prices)
        checks = CheckService(session, settings, wallets, balances_svc, txs)
        wallet = await wallets.ensure_user_wallet(sender)
        network = await NetworkRepository(session).get_by_key(network_key)
        if network is None:
            raise HTTPException(400, "Unknown network")

        lines = await balances_svc.get_wallet_balances(wallet)
        on_chain = Decimal("0")
        for line in lines:
            if line.network_key == network_key and line.symbol == symbol:
                on_chain = line.amount
                break
        reserved = await checks.reserved_amount(sender.id, network.id, symbol)

        from app.services.fee_service import FeeService

        fee_svc = FeeService(session, settings)
        unit_price = None
        for line in lines:
            if line.network_key == network_key and line.symbol == symbol:
                if line.usd is not None and line.amount and Decimal(str(line.amount)) > 0:
                    unit_price = Decimal(str(line.usd)) / Decimal(str(line.amount))
                break
        try:
            fee_amt = fee_svc.fee_in_asset(symbol=symbol, unit_price_usd=unit_price)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        collector = await fee_svc.collector_user() if fee_amt > 0 else None
        if fee_amt > 0 and collector is None:
            raise HTTPException(
                400,
                "Комиссия включена, но не задан FEE_COLLECTOR_TELEGRAM_ID (твой Telegram id)",
            )

        # Instant internal transfer to Telegram user
        if username:
            recipient = await UserRepository(session).get_by_username(username)
            if recipient is None:
                raise HTTPException(404, "Пользователь не найден — пусть нажмёт /start в NoriX")
            try:
                debit, _ = await LedgerService(session).transfer(
                    sender=sender,
                    recipient=recipient,
                    network_key=network_key,
                    symbol=symbol,
                    amount=amount,
                    on_chain_available=on_chain,
                    check_reserved=reserved,
                    platform_fee=fee_amt,
                    fee_collector=collector,
                    fee_usd=fee_svc.fee_usd,
                )
            except Exception as exc:
                raise HTTPException(400, str(exc)) from exc
            return {
                "ok": True,
                "mode": "telegram",
                "ref": debit.ref,
                "fee": str(fee_amt),
                "fee_usd": str(fee_svc.fee_usd),
            }

        # On-chain withdrawal to external wallet
        from app.services.ledger_service import LedgerService as _LS

        ledger_net = await _LS(session).net_balance(sender.id, network.id, symbol)
        free = on_chain + ledger_net - reserved
        if amount + fee_amt > free:
            raise HTTPException(
                400,
                f"Недостаточно средств (нужно {amount + fee_amt} {symbol} "
                f"с комиссией ${fee_svc.fee_usd}, доступно {free} {symbol})",
            )
        try:
            usd = Decimal("0")
            for line in lines:
                if line.network_key == network_key and line.symbol == symbol and line.usd is not None:
                    if line.amount > 0:
                        usd = (amount / line.amount) * Decimal(str(line.usd))
                    break
            tx = await txs.create_and_broadcast(
                user_id=sender.id,
                wallet=wallet,
                network_key=network_key,
                symbol=symbol,
                to_address=to_address,
                amount=amount,
                amount_usd=usd,
            )
            if fee_amt > 0 and collector is not None:
                # Coins `amount` already leave on-chain; fee is taken from remaining spendable via ledger
                remain_on_chain = on_chain - amount
                if remain_on_chain < 0:
                    remain_on_chain = Decimal("0")
                await fee_svc.collect(
                    payer=sender,
                    network_key=network_key,
                    symbol=symbol,
                    fee_amount=fee_amt,
                    transfer_ref=getattr(tx, "idempotency_key", None) or f"tx:{tx.id}",
                    on_chain_available=remain_on_chain,
                    check_reserved=reserved,
                    already_debited=Decimal("0"),
                )
                await session.commit()
        except Exception as exc:
            raise HTTPException(400, str(exc)) from exc
        return {
            "ok": True,
            "mode": "wallet",
            "tx_hash": getattr(tx, "tx_hash", None),
            "ref": getattr(tx, "idempotency_key", None),
            "fee": str(fee_amt),
            "fee_usd": str(fee_svc.fee_usd),
        }


@router.get("/miniapp/api/fee")
async def miniapp_fee_info(
    symbol: str = "USDT",
    x_telegram_init_data: str | None = Header(default=None),
) -> dict:
    """Fee quote for Mini App send form."""
    settings = get_settings()
    _validate_init_data(x_telegram_init_data or "", settings.bot_token)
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
    target = (MINIAPP_DIR / asset_path).resolve()
    if not str(target).startswith(str(MINIAPP_DIR.resolve())):
        raise HTTPException(404)
    if not target.exists() or not target.is_file():
        raise HTTPException(404)
    return FileResponse(
        target,
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )
