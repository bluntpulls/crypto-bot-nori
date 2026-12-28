"""Payment invoices — CryptoBot / xRocket style."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from html import escape

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.branding import asset_mark, marks
from app.bot.keyboards.menus import (
    assets_pick_kb,
    back_kb,
    collect_symbols,
    confirm_invoice_kb,
    customer_picker_symbols,
    invoice_pay_kb,
    invoices_hub_kb,
    networks_for_asset_kb,
    networks_with_symbol,
)
from app.bot.states.forms import InvoiceStates
from app.bot.ui import texts
from app.bot.ui.registry import (
    emoji_markup,
    network_display_name,
    status_emoji_key,
    status_label,
)
from app.core.config import Settings
from app.database.enums import InvoiceStatus
from app.database.repositories import NetworkRepository, UserRepository
from app.services.invoice_service import InvoiceService

router = Router(name="invoices")


async def _safe_edit(callback: CallbackQuery, text: str, markup) -> None:
    from app.bot.ui.photos import edit_caption_or_text

    await edit_caption_or_text(callback, text, markup)


def _inv_link(bot_username: str, code: str) -> str:
    return f"https://t.me/{bot_username}?start=inv_{code}"


@router.callback_query(F.data.in_({"menu:invoices", "invoice:hub"}))
async def invoices_hub(callback: CallbackQuery, settings: Settings, state: FSMContext) -> None:
    await state.clear()
    await _safe_edit(callback, texts.invoices_hub(settings), invoices_hub_kb(settings))
    await callback.answer()


@router.callback_query(F.data.in_({"invoice:create", "invoice:start"}))
async def invoice_create(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
) -> None:
    if not settings.custodial_enabled:
        await callback.answer("Нужен CUSTODIAL_ENABLED=true", show_alert=True)
        return
    await state.set_state(InvoiceStates.choosing_asset)
    networks = await NetworkRepository(session).list_active(settings.is_testnet)
    symbols = customer_picker_symbols(collect_symbols(networks))
    await _safe_edit(
        callback,
        f"{marks(settings).exchange} <b>Создать счёт</b>\n\nВыбери актив:",
        assets_pick_kb(settings, symbols, "invoice"),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("invoice:sym:"))
async def invoice_symbol(
    callback: CallbackQuery, state: FSMContext, session: AsyncSession, settings: Settings
) -> None:
    symbol = callback.data.split(":")[-1].upper()  # type: ignore[union-attr]
    if symbol not in {"USDT", "USDC"}:
        await callback.answer("Выберите USDT или USDC.", show_alert=True)
        return
    networks = await NetworkRepository(session).list_active(settings.is_testnet)
    matched = networks_with_symbol(networks, symbol)
    if not matched:
        await callback.answer("Нет сетей", show_alert=True)
        return
    await state.update_data(symbol=symbol)
    await state.set_state(InvoiceStates.choosing_network)
    await _safe_edit(
        callback,
        f"{marks(settings).exchange} <b>Создать счёт</b>\n\n"
        f"{asset_mark(settings, symbol)} <b>{symbol}</b>\n\nВыбери сеть:",
        networks_for_asset_kb(settings, matched, "invoice", symbol),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("invoice:asset:"), InvoiceStates.choosing_network)
async def invoice_asset(
    callback: CallbackQuery, state: FSMContext, session: AsyncSession, settings: Settings
) -> None:
    _, _, network_key, symbol = callback.data.split(":", 3)  # type: ignore[union-attr]
    network = await NetworkRepository(session).get_by_key(network_key)
    name = network.name if network else network_key
    await state.update_data(network_key=network_key, network_name=name, symbol=symbol)
    await state.set_state(InvoiceStates.entering_amount)
    await _safe_edit(
        callback,
        texts.invoice_amount_prompt(
            settings, symbol=symbol, network_key=network_key, network_name=name
        ),
        back_kb(settings, "invoice:create"),
    )
    await callback.answer()


@router.message(InvoiceStates.entering_amount)
async def invoice_amount(message: Message, state: FSMContext, settings: Settings) -> None:
    try:
        amount = Decimal((message.text or "").replace(",", ".").strip())
        if not amount.is_finite() or amount <= 0:
            raise InvalidOperation
    except Exception:
        await message.answer("Сумма должна быть числом больше нуля.")
        return
    data = await state.get_data()
    await state.update_data(amount=texts.format_amount(amount))
    await state.set_state(InvoiceStates.confirming)
    am = asset_mark(settings, data["symbol"])
    display_network = network_display_name(
        str(data.get("network_key") or ""),
        str(data.get("network_name") or ""),
    )
    await message.answer(
        f"{marks(settings).exchange} <b>Подтверждение счёта</b>\n\n"
        f"{am} <b>{texts.format_amount(amount)} {data['symbol']}</b>\n"
        f"{escape(display_network)}",
        reply_markup=confirm_invoice_kb(settings),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "invoice:confirm", InvoiceStates.confirming)
async def invoice_confirm(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    invoice_service: InvoiceService,
) -> None:
    data = await state.get_data()
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Нажми /start", show_alert=True)
        return
    try:
        inv = await invoice_service.create(
            user=user,
            network_key=data["network_key"],
            symbol=data["symbol"],
            amount=Decimal(str(data["amount"])),
        )
    except Exception as exc:
        await callback.answer(str(exc)[:180], show_alert=True)
        return
    me = await callback.bot.me()
    link = _inv_link(me.username or "bot", inv.code)
    network = await NetworkRepository(session).get_by_key(data["network_key"])
    await state.clear()
    await _safe_edit(
        callback,
        texts.invoice_created(
            settings,
            amount=Decimal(str(inv.amount)),
            symbol=inv.asset_symbol,
            network_name=network.name if network else data["network_key"],
            code=inv.code,
            link=link,
        ),
        back_kb(settings, "menu:invoices"),
    )
    await callback.answer("Счёт создан")


@router.callback_query(F.data == "invoice:mine")
async def invoice_mine(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    invoice_service: InvoiceService,
) -> None:
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    assert user
    rows = await invoice_service.list_for_user(user.id, limit=8)
    m = marks(settings)
    parts = [f"{m.exchange} <b>Мои счета</b>", ""]
    if not rows:
        parts.append("Пока пусто.")
    else:
        for inv in rows:
            status = status_label(inv.status)
            am = asset_mark(settings, inv.asset_symbol)
            parts.append(
                f"{am} <b>{texts.format_amount(Decimal(str(inv.amount)))} "
                f"{inv.asset_symbol}</b> · "
                f"{emoji_markup(settings, status_emoji_key(inv.status))} {status}\n"
                f"<code>{inv.code}</code>"
            )
    await _safe_edit(callback, "\n".join(parts), back_kb(settings, "menu:invoices"))
    await callback.answer()


@router.callback_query(F.data.startswith("invoice:pay:"))
async def invoice_pay(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    invoice_service: InvoiceService,
) -> None:
    code = callback.data.split(":")[-1]  # type: ignore[union-attr]
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    assert user
    inv = await invoice_service.get_by_code(code)
    if inv is None:
        await callback.answer("Счёт не найден", show_alert=True)
        return
    m = marks(settings)
    try:
        paid = await invoice_service.pay(invoice=inv, payer=user)
    except Exception as exc:
        await callback.answer(str(exc)[:180], show_alert=True)
        return
    await _safe_edit(
        callback,
        f"{m.ok} <b>Оплачено</b>\n\n"
        f"{asset_mark(settings, paid.asset_symbol)} "
        f"<b>{texts.format_amount(Decimal(str(paid.amount)))} {paid.asset_symbol}</b>",
        back_kb(settings),
    )
    await callback.answer("Готово")
    from app.database.models import User as U

    creator = await session.get(U, paid.creator_user_id)
    if creator and creator.telegram_id:
        try:
            await callback.bot.send_message(
                creator.telegram_id,
                f"{m.ok} <b>Счёт оплачен</b>\n\n"
                f"{asset_mark(settings, paid.asset_symbol)} "
                f"<b>{texts.format_amount(Decimal(str(paid.amount)))} {paid.asset_symbol}</b>\n"
                f"код · <code>{paid.code}</code>",
                parse_mode="HTML",
            )
        except Exception:
            pass


async def show_invoice(
    message: Message,
    session: AsyncSession,
    settings: Settings,
    invoice_service: InvoiceService,
    code: str,
) -> None:
    inv = await invoice_service.get_by_code(code)
    if inv is None:
        await message.answer("Счёт не найден.")
        return
    if inv.status != InvoiceStatus.ACTIVE:
        await message.answer(f"Счёт недоступен ({status_label(inv.status)}).")
        return
    network = await NetworkRepository(session).get_by_id(inv.network_id)
    await message.answer(
        texts.invoice_preview(
            settings,
            amount=Decimal(str(inv.amount)),
            symbol=inv.asset_symbol,
            network_name=network.name if network else "—",
        ),
        reply_markup=invoice_pay_kb(settings, inv.code),
        parse_mode="HTML",
    )
