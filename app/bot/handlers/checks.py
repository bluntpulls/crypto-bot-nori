"""xRocket-style payment checks: create, share, claim."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from html import escape

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultCachedPhoto,
    InlineQueryResultPhoto,
    InputTextMessageContent,
    Message,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.branding import asset_mark, marks
from app.bot.keyboards.menus import (
    back_kb,
    check_amount_kb,
    check_assets_kb,
    check_claim_kb,
    check_detail_kb,
    check_edit_restrictions_kb,
    check_expiry_kb,
    check_receive_kb,
    check_restrictions_kb,
    check_share_kb,
    check_wallet_picker_kb,
    checks_hub_kb,
    collect_check_assets,
    my_checks_kb,
    networks_for_asset_kb,
    sort_networks_for_symbol,
)
from app.bot.states.forms import CheckStates
from app.bot.ui import texts
from app.bot.ui.registry import (
    emoji_markup,
    network_display_name,
    status_emoji_key,
    status_label,
)
from app.core.config import Settings
from app.database.enums import CheckStatus
from app.database.models import Wallet
from app.database.repositories import NetworkRepository, UserRepository
from app.services.check_service import CheckService
from app.services.wallet_service import WalletService, available_wallet_routes

router = Router(name="checks")

# Bump key when check art changes so stale Telegram file_ids are not reused.
_CARD_KEY = "norix:check_card:v6:{code}"
_CARD_KEY_PREFIX = "norix:check_card:"


async def _require_check_wallet(
    session: AsyncSession,
    wallet_service: WalletService,
    *,
    user_id: int,
    network_key: str,
    symbol: str,
) -> Wallet:
    networks = NetworkRepository(session)
    network = await networks.get_by_key(network_key)
    if network is None:
        raise ValueError("Сеть не найдена")
    token = await networks.get_token(network.id, symbol)
    if token is None:
        raise ValueError("Актив не найден в выбранной сети")
    return await wallet_service.require_wallet_for_route(
        user_id,
        network_id=network.id,
        asset_token_id=token.id,
    )


async def _cache_card_file_id(redis, code: str, file_id: str) -> None:
    if redis is None:
        return
    try:
        await redis.setex(_CARD_KEY.format(code=code), 60 * 60 * 24 * 14, file_id)
    except Exception:
        pass


async def _get_card_file_id(redis, code: str) -> str | None:
    if redis is None:
        return None
    try:
        raw = await redis.get(_CARD_KEY.format(code=code))
        if raw is None:
            return None
        return raw.decode() if isinstance(raw, bytes) else str(raw)
    except Exception:
        return None


async def clear_stale_check_card_keys(redis) -> int:
    """Drop pre-v6 check card file_id keys so Telegram serves fresh art."""
    if redis is None:
        return 0
    removed = 0
    try:
        async for key in redis.scan_iter(match=f"{_CARD_KEY_PREFIX}*", count=200):
            ks = key.decode() if isinstance(key, bytes) else str(key)
            if ":v6:" in ks:
                continue
            await redis.delete(key)
            removed += 1
    except Exception:
        pass
    return removed


async def _warm_card_file_id(
    bot,
    *,
    redis,
    code: str,
    amount: Decimal,
    symbol: str,
    chat_id: int,
) -> str | None:
    """Ensure Telegram file_id exists for inline photo share (no public URL needed)."""
    existing = await _get_card_file_id(redis, code)
    if existing:
        return existing
    from app.bot.render_async import check_card_png

    png = await check_card_png(amount=amount, symbol=symbol)
    photo = BufferedInputFile(png, filename=f"norix_{code}.png")
    try:
        sent = await bot.send_photo(chat_id, photo, disable_notification=True)
    except Exception:
        return None
    file_id = sent.photo[-1].file_id if sent.photo else None
    if file_id:
        await _cache_card_file_id(redis, code, file_id)
    try:
        await sent.delete()
    except Exception:
        pass
    return file_id


async def _send_check_photo(
    *,
    message: Message,
    amount: Decimal,
    symbol: str,
    caption: str,
    markup,
    code: str,
    redis=None,
) -> Message:
    from app.bot.render_async import check_card_png

    # Prefer cached Telegram file_id — zero Pillow on repeat shares.
    cached = await _get_card_file_id(redis, code)
    if cached:
        sent = await message.answer_photo(
            cached,
            caption=caption,
            reply_markup=markup,
            parse_mode="HTML",
        )
        return sent
    png = await check_card_png(amount=amount, symbol=symbol)
    photo = BufferedInputFile(png, filename="norix_check.png")
    sent = await message.answer_photo(
        photo,
        caption=caption,
        reply_markup=markup,
        parse_mode="HTML",
    )
    if sent.photo:
        await _cache_card_file_id(redis, code, sent.photo[-1].file_id)
    return sent


async def _safe_edit(callback: CallbackQuery, text: str, markup) -> None:
    from app.bot.ui.photos import edit_caption_or_text

    await edit_caption_or_text(callback, text, markup)


def _link(bot_username: str, code: str) -> str:
    return f"https://t.me/{bot_username}?start=check_{code}"


@router.callback_query(F.data == "menu:checks")
async def checks_hub(callback: CallbackQuery, settings: Settings, state: FSMContext) -> None:
    from app.bot.render_async import banner_png
    from app.bot.ui.photos import _STATIC_FILE_IDS, show_static_card

    await state.clear()
    png = None if "checks" in _STATIC_FILE_IDS else await banner_png(title="Чеки NORI", kind="checks")
    await show_static_card(
        callback,
        key="checks",
        png=png,
        caption=texts.checks_hub(settings),
        markup=checks_hub_kb(settings),
        filename="norix_checks.png",
    )


async def _check_routes(
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> list:
    networks = await NetworkRepository(session).list_active(settings.is_testnet)
    return available_wallet_routes(networks, settings, wallet_service.adapters)


async def _matching_check_wallets(
    wallet_service: WalletService,
    user_id: int,
    *,
    network_id: int,
    asset_token_id: int,
) -> list[Wallet]:
    wallets = await wallet_service.list_wallets(user_id)
    return [
        wallet
        for wallet in wallets
        if (
            wallet.network_id == network_id
            and wallet.asset_token_id == asset_token_id
            if wallet.network_id is not None
            else any(address.network_id == network_id for address in wallet.addresses)
        )
    ]


async def _prompt_check_amount(
    callback: CallbackQuery,
    state: FSMContext,
    settings: Settings,
    *,
    network_key: str,
    network_name: str,
    symbol: str,
) -> None:
    await state.update_data(
        network_key=network_key,
        network_name=network_name,
        symbol=symbol,
        edit_code=None,
    )
    await state.set_state(CheckStates.entering_amount)
    await _safe_edit(
        callback,
        texts.check_amount_prompt(
            settings,
            symbol=symbol,
            network_key=network_key,
            network_name=network_name,
        ),
        check_amount_kb(settings, symbol=symbol),
    )


@router.callback_query(F.data.in_({"check:create", "check:start"}))
async def check_create_start(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    if not settings.custodial_enabled:
        await callback.answer("Чеки требуют CUSTODIAL_ENABLED=true", show_alert=True)
        return
    await state.clear()
    await state.set_state(CheckStates.choosing_asset)
    routes = await _check_routes(session, settings, wallet_service)
    networks = []
    seen: set[int] = set()
    supported: set[tuple[int, int]] = set()
    for network, token in routes:
        supported.add((network.id, token.id))
        if network.id not in seen:
            networks.append(network)
            seen.add(network.id)
    pairs = [
        pair
        for pair in collect_check_assets(networks, supported_route_ids=supported)
        if pair[0].upper() in {"USDT", "USDC"}
    ]
    await _safe_edit(
        callback,
        f"{marks(settings).checks} <b>Создать чек</b>\n\nВыберите актив",
        check_assets_kb(settings, pairs),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("check:sym:"))
async def check_pick_symbol(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    symbol = (callback.data or "").rsplit(":", 1)[-1].upper()
    if symbol not in {"USDT", "USDC"}:
        await callback.answer("Выберите USDT или USDC.", show_alert=True)
        return
    routes = await _check_routes(session, settings, wallet_service)
    matched = sort_networks_for_symbol(
        list(
            {
                network.key: network
                for network, token in routes
                if token.symbol.upper() == symbol
            }.values()
        ),
        symbol,
    )
    if not matched:
        await callback.answer("Нет доступных сетей для этого актива.", show_alert=True)
        return
    await state.update_data(symbol=symbol)
    if len(matched) == 1:
        network = matched[0]
        await _continue_check_network(
            callback,
            state,
            session,
            settings,
            wallet_service,
            network.key,
            symbol,
        )
        return
    await state.set_state(CheckStates.choosing_network)
    await _safe_edit(
        callback,
        texts.pick_network_prompt(settings, action="check", symbol=symbol),
        networks_for_asset_kb(settings, matched, "check", symbol),
    )
    await callback.answer()


async def _continue_check_network(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    network_key: str,
    symbol: str,
) -> None:
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала откройте бота.", show_alert=True)
        return
    network = await NetworkRepository(session).get_by_key(network_key)
    token = (
        await NetworkRepository(session).get_token(network.id, symbol)
        if network is not None
        else None
    )
    if network is None or token is None:
        await callback.answer("Сеть или актив недоступны.", show_alert=True)
        return
    wallets = await _matching_check_wallets(
        wallet_service,
        user.id,
        network_id=network.id,
        asset_token_id=token.id,
    )
    if not wallets:
        await callback.answer(
            "Сначала создайте кошелёк для этой сети и актива.",
            show_alert=True,
        )
        return
    await state.update_data(
        network_key=network.key,
        network_name=network.name,
        symbol=symbol,
    )
    if len(wallets) == 1:
        await wallet_service.select_wallet(wallets[0].id, user.id)
        await _prompt_check_amount(
            callback,
            state,
            settings,
            network_key=network.key,
            network_name=network.name,
            symbol=symbol,
        )
        await callback.answer()
        return
    await state.set_state(CheckStates.choosing_wallet)
    await _safe_edit(
        callback,
        f"{marks(settings).wallet} <b>Кошелёк для чека</b>\n\n"
        f"{escape(symbol)} · "
        f"{escape(network_display_name(network.key, network.name, is_testnet=network.is_testnet))}",
        check_wallet_picker_kb(settings, wallets),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("check:asset:"))
async def check_pick_network(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    _, _, network_key, symbol = (callback.data or "").split(":", 3)
    await _continue_check_network(
        callback,
        state,
        session,
        settings,
        wallet_service,
        network_key,
        symbol,
    )


@router.callback_query(F.data.startswith("check:wallet:"))
async def check_pick_wallet(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    try:
        wallet_id = int((callback.data or "").rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Некорректный кошелёк.", show_alert=True)
        return
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала откройте бота.", show_alert=True)
        return
    data = await state.get_data()
    network_key = data.get("network_key")
    symbol = data.get("symbol")
    if not isinstance(network_key, str) or not isinstance(symbol, str):
        await callback.answer("Сессия чека устарела.", show_alert=True)
        return
    wallet = await wallet_service.get_wallet(wallet_id, user.id)
    if wallet is None:
        await callback.answer("Кошелёк не найден.", show_alert=True)
        return
    await wallet_service.select_wallet(wallet.id, user.id)
    network = await NetworkRepository(session).get_by_key(network_key)
    await _prompt_check_amount(
        callback,
        state,
        settings,
        network_key=network_key,
        network_name=network.name if network is not None else network_key,
        symbol=symbol,
    )
    await callback.answer("Кошелёк выбран")


@router.callback_query(F.data.startswith("check:pick:"))
async def check_pick_asset(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    """Legacy one-tap asset+network callback kept for older messages."""
    _, _, network_key, symbol = callback.data.split(":", 3)  # type: ignore[union-attr]
    await _continue_check_network(
        callback,
        state,
        session,
        settings,
        wallet_service,
        network_key,
        symbol,
    )


async def _show_restrictions_hub(
    *,
    target: Message | CallbackQuery,
    state: FSMContext,
    settings: Settings,
) -> None:
    """Create hub or existing-check edit hub (CryptoBot / xRocket style)."""
    data = await state.get_data()
    await state.set_state(CheckStates.restrictions)
    edit_code = data.get("edit_code")
    if edit_code and data.get("edit_mode") == "restrictions":
        text = (
            f"{marks(settings).checks} <b>Ограничения</b>\n\n"
            f"<i>{texts.check_restrictions_summary(data)}</i>"
        )
        markup = check_edit_restrictions_kb(settings, data, edit_code)
        if isinstance(target, CallbackQuery):
            await _safe_edit(target, text, markup)
        else:
            await target.answer(text, reply_markup=markup, parse_mode="HTML")
        return

    network_key = data.get("network_key")
    symbol = data.get("symbol")
    amount = Decimal(str(data.get("amount") or "0"))
    if not network_key or not symbol:
        text = f"{marks(settings).fail} Сессия устарела. Создай чек заново."
        markup = back_kb(settings, "menu:checks")
        if isinstance(target, CallbackQuery):
            await _safe_edit(target, text, markup)
        else:
            await target.answer(text, reply_markup=markup, parse_mode="HTML")
        return
    network_name = data.get("network_name") or str(network_key).replace("_", " ").title()
    text = (
        texts.check_confirm_prompt(
            settings,
            amount=amount,
            symbol=symbol,
            network_key=network_key,
            network_name=network_name,
        )
        + f"\n\n<i>{texts.check_restrictions_summary(data)}</i>"
    )
    markup = check_restrictions_kb(settings, data)
    if isinstance(target, CallbackQuery):
        await _safe_edit(target, text, markup)
    else:
        await target.answer(text, reply_markup=markup, parse_mode="HTML")


async def _confirm_amount(
    *,
    target: Message | CallbackQuery,
    state: FSMContext,
    settings: Settings,
    amount: Decimal,
) -> None:
    data = await state.get_data()
    # Editing amount on existing check
    if data.get("edit_code") and data.get("edit_mode") == "amount":
        await state.update_data(amount=texts.format_amount(amount))
        await state.set_state(CheckStates.confirming)
        text = (
            f"{marks(settings).checks} <b>Новая сумма</b>\n\n"
            f"<b>{texts.format_amount(amount)} {data.get('symbol')}</b>\n\n"
            "Подтвердить изменение?"
        )
        markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Сохранить",
                        callback_data=f"check:saveamt:{data['edit_code']}",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="‹ Назад",
                        callback_data=f"check:view:{data['edit_code']}",
                    )
                ],
            ]
        )
        if isinstance(target, CallbackQuery):
            await _safe_edit(target, text, markup)
        else:
            await target.answer(text, reply_markup=markup, parse_mode="HTML")
        return

    network_key = data.get("network_key")
    symbol = data.get("symbol")
    if not network_key or not symbol:
        text = f"{marks(settings).fail} Сессия устарела. Создай чек заново."
        markup = back_kb(settings, "menu:checks")
        if isinstance(target, CallbackQuery):
            await _safe_edit(target, text, markup)
        else:
            await target.answer(text, reply_markup=markup, parse_mode="HTML")
        return

    await state.update_data(
        amount=texts.format_amount(amount),
        max_activations=int(data.get("max_activations") or 1),
        edit_code=None,
        edit_mode=None,
    )
    await _show_restrictions_hub(target=target, state=state, settings=settings)


@router.callback_query(F.data.startswith("check:amt:"), CheckStates.entering_amount)
async def check_amount_pick(callback: CallbackQuery, state: FSMContext, settings: Settings) -> None:
    raw = callback.data.split(":")[-1]  # type: ignore[union-attr]
    if raw == "custom":
        await _safe_edit(
            callback,
            f"{marks(settings).checks} Введи свою сумму:",
            None,
        )
        await callback.answer()
        return
    await _confirm_amount(
        target=callback, state=state, settings=settings, amount=Decimal(raw)
    )
    await callback.answer()


@router.message(CheckStates.entering_amount)
async def check_amount(message: Message, state: FSMContext, settings: Settings) -> None:
    try:
        amount = Decimal(message.text.replace(",", ".").strip())  # type: ignore[union-attr]
        if not amount.is_finite() or amount <= 0:
            raise InvalidOperation
    except Exception:
        await message.answer("Сумма должна быть числом больше нуля.")
        return
    await _confirm_amount(target=message, state=state, settings=settings, amount=amount)


@router.callback_query(F.data == "check:rest:back")
async def check_rest_back(callback: CallbackQuery, state: FSMContext, settings: Settings) -> None:
    await _show_restrictions_hub(target=callback, state=state, settings=settings)
    await callback.answer()


@router.callback_query(F.data == "check:rest:password", CheckStates.restrictions)
async def check_rest_password(callback: CallbackQuery, state: FSMContext, settings: Settings) -> None:
    await state.set_state(CheckStates.entering_password)
    await _safe_edit(
        callback,
        f"{marks(settings).checks} <b>Пароль чека</b>\n\nВведи пароль (или «-» чтобы снять):",
        back_kb(settings, "check:rest:back"),
    )
    await callback.answer()


@router.message(CheckStates.entering_password)
async def check_password_entered(message: Message, state: FSMContext, settings: Settings) -> None:
    raw = (message.text or "").strip()
    if raw in {"-", "—", "нет", "no"}:
        await state.update_data(password=None, password_changed=True)
    else:
        await state.update_data(password=raw[:64], password_changed=True)
    try:
        await message.delete()
    except Exception:
        pass
    await _show_restrictions_hub(target=message, state=state, settings=settings)


@router.callback_query(F.data == "check:rest:user", CheckStates.restrictions)
async def check_rest_user(callback: CallbackQuery, state: FSMContext, settings: Settings) -> None:
    await state.set_state(CheckStates.entering_username)
    await _safe_edit(
        callback,
        f"{marks(settings).checks} <b>Только для @username</b>\n\nВведи @user (или «-» чтобы снять):",
        back_kb(settings, "check:rest:back"),
    )
    await callback.answer()


@router.message(CheckStates.entering_username)
async def check_username_entered(message: Message, state: FSMContext, settings: Settings) -> None:
    raw = (message.text or "").strip().lstrip("@")
    if raw in {"-", "—", "нет", "no", ""}:
        await state.update_data(allowed_username=None)
    else:
        await state.update_data(allowed_username=raw.lower()[:64])
    await _show_restrictions_hub(target=message, state=state, settings=settings)


@router.callback_query(F.data == "check:rest:multi", CheckStates.restrictions)
async def check_rest_multi(callback: CallbackQuery, state: FSMContext, settings: Settings) -> None:
    await state.set_state(CheckStates.entering_activations)
    await _safe_edit(
        callback,
        f"{marks(settings).checks} <b>Мульти-чек</b>\n\nСколько активаций? (1–1000)",
        back_kb(settings, "check:rest:back"),
    )
    await callback.answer()


@router.message(CheckStates.entering_activations)
async def check_activations_entered(message: Message, state: FSMContext, settings: Settings) -> None:
    try:
        n = int((message.text or "").strip())
        if n < 1 or n > 1000:
            raise ValueError
    except Exception:
        await message.answer("Число от 1 до 1000.")
        return
    await state.update_data(max_activations=n)
    await _show_restrictions_hub(target=message, state=state, settings=settings)


@router.callback_query(F.data == "check:rest:expiry", CheckStates.restrictions)
async def check_rest_expiry(callback: CallbackQuery, state: FSMContext, settings: Settings) -> None:
    await _safe_edit(
        callback,
        f"{marks(settings).checks} <b>Срок жизни</b>",
        check_expiry_kb(settings),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("check:exp:"))
async def check_exp_pick(callback: CallbackQuery, state: FSMContext, settings: Settings) -> None:
    hours = int(callback.data.split(":")[-1])  # type: ignore[union-attr]
    await state.update_data(expires_hours=hours or None)
    await _show_restrictions_hub(target=callback, state=state, settings=settings)
    await callback.answer()


@router.callback_query(F.data == "check:rest:note", CheckStates.restrictions)
async def check_rest_note(callback: CallbackQuery, state: FSMContext, settings: Settings) -> None:
    await state.set_state(CheckStates.entering_note)
    await _safe_edit(
        callback,
        f"{marks(settings).checks} <b>Описание</b>\n\nВведи текст (или «-» чтобы снять):",
        back_kb(settings, "check:rest:back"),
    )
    await callback.answer()


@router.message(CheckStates.entering_note)
async def check_note_entered(message: Message, state: FSMContext, settings: Settings) -> None:
    raw = (message.text or "").strip()
    if raw in {"-", "—", "нет", "no"}:
        await state.update_data(note=None)
    else:
        await state.update_data(note=raw[:255])
    await _show_restrictions_hub(target=message, state=state, settings=settings)


@router.callback_query(F.data == "check:rest:channel", CheckStates.restrictions)
async def check_rest_channel(callback: CallbackQuery, state: FSMContext, settings: Settings) -> None:
    await state.set_state(CheckStates.entering_chat)
    await _safe_edit(
        callback,
        f"{marks(settings).checks} <b>Канал</b>\n\n"
        "Перешли пост из канала или введи chat id / @channel.\n"
        "Бот должен быть админом канала.\n"
        "«-» — снять ограничение.",
        back_kb(settings, "check:rest:back"),
    )
    await callback.answer()


@router.message(CheckStates.entering_chat)
async def check_chat_entered(message: Message, state: FSMContext, settings: Settings) -> None:
    raw = (message.text or "").strip()
    if raw in {"-", "—", "нет", "no"}:
        await state.update_data(required_chat_id=None)
    elif message.forward_from_chat:
        await state.update_data(required_chat_id=message.forward_from_chat.id)
    else:
        try:
            if raw.lstrip("-").isdigit():
                await state.update_data(required_chat_id=int(raw))
            else:
                chat = await message.bot.get_chat(raw)
                await state.update_data(required_chat_id=chat.id)
        except Exception:
            await message.answer("Не удалось распознать канал. Перешли пост или введи @channel / id.")
            return
    await _show_restrictions_hub(target=message, state=state, settings=settings)


@router.callback_query(F.data.startswith("check:ok:") | (F.data == "check:confirm"))
async def check_confirm(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    check_service: CheckService,
    redis: object = None,
) -> None:
    from datetime import datetime, timedelta, timezone

    data = await state.get_data()
    network_key = data.get("network_key")
    symbol = data.get("symbol")
    amount_s = data.get("amount")

    raw = callback.data or ""
    if raw.startswith("check:ok:"):
        parts = raw.split(":", 3)
        if len(parts) == 4:
            _, _, network_key, rest = parts
            if ":" in rest:
                symbol, amount_s = rest.split(":", 1)
            else:
                symbol, amount_s = rest, amount_s

    if not network_key or not symbol or not amount_s:
        await callback.answer(
            "Сессия устарела — создай чек заново через меню Чеки.",
            show_alert=True,
        )
        return

    try:
        amount = Decimal(str(amount_s).replace(",", "."))
    except Exception:
        await callback.answer("Некорректная сумма", show_alert=True)
        return

    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Пользователь не найден. Нажми /start", show_alert=True)
        return

    expires_at = None
    hours = data.get("expires_hours")
    if hours:
        expires_at = datetime.now(timezone.utc) + timedelta(hours=int(hours))

    try:
        wallet = await _require_check_wallet(
            session,
            wallet_service,
            user_id=user.id,
            network_key=network_key,
            symbol=symbol,
        )
        check = await check_service.create(
            user=user,
            wallet=wallet,
            network_key=network_key,
            symbol=symbol,
            amount=amount,
            note=data.get("note"),
            password=data.get("password"),
            allowed_username=data.get("allowed_username"),
            required_chat_id=data.get("required_chat_id"),
            max_activations=int(data.get("max_activations") or 1),
            expires_at=expires_at,
        )
    except Exception as exc:
        await callback.answer(str(exc)[:180], show_alert=True)
        return

    network = await NetworkRepository(session).get_by_key(network_key)
    me = await callback.bot.me()
    bot_user = me.username or settings.bot_username or "bot"
    if me.username:
        settings.bot_username = me.username
    link = _link(bot_user, check.code)
    amount_fmt = texts.format_amount(amount)
    await state.clear()
    try:
        await callback.message.delete()  # type: ignore[union-attr]
    except Exception:
        pass

    caption = texts.check_created(
        settings,
        amount=amount,
        symbol=check.asset_symbol,
        network_name=network.name if network else network_key,
        network_key=network_key,
        code=check.code,
        link=link,
        bot_username=bot_user,
    )
    await _send_check_photo(
        message=callback.message,  # type: ignore[arg-type]
        amount=amount,
        symbol=check.asset_symbol,
        caption=caption,
        markup=check_share_kb(
            settings,
            link=link,
            code=check.code,
            amount=amount_fmt,
            symbol=check.asset_symbol,
        ),
        code=check.code,
        redis=redis,
    )
    await callback.answer("Чек создан")


@router.callback_query(F.data == "check:mine")
async def check_mine(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    check_service: CheckService,
    state: FSMContext,
) -> None:
    from app.bot.render_async import banner_png
    from app.bot.ui.photos import replace_photo

    await state.clear()
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    assert user
    rows = await check_service.list_for_user(user.id, limit=20)
    m = marks(settings)
    parts = [
        f"{m.my_checks} <b>Мои чеки</b>",
        "",
        "Нажми на чек — открыть, изменить сумму / ограничения или удалить.",
        "",
    ]
    if not rows:
        parts.append("Пока нет чеков. Создай первый.")
    else:
        active_n = sum(1 for c in rows if c.status == CheckStatus.ACTIVE)
        parts.append(f"Активных: <b>{active_n}</b> · всего в списке: <b>{len(rows)}</b>")
    png = await banner_png(title="Мои чеки", kind="checks")
    await replace_photo(
        callback,
        png=png,
        caption="\n".join(parts),
        markup=my_checks_kb(settings, rows),
        filename="norix_my_checks.png",
    )
    await callback.answer()


def _check_detail_text(settings: Settings, check, network_name: str) -> str:
    m = marks(settings)
    am = asset_mark(settings, check.asset_symbol)
    amt = texts.format_amount(Decimal(str(check.amount)))
    rem = int(check.max_activations or 1) - int(check.activations_used or 0)
    bits = [
        f"{m.checks} <b>Чек · {amt} {check.asset_symbol}</b>",
        "",
        f"{am} {amt} {check.asset_symbol}",
        f"Сеть · {escape(network_name)}",
        f"Статус · {emoji_markup(settings, status_emoji_key(check.status))} "
        f"<b>{status_label(check.status)}</b>",
        f"Активации · <b>{check.activations_used or 0}/"
        f"{check.max_activations or 1}</b> (осталось {rem})",
        f"Код · <code>{check.code}</code>",
    ]
    if check.password:
        bits.append("Пароль · задан")
    if check.allowed_username:
        bits.append(f"Только · @{escape(check.allowed_username)}")
    if check.required_chat_id:
        bits.append("Канал · требуется подписка")
    if check.expires_at:
        bits.append(f"До · {check.expires_at:%d.%m.%Y %H:%M} UTC")
    if check.note:
        bits.append(f"Описание · {escape(check.note)}")
    return "\n".join(bits)


@router.callback_query(F.data.startswith("check:view:"))
async def check_view(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    check_service: CheckService,
    state: FSMContext,
    redis: object = None,
) -> None:
    await _open_check_detail(
        callback, session, settings, check_service, state, answer_text=None, redis=redis
    )


async def _open_check_detail(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    check_service: CheckService,
    state: FSMContext,
    *,
    answer_text: str | None = None,
    code: str | None = None,
    redis=None,
) -> None:
    await state.clear()
    code = code or callback.data.rsplit(":", 1)[-1]  # type: ignore[union-attr]
    check = await check_service.get_by_code(code)
    if check is None:
        await callback.answer("Чек не найден", show_alert=True)
        return
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None or check.creator_user_id != user.id:
        await callback.answer("Это не ваш чек", show_alert=True)
        return
    network = await NetworkRepository(session).get_by_id(check.network_id)
    caption = _check_detail_text(
        settings,
        check,
        network_display_name(
            network.key,
            network.name,
            is_testnet=getattr(network, "is_testnet", None),
        ) if network else "Сеть",
    )
    markup = check_detail_kb(settings, check.code, active=check.status == CheckStatus.ACTIVE)
    msg = callback.message
    # CryptoBot / xRocket: reopen shows the gift card again
    if check.status == CheckStatus.ACTIVE and msg is not None:
        amount = Decimal(str(check.amount))
        cached = await _get_card_file_id(redis, check.code)
        try:
            await msg.delete()
        except Exception:
            pass
        if cached:
            sent = await msg.answer_photo(
                cached, caption=caption, reply_markup=markup, parse_mode="HTML"
            )
        else:
            from app.bot.render_async import check_card_png

            png = await check_card_png(amount=amount, symbol=check.asset_symbol)
            photo = BufferedInputFile(png, filename=f"norix_{check.code}.png")
            sent = await msg.answer_photo(
                photo, caption=caption, reply_markup=markup, parse_mode="HTML"
            )
            if sent.photo:
                await _cache_card_file_id(redis, check.code, sent.photo[-1].file_id)
    else:
        await _safe_edit(callback, caption, markup)
    if answer_text is not None:
        await callback.answer(answer_text)
    else:
        await callback.answer()


@router.callback_query(F.data.startswith("check:editamt:"))
async def check_edit_amount(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    check_service: CheckService,
) -> None:
    code = callback.data.split(":")[-1]  # type: ignore[union-attr]
    check = await check_service.get_by_code(code)
    if check is None or check.status != CheckStatus.ACTIVE:
        await callback.answer("Чек нельзя изменить", show_alert=True)
        return
    network = await NetworkRepository(session).get_by_id(check.network_id)
    await state.set_state(CheckStates.entering_amount)
    await state.update_data(
        edit_code=code,
        edit_mode="amount",
        symbol=check.asset_symbol,
        network_key=network.key if network else "",
        network_name=network.name if network else "",
    )
    await _safe_edit(
        callback,
        f"{marks(settings).checks} <b>Новая сумма</b>\n\n"
        f"Сейчас: <b>{texts.format_amount(Decimal(str(check.amount)))} {check.asset_symbol}</b>\n"
        "Выбери или введи свою:",
        check_amount_kb(settings, symbol=check.asset_symbol, back=f"check:view:{code}"),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("check:saveamt:"))
async def check_save_amount(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    check_service: CheckService,
    redis: object = None,
) -> None:
    code = callback.data.split(":")[-1]  # type: ignore[union-attr]
    data = await state.get_data()
    amount_s = data.get("amount")
    if not amount_s:
        await callback.answer("Нет суммы", show_alert=True)
        return
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    assert user
    check = await check_service.get_by_code(code)
    if check is None:
        await callback.answer("Чек не найден", show_alert=True)
        return
    wallet = await wallet_service.get_wallet(check.creator_wallet_id, user.id)
    if wallet is None:
        await callback.answer("Кошелёк чека недоступен", show_alert=True)
        return
    try:
        check = await check_service.update_amount(
            check=check,
            user=user,
            wallet=wallet,
            amount=Decimal(str(amount_s)),
        )
    except Exception as exc:
        await callback.answer(str(exc)[:180], show_alert=True)
        return
    await state.clear()
    await _open_check_detail(
        callback,
        session,
        settings,
        check_service,
        state,
        answer_text="Сумма обновлена",
        code=code,
        redis=redis,
    )


@router.callback_query(F.data.startswith("check:editrest:"))
async def check_edit_restrictions(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    check_service: CheckService,
) -> None:
    code = callback.data.split(":")[-1]  # type: ignore[union-attr]
    check = await check_service.get_by_code(code)
    if check is None or check.status != CheckStatus.ACTIVE:
        await callback.answer("Чек нельзя изменить", show_alert=True)
        return
    hours = None
    if check.expires_at:
        from datetime import datetime, timezone

        delta = check.expires_at - datetime.now(timezone.utc)
        hours = max(1, int(delta.total_seconds() // 3600))
    await state.set_state(CheckStates.restrictions)
    await state.update_data(
        edit_code=code,
        edit_mode="restrictions",
        password=bool(check.password),
        password_changed=False,
        allowed_username=check.allowed_username,
        required_chat_id=check.required_chat_id,
        max_activations=int(check.max_activations or 1),
        expires_hours=hours,
        note=check.note,
        symbol=check.asset_symbol,
        amount=texts.format_amount(Decimal(str(check.amount))),
    )
    data = await state.get_data()
    await _safe_edit(
        callback,
        f"{marks(settings).checks} <b>Ограничения</b>\n\n"
        f"<i>{texts.check_restrictions_summary(data)}</i>",
        check_edit_restrictions_kb(settings, data, code),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("check:saverest:"))
async def check_save_restrictions(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    check_service: CheckService,
    redis: object = None,
) -> None:
    from datetime import datetime, timedelta, timezone

    code = callback.data.split(":")[-1]  # type: ignore[union-attr]
    data = await state.get_data()
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    assert user
    check = await check_service.get_by_code(code)
    if check is None:
        await callback.answer("Чек не найден", show_alert=True)
        return
    expires_at = None
    clear_expires = False
    hours = data.get("expires_hours")
    if hours:
        expires_at = datetime.now(timezone.utc) + timedelta(hours=int(hours))
    else:
        clear_expires = True
    try:
        await check_service.update_restrictions(
            check=check,
            user_id=user.id,
            password=data.get("password"),
            allowed_username=data.get("allowed_username"),
            required_chat_id=data.get("required_chat_id"),
            max_activations=int(data.get("max_activations") or 1),
            expires_at=expires_at,
            clear_expires=clear_expires,
            note=data.get("note"),
            set_password=bool(data.get("password_changed", False)),
            set_username=True,
            set_chat=True,
            set_note=True,
        )
    except Exception as exc:
        await callback.answer(str(exc)[:180], show_alert=True)
        return
    await state.clear()
    await _open_check_detail(
        callback,
        session,
        settings,
        check_service,
        state,
        answer_text="Сохранено",
        code=code,
        redis=redis,
    )


@router.callback_query(F.data.startswith("check:hintfwd:"))
async def check_hint_forward(callback: CallbackQuery) -> None:
    # Legacy callback — share is switch_inline now; keep soft hint
    await callback.answer("Нажми «Отправить» — выбери чат, уйдёт фото-чек.", show_alert=True)


@router.callback_query(F.data.startswith("check:sendlink:"))
async def check_send_link(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    check_service: CheckService,
) -> None:
    from urllib.parse import quote

    from app.bot.keyboards.menus import _button

    code = callback.data.split(":")[-1]  # type: ignore[union-attr]
    check = await check_service.get_by_code(code)
    if check is None:
        await callback.answer("Чек не найден", show_alert=True)
        return
    me = await callback.bot.me()
    link = _link(me.username or "bot", check.code)
    amount = texts.format_amount(Decimal(str(check.amount)))
    tip = f"Тебе чек NORI на {amount} {check.asset_symbol}"
    share = f"https://t.me/share/url?url={quote(link)}&text={quote(tip)}"
    m = marks(settings)
    am = asset_mark(settings, check.asset_symbol)
    text = (
        f"{m.invite} <b>Ссылка на чек</b>\n\n"
        f"{am} <b>{amount} {check.asset_symbol}</b>\n"
        f"{texts.format_code_lines(link)}"
    )
    await callback.message.answer(  # type: ignore[union-attr]
        text,
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [_button(settings, text_key="invite", title="Отправить другу", url=share)],
                [_button(settings, text_key="copy", title="Скопировать ссылку", copy_text=link)],
            ]
        ),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    await callback.answer("Ссылка ниже")


@router.callback_query(F.data.startswith("check:cancel:"))
async def check_cancel(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    check_service: CheckService,
    state: FSMContext,
) -> None:
    code = callback.data.split(":")[-1]  # type: ignore[union-attr]
    check = await check_service.get_by_code(code)
    if check is None:
        await callback.answer("Чек не найден", show_alert=True)
        return
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Нажми /start", show_alert=True)
        return
    try:
        await check_service.cancel(check, user.id)
    except Exception as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await callback.answer("Чек удалён")
    await check_mine(callback, session, settings, check_service, state)


async def _membership_ok(bot, chat_id: int, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        if member.status == "restricted":
            return bool(member.is_member)
        return member.status in {"creator", "administrator", "member"}
    except Exception:
        return False


async def _finish_claim(
    *,
    callback: CallbackQuery,
    settings: Settings,
    check_service: CheckService,
    check,
    user,
    password: str | None = None,
) -> None:
    m = marks(settings)
    if check.required_chat_id:
        ok = await _membership_ok(callback.bot, int(check.required_chat_id), callback.from_user.id)
        if not ok:
            err = f"{m.fail} Подпишись на канал и нажми «Получить» снова."
            try:
                if callback.message.photo:  # type: ignore[union-attr]
                    await callback.message.edit_caption(caption=err, parse_mode="HTML")  # type: ignore[union-attr]
                else:
                    await callback.message.edit_text(err, parse_mode="HTML")  # type: ignore[union-attr]
            except Exception:
                await callback.message.answer(err, parse_mode="HTML")  # type: ignore[union-attr]
            await callback.answer("Нужна подписка", show_alert=True)
            return
    try:
        claimed = await check_service.claim_after_channel_ok(
            check=check, claimer=user, password=password
        )
    except Exception as exc:
        err = f"{m.fail} {exc}"
        try:
            if callback.message.photo:  # type: ignore[union-attr]
                await callback.message.edit_caption(caption=err, parse_mode="HTML")  # type: ignore[union-attr]
            else:
                await callback.message.edit_text(err, parse_mode="HTML")  # type: ignore[union-attr]
        except Exception:
            await callback.message.answer(err, parse_mode="HTML")  # type: ignore[union-attr]
        await callback.answer()
        return
    done = texts.check_claim_status(
        settings,
        amount=Decimal(str(claimed.quote.amount)),
        symbol=claimed.check.asset_symbol,
        status=claimed.status,
    )
    try:
        if callback.message.photo:  # type: ignore[union-attr]
            await callback.message.edit_caption(caption=done, reply_markup=None, parse_mode="HTML")  # type: ignore[union-attr]
        else:
            await callback.message.edit_text(done, parse_mode="HTML")  # type: ignore[union-attr]
    except Exception:
        await callback.message.answer(done, parse_mode="HTML")  # type: ignore[union-attr]
    if claimed.status == "completed":
        try:
            from app.bot.stickers import send_brand_sticker

            await send_brand_sticker(callback.message, settings, "success")  # type: ignore[arg-type]
        except Exception:
            pass
    await callback.answer(
        "Заявка отправлена"
        if claimed.status == "pending_review"
        else "Статус выплаты обновлён"
    )


@router.callback_query(F.data.startswith("check:claim:"))
async def check_claim_btn(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    check_service: CheckService,
) -> None:
    code = callback.data.split(":")[-1]  # type: ignore[union-attr]
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    assert user
    check = await check_service.get_by_code(code)
    if check is None:
        await callback.answer("Чек не найден", show_alert=True)
        return
    m = marks(settings)

    if check.password:
        await state.set_state(CheckStates.claim_password)
        await state.update_data(claim_code=code)
        await callback.message.answer(  # type: ignore[union-attr]
            f"{m.checks} <b>Пароль чека</b>\n\nВведи пароль:",
            parse_mode="HTML",
        )
        await callback.answer()
        return

    try:
        check_service.assert_claim_gates(check=check, claimer=user, password=None)
    except ValueError as exc:
        await callback.answer(str(exc), show_alert=True)
        return

    wait_text = f"{m.wait} Активируем чек…"
    try:
        if callback.message.photo:  # type: ignore[union-attr]
            await callback.message.edit_caption(caption=wait_text, parse_mode="HTML")  # type: ignore[union-attr]
        else:
            await callback.message.edit_text(wait_text, parse_mode="HTML")  # type: ignore[union-attr]
    except Exception:
        await callback.message.answer(wait_text, parse_mode="HTML")  # type: ignore[union-attr]

    await _finish_claim(
        callback=callback,
        settings=settings,
        check_service=check_service,
        check=check,
        user=user,
        password=None,
    )


@router.message(CheckStates.claim_password)
async def check_claim_password(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    check_service: CheckService,
) -> None:
    data = await state.get_data()
    code = data.get("claim_code")
    pwd = (message.text or "").strip()
    try:
        await message.delete()
    except Exception:
        pass
    await state.clear()
    if not code:
        await message.answer("Сессия устарела. Открой чек снова.")
        return
    user = await UserRepository(session).get_by_telegram_id(message.from_user.id)  # type: ignore[union-attr]
    assert user
    check = await check_service.get_by_code(str(code))
    if check is None:
        await message.answer("Чек не найден.")
        return
    m = marks(settings)
    if check.required_chat_id:
        ok = await _membership_ok(message.bot, int(check.required_chat_id), message.from_user.id)  # type: ignore[union-attr]
        if not ok:
            await message.answer(f"{m.fail} Подпишись на канал и попробуй снова.", parse_mode="HTML")
            return
    try:
        claim = await check_service.claim_after_channel_ok(
            check=check, claimer=user, password=pwd
        )
    except Exception as exc:
        await message.answer(f"{m.fail} {exc}", parse_mode="HTML")
        return
    await message.answer(
        texts.check_claim_status(
            settings,
            amount=Decimal(str(claim.quote.amount)),
            symbol=check.asset_symbol,
            status=claim.status,
        ),
        parse_mode="HTML",
    )


async def show_claimable_check(
    message: Message,
    session: AsyncSession,
    settings: Settings,
    check_service: CheckService,
    code: str,
    redis=None,
) -> None:
    check = await check_service.get_by_code(code)
    if check is None:
        await message.answer("Чек не найден.")
        return
    if check.status != CheckStatus.ACTIVE:
        await message.answer(f"Чек недоступен ({status_label(check.status)}).")
        return
    network = await NetworkRepository(session).get_by_id(check.network_id)
    amount = Decimal(str(check.amount))
    me = await message.bot.me()
    bot_user = me.username or settings.bot_username or "bot"
    if me.username:
        settings.bot_username = me.username
    caption = texts.check_preview(
        settings,
        amount=amount,
        symbol=check.asset_symbol,
        network_name=network_display_name(
            network.key,
            network.name,
            is_testnet=getattr(network, "is_testnet", None),
        ) if network else "Сеть",
        network_key=network.key if network else "—",
        code=check.code,
        bot_username=bot_user,
    )
    file_id = await _get_card_file_id(redis, check.code)
    amount_fmt = texts.format_amount(amount)
    markup = check_claim_kb(
        settings, check.code, amount=amount_fmt, symbol=check.asset_symbol
    )
    if file_id:
        await message.answer_photo(
            file_id,
            caption=caption,
            reply_markup=markup,
            parse_mode="HTML",
        )
    else:
        await _send_check_photo(
            message=message,
            amount=amount,
            symbol=check.asset_symbol,
            caption=caption,
            markup=markup,
            code=check.code,
            redis=redis,
        )


def _parse_inline_check_code(raw: str) -> str | None:
    """Extract check code from switch_inline_query payload like `check_KRMK33CA50J8`."""
    import re

    q = (raw or "").strip()
    if not q:
        return None
    # Rare clients include "@bot check_CODE" inside the query string.
    if q.startswith("@"):
        parts = q.split(None, 1)
        q = parts[1].strip() if len(parts) > 1 else ""
    low = q.lower()
    if low.startswith("check_"):
        code = q.split("_", 1)[1].strip().upper()
        return code or None
    if re.fullmatch(r"[A-Za-z0-9]{8,16}", q):
        return q.upper()
    return None


async def _safe_inline_answer(query: InlineQuery, results: list, *, cache_time: int = 5) -> bool:
    try:
        await query.answer(results[:50], cache_time=cache_time, is_personal=True)
        return True
    except Exception:
        return False


@router.inline_query()
async def inline_check_share(
    query: InlineQuery,
    session: AsyncSession,
    settings: Settings,
    check_service: CheckService,
    wallet_service: WalletService,
    redis: object = None,
) -> None:
    import re

    from app.core.logging import get_logger

    log = get_logger(__name__)
    raw = (query.query or "").strip()
    log.info("inline_query", query=raw[:64], user_id=query.from_user.id if query.from_user else None)

    code = _parse_inline_check_code(raw)
    if code:
        check = await check_service.get_by_code(code)
        if check is None or check.status != CheckStatus.ACTIVE:
            await _safe_inline_answer(
                query,
                [
                    InlineQueryResultArticle(
                        id="gone",
                        title="Чек недоступен",
                        description="Истёк, отменён или не найден",
                        input_message_content=InputTextMessageContent(
                            message_text="Этот чек NORI больше недоступен."
                        ),
                    )
                ],
                cache_time=1,
            )
            return
        await _answer_inline_check(query, settings, check, redis)
        return

    matched = re.match(
        r"^(\d+(?:[.,]\d+)?)\s+([A-Za-z0-9]+)(?:\s+([A-Za-z0-9_]+))?$",
        raw,
    )
    if not matched or not settings.custodial_enabled or not query.from_user:
        bot = (settings.bot_username or "bot").lstrip("@")
        await _safe_inline_answer(
            query,
            [
                InlineQueryResultArticle(
                    id="hint",
                    title="Чек NORI",
                    description="10 USDT  ·  или check_CODE",
                    input_message_content=InputTextMessageContent(
                        message_text=f"Создай чек: напиши @{bot} 10 USDT"
                    ),
                )
            ],
            cache_time=1,
        )
        return

    amount = Decimal(matched.group(1).replace(",", "."))
    symbol = matched.group(2).upper()
    network_key = (matched.group(3) or "solana").lower()
    user = await UserRepository(session).get_by_telegram_id(query.from_user.id)
    if user is None:
        await _safe_inline_answer(
            query,
            [
                InlineQueryResultArticle(
                    id="start",
                    title="Открой NORI",
                    description="Сначала /start в боте",
                    input_message_content=InputTextMessageContent(
                        message_text="Открой бота NORI и нажми /start, затем создай чек."
                    ),
                )
            ],
            cache_time=1,
        )
        return
    try:
        wallet = await _require_check_wallet(
            session,
            wallet_service,
            user_id=user.id,
            network_key=network_key,
            symbol=symbol,
        )
        check = await check_service.create(
            user=user,
            wallet=wallet,
            network_key=network_key,
            symbol=symbol,
            amount=amount,
        )
    except Exception as exc:
        await _safe_inline_answer(
            query,
            [
                InlineQueryResultArticle(
                    id="err",
                    title="Не удалось создать",
                    description=str(exc)[:80],
                    input_message_content=InputTextMessageContent(message_text=str(exc)[:200]),
                )
            ],
            cache_time=1,
        )
        return
    await _answer_inline_check(query, settings, check, redis)


async def _answer_inline_check(query: InlineQuery, settings: Settings, check, redis) -> None:
    import asyncio

    from app.core.logging import get_logger

    log = get_logger(__name__)
    amount = Decimal(str(check.amount))
    amount_fmt = texts.format_amount(amount)
    bot_user = (settings.bot_username or "bot").lstrip("@")
    try:
        me = await query.bot.me()
        if me and me.username:
            bot_user = me.username
            settings.bot_username = me.username
    except Exception:
        pass
    link = _link(bot_user, check.code)
    # Inline share: Telegram adds native «с помощью @bot» above the photo.
    caption = texts.check_card_caption(
        settings,
        amount=amount,
        symbol=check.asset_symbol,
        for_receiver=True,
        bot_username=bot_user,
        include_via=False,
    )
    markup = check_receive_kb(
        settings,
        link=link,
        amount=amount_fmt,
        symbol=check.asset_symbol,
        code=None,
    )

    article = InlineQueryResultArticle(
        id=f"a{check.code}"[:64],
        title=f"Чек {amount_fmt} {check.asset_symbol}",
        description="Отправить чек NORI",
        input_message_content=InputTextMessageContent(
            message_text=texts.check_share_text(
                amount=amount_fmt,
                symbol=check.asset_symbol,
                link=link,
            ),
            disable_web_page_preview=False,
        ),
        reply_markup=markup,
    )

    # Prefer cached file_id from check creation; warm only if missing (bounded).
    file_id = await _get_card_file_id(redis, check.code)
    if not file_id and query.from_user is not None:
        try:
            file_id = await asyncio.wait_for(
                _warm_card_file_id(
                    query.bot,
                    redis=redis,
                    code=check.code,
                    amount=amount,
                    symbol=check.asset_symbol,
                    chat_id=query.from_user.id,
                ),
                timeout=4.0,
            )
        except Exception as exc:
            log.warning(
                "inline_warm_failed",
                code=check.code,
                error_category=type(exc).__name__,
            )
            file_id = None

    photo_results: list = []
    if file_id:
        photo_results.append(
            InlineQueryResultCachedPhoto(
                id=f"c{check.code}"[:64],
                photo_file_id=file_id,
                caption=caption,
                parse_mode="HTML",
                reply_markup=markup,
            )
        )

    # Fallback: public PNG URL when Mini App / tunnel is up
    base = (settings.miniapp_url or "").rstrip("/")
    origin = base[: -len("/miniapp")] if base.endswith("/miniapp") else base
    if origin and not file_id:
        photo_url = f"{origin}/check-card/{check.code}.png"
        photo_results.append(
            InlineQueryResultPhoto(
                id=f"p{check.code}"[:64],
                photo_url=photo_url,
                thumbnail_url=photo_url,
                photo_width=1080,
                photo_height=640,
                title=f"Чек {amount_fmt} {check.asset_symbol}",
                description="NORI gift check",
                caption=caption,
                parse_mode="HTML",
                reply_markup=markup,
            )
        )

    if photo_results:
        if await _safe_inline_answer(query, photo_results, cache_time=5):
            return
        log.warning("inline_photo_answer_failed", code=check.code)

    if not photo_results:
        log.warning("inline_check_no_photo", code=check.code, has_origin=bool(origin))
    if not await _safe_inline_answer(query, [article], cache_time=5):
        log.error("inline_answer_failed", code=check.code)
