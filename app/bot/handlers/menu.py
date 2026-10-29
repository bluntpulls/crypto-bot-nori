from __future__ import annotations

from decimal import Decimal

from aiogram import F, Router
from aiogram.types import BufferedInputFile, CallbackQuery
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.branding import marks
from app.bot.keyboards.menus import (
    assets_pick_kb,
    back_kb,
    collect_symbols,
    history_kb,
    more_kb,
    networks_for_asset_kb,
    networks_with_symbol,
    receive_actions_kb,
)
from app.bot.ui import texts
from app.core.config import Settings
from app.database.enums import TxDirection, TxStatus
from app.database.repositories import NetworkRepository, TransactionRepository, UserRepository
from app.services.balance_service import BalanceService
from app.services.wallet_service import WalletService

router = Router(name="menu")


async def _safe_edit(callback: CallbackQuery, text: str, markup) -> None:
    from app.bot.ui.photos import edit_caption_or_text

    await edit_caption_or_text(callback, text, markup)


@router.callback_query(F.data == "menu:more")
async def menu_more(callback: CallbackQuery, settings: Settings) -> None:
    await _safe_edit(callback, texts.more_text(settings), more_kb(settings))
    await callback.answer()


@router.callback_query(F.data == "menu:balances")
async def menu_balances(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    balance_service: BalanceService,
) -> None:
    from app.bot.ui.photos import ack

    await ack(callback)
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    assert user
    wallet = await wallet_service.ensure_user_wallet(user)
    lines = await balance_service.get_wallet_balances(wallet)
    total = sum((line.usd or Decimal("0") for line in lines), Decimal("0"))
    await _safe_edit(
        callback,
        texts.balances_text(settings, total, lines),
        back_kb(settings),
    )


@router.callback_query(F.data == "menu:addresses")
async def menu_addresses(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    assert user
    wallet = await wallet_service.ensure_user_wallet(user)
    networks = await NetworkRepository(session).list_active(settings.is_testnet)
    by_id = {n.id: n for n in networks}
    pairs: list[tuple[str, str, str]] = []
    for item in wallet.addresses:
        net = by_id.get(item.network_id)
        if net:
            pairs.append((net.key, net.name, item.address))
    pairs.sort(key=lambda p: 0 if p[0] == "solana" else 1)
    await _safe_edit(callback, texts.addresses_text(settings, pairs), back_kb(settings, "menu:more"))
    await callback.answer()


@router.callback_query(F.data.in_({"menu:receive", "receive:start"}))
async def receive_start(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
) -> None:
    from app.bot.render_async import banner_png
    from app.bot.ui.photos import _STATIC_FILE_IDS, show_static_card

    networks = await NetworkRepository(session).list_active(settings.is_testnet)
    symbols = collect_symbols(networks)
    png = None if "receive" in _STATIC_FILE_IDS else await banner_png(title="Получить", kind="setup")
    await show_static_card(
        callback,
        key="receive",
        png=png,
        caption=texts.pick_asset_prompt(settings, action="deposit"),
        markup=assets_pick_kb(settings, symbols, "receive"),
        filename="norix_receive.png",
    )


@router.callback_query(F.data.startswith("receive:sym:"))
async def receive_symbol(
    callback: CallbackQuery, session: AsyncSession, settings: Settings, wallet_service: WalletService
) -> None:
    symbol = callback.data.split(":")[-1]  # type: ignore[union-attr]
    networks = await NetworkRepository(session).list_active(settings.is_testnet)
    matched = networks_with_symbol(networks, symbol)
    if not matched:
        await callback.answer("Нет сетей для этого актива", show_alert=True)
        return
    # CryptoBot: one network → skip pick, open deposit card
    if len(matched) == 1:
        await _present_receive(callback, session, settings, wallet_service, matched[0].key, symbol)
        return
    await _safe_edit(
        callback,
        texts.pick_network_prompt(settings, action="deposit", symbol=symbol),
        networks_for_asset_kb(settings, matched, "receive", symbol),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("receive:asset:"))
async def receive_asset(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    _, _, network_key, symbol = callback.data.split(":", 3)  # type: ignore[union-attr]
    await _present_receive(callback, session, settings, wallet_service, network_key, symbol)


async def _present_receive(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    network_key: str,
    symbol: str,
) -> None:
    network = await NetworkRepository(session).get_by_key(network_key)
    if network is None:
        await callback.answer("Сеть не найдена", show_alert=True)
        return
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    assert user
    wallet = await wallet_service.ensure_user_wallet(user)
    address = wallet_service.address_for_network(wallet, network.id)
    if not address:
        await callback.answer("Адрес не найден", show_alert=True)
        return

    token = next((t for t in network.tokens if t.symbol == symbol), None)
    contract = token.contract_address if token else None
    min_amount = "0.1" if symbol.upper() in {"USDT", "USDC"} else "0.001"
    text = texts.receive_card(
        settings,
        network_key=network.key,
        network_name=network.name,
        symbol=symbol,
        address=address,
        contract=contract,
        min_amount=min_amount,
    )
    markup = receive_actions_kb(
        settings, network_key=network_key, symbol=symbol, address=address
    )

    from app.bot.receive_card import render_receive_qr
    from app.bot.ui.photos import replace_photo

    png = render_receive_qr(
        address=address, symbol=symbol, network_name=network.name
    )
    await replace_photo(
        callback,
        png=png,
        caption=text,
        markup=markup,
        filename="norix_receive.png",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("receive:qr:"))
async def receive_qr(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    # Re-send QR photo (CB: always have the card handy)
    _, _, network_key, symbol = callback.data.split(":", 3)  # type: ignore[union-attr]
    await _present_receive(callback, session, settings, wallet_service, network_key, symbol)


@router.callback_query(F.data == "menu:history")
async def history_root(callback: CallbackQuery, session: AsyncSession, settings: Settings) -> None:
    await _render_history(callback, session, settings, page=0)


@router.callback_query(F.data.startswith("history:"))
async def history_page(callback: CallbackQuery, session: AsyncSession, settings: Settings) -> None:
    page = int(callback.data.split(":")[1])  # type: ignore[union-attr]
    await _render_history(callback, session, settings, page=page)


async def _render_history(
    callback: CallbackQuery, session: AsyncSession, settings: Settings, page: int
) -> None:
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    assert user
    limit = 5
    rows = await TransactionRepository(session).list_for_user(
        user.id, limit=limit + 1, offset=page * limit
    )
    has_more = len(rows) > limit
    rows = rows[:limit]
    m = marks(settings)
    parts = [texts.history_header(settings), ""]
    if not rows:
        parts = [texts.history_empty(settings)]
    else:
        for tx in rows:
            if tx.direction == TxDirection.DEPOSIT:
                arrow = f"{m.deposit} +"
            else:
                arrow = f"{m.withdraw} −"
            status = {
                TxStatus.CONFIRMED: m.ok,
                TxStatus.PENDING: m.wait,
                TxStatus.CONFIRMING: m.wait,
                TxStatus.FAILED: m.fail,
                TxStatus.CANCELLED: m.fail,
            }.get(tx.status, "·")
            parts.append(
                f"{arrow}<b>{texts.format_amount(tx.amount)} {tx.asset_symbol}</b>  {status}\n"
                f"<i>{tx.created_at:%d.%m %H:%M}</i>\n"
                f"<code>{tx.tx_hash or '—'}</code>\n"
            )
    await _safe_edit(callback, "\n".join(parts), history_kb(settings, page, has_more))
    await callback.answer()


@router.callback_query(F.data == "menu:settings")
async def settings_menu(
    callback: CallbackQuery, settings: Settings, prefs: object
) -> None:
    from app.services.prefs_service import PrefsService

    assert isinstance(prefs, PrefsService)
    p = await prefs.get(callback.from_user.id)
    await _safe_edit(
        callback,
        texts.settings_text(
            settings, hide_balance=p["hide_balance"], hide_zero=p["hide_zero"]
        ),
        back_kb(settings, "menu:more"),
    )
    await callback.answer()


@router.callback_query(F.data == "menu:invite")
async def invite_menu(callback: CallbackQuery, settings: Settings) -> None:
    me = await callback.bot.me()
    from urllib.parse import quote

    from aiogram.types import InlineKeyboardMarkup

    from app.bot.keyboards.menus import _button

    link = f"https://t.me/{me.username}?start=norix"
    share = (
        f"https://t.me/share/url?url={quote(link)}"
        f"&text={quote('Залетай в NoriX — удобный крипто-кошелёк')}"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [_button(settings, text_key="share", title="Поделиться", url=share)],
            [_button(settings, text_key="back", title="Назад", callback_data="menu:more")],
        ]
    )
    await _safe_edit(callback, texts.invite_text(settings, me.username or "bot"), kb)
    await callback.answer()


@router.callback_query(F.data == "menu:help")
async def help_menu(callback: CallbackQuery, settings: Settings) -> None:
    await _safe_edit(callback, texts.help_text(settings), back_kb(settings, "menu:more"))
    await callback.answer()


@router.callback_query(F.data == "menu:exchange")
async def exchange_menu(callback: CallbackQuery, settings: Settings) -> None:
    await _safe_edit(callback, texts.exchange_soon(settings), back_kb(settings))
    await callback.answer()


@router.callback_query(F.data == "menu:security")
async def security_menu(
    callback: CallbackQuery, settings: Settings, prefs: object
) -> None:
    from app.services.prefs_service import PrefsService

    assert isinstance(prefs, PrefsService)
    p = await prefs.get(callback.from_user.id)
    await _safe_edit(
        callback,
        texts.settings_text(
            settings, hide_balance=p["hide_balance"], hide_zero=p["hide_zero"]
        ),
        back_kb(settings, "menu:more"),
    )
    await callback.answer()
