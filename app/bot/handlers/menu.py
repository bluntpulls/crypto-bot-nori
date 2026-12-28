from __future__ import annotations

import time
from decimal import Decimal
from html import escape
from uuid import uuid4

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.branding import custom_emoji_id, marks
from app.bot.keyboards.menus import (
    assets_pick_kb,
    back_kb,
    customer_picker_symbols,
    history_kb,
    more_kb,
    networks_for_asset_kb,
    networks_with_symbol,
    receive_actions_kb,
    receive_wallet_picker_kb,
    settings_kb,
    sort_networks_for_symbol,
    wallet_addresses_kb,
    wallet_create_assets_kb,
    wallet_create_networks_kb,
)
from app.bot.states.forms import ReceiveStates, SecurityStates, WalletImportStates
from app.bot.ui import texts
from app.bot.ui.registry import (
    emoji_markup,
    emoji_unicode,
    network_display_name,
    status_emoji_key,
    status_label,
)
from app.core.config import Settings
from app.database.enums import TxDirection
from app.database.models import (
    Deposit,
    EthereumWithdrawalExecution,
    FinancialOperation,
    PaymentCheckClaim,
    SupportedNetwork,
    SupportedToken,
    Transaction,
    TransferQuote,
    TronDepositObservation,
    Wallet,
    WalletAddress,
)
from app.database.repositories import (
    NetworkRepository,
    TransactionRepository,
    UserRepository,
)
from app.services.balance_service import BalanceService
from app.services.financial_history import (
    deposit_display_status,
    reviewed_withdrawal_display_status,
    tron_deposit_display_status,
)
from app.services.financial_ledger_service import FinancialLedgerService
from app.services.wallet_service import WalletService, available_wallet_routes

router = Router(name="menu")


class WalletRenameStates(StatesGroup):
    waiting_name = State()


class WalletCreateStates(StatesGroup):
    choosing_asset = State()
    choosing_network = State()
    waiting_name = State()
    confirming = State()


def _display_network(network) -> str:
    return network_display_name(
        network.key,
        network.name,
        is_testnet=getattr(network, "is_testnet", None),
    )


async def _safe_edit(callback: CallbackQuery, text: str, markup) -> None:
    from app.bot.ui.photos import edit_caption_or_text

    await edit_caption_or_text(callback, text, markup)


async def _show_receive_wallets(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    from app.bot.render_async import banner_png
    from app.bot.ui.photos import _STATIC_FILE_IDS, show_static_card

    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала откройте бота командой /start.", show_alert=True)
        return
    wallets = await wallet_service.list_wallets(user.id)
    caption = (
        "Выберите кошелёк для получения средств."
        if wallets
        else "У вас пока нет кошельков. Создайте кошелёк — пополнение для этого не нужно."
    )
    png = None if "receive" in _STATIC_FILE_IDS else await banner_png(
        title="Получить",
        kind="setup",
    )
    await show_static_card(
        callback,
        key="receive",
        png=png,
        caption=caption,
        markup=receive_wallet_picker_kb(settings, wallets),
        filename="norix_receive.png",
    )


async def _show_receive_assets(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    wallet: Wallet | None = None,
) -> None:
    from app.bot.render_async import banner_png
    from app.bot.ui.photos import _STATIC_FILE_IDS, show_static_card

    networks = await NetworkRepository(session).list_active(settings.is_testnet)
    routes = available_wallet_routes(
        networks,
        settings,
        wallet_service.adapters,
    )
    if wallet is None:
        symbols = customer_picker_symbols({token.symbol for _, token in routes})
    elif wallet.network_id is not None:
        selected_route = next(
            (
                (network, token)
                for network, token in routes
                if network.id == wallet.network_id
                and token.id == wallet.asset_token_id
            ),
            None,
        )
        symbols = [selected_route[1].symbol] if selected_route is not None else []
    else:
        address_network_ids = {address.network_id for address in wallet.addresses}
        symbols = sorted(
            {
                token.symbol
                for network, token in routes
                if network.id in address_network_ids
            }
        )
    wallet_id = wallet.id if wallet is not None else None
    caption = (
        f"Получение средств · кошелёк <b>{escape(wallet.label)}</b>\n\n"
        "Выберите актив и сеть."
        if wallet is not None
        else "Выберите криптовалюту для получения."
    )
    png = None if "receive" in _STATIC_FILE_IDS else await banner_png(
        title="Получить",
        kind="setup",
    )
    await show_static_card(
        callback,
        key="receive",
        png=png,
        caption=caption,
        markup=assets_pick_kb(
            settings,
            symbols,
            "receive",
            include_tron_preview=False,
            include_tron_shasta=settings.is_testnet,
            wallet_id=wallet_id,
        ),
        filename="norix_receive.png",
    )


async def _show_receive_wallet_selection(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    state: FSMContext,
    wallet_service: WalletService,
) -> None:
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала откройте бота командой /start.", show_alert=True)
        return
    data = await state.get_data()
    symbol = data.get("symbol")
    network_name = data.get("network_name")
    if not isinstance(symbol, str) or not isinstance(network_name, str):
        await callback.answer("Выбор актива устарел.", show_alert=True)
        return
    network_key = data.get("network_key")
    network = (
        await NetworkRepository(session).get_by_key(network_key)
        if isinstance(network_key, str)
        else None
    )
    token = (
        next(
            (
                item
                for item in network.tokens
                if item.symbol.upper() == symbol.upper() and item.is_active
            ),
            None,
        )
        if network is not None
        else None
    )
    if network is None or token is None:
        await callback.answer("Выбранные актив или сеть больше недоступны.", show_alert=True)
        return
    display_network = network_display_name(
        str(network_key) if isinstance(network_key, str) else "",
        network_name,
    )
    wallets = await wallet_service.list_wallets(user.id)
    wallets = [
        wallet
        for wallet in wallets
        if (
            wallet.network_id == network.id
            and wallet.asset_token_id == token.id
            if wallet.network_id is not None
            else any(address.network_id == network.id for address in wallet.addresses)
        )
    ]
    await state.set_state(ReceiveStates.choosing_wallet)
    text = (
        f"Получение {escape(symbol)} · {escape(display_network)}\n\n"
        "Выберите кошелёк для показа адреса."
        if wallets
        else "У вас пока нет кошельков. Создайте кошелёк — пополнение для этого не нужно."
    )
    await _safe_edit(
        callback,
        text,
        receive_wallet_picker_kb(
            settings,
            wallets,
            back_callback="receive:network:back",
        ),
    )


async def _show_receive_networks(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    state: FSMContext,
    wallet_service: WalletService,
    symbol: str,
) -> None:
    networks = await NetworkRepository(session).list_active(settings.is_testnet)
    matched = sort_networks_for_symbol(
        list(
            {
                network.key: network
                for network, token in available_wallet_routes(
                    networks,
                    settings,
                    wallet_service.adapters,
                )
                if token.symbol.upper() == symbol.upper()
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
        await state.update_data(network_key=network.key, network_name=network.name)
        await _show_receive_wallet_selection(
            callback, session, settings, state, wallet_service
        )
        return
    await state.set_state(ReceiveStates.choosing_network)
    await _safe_edit(
        callback,
        texts.pick_network_prompt(settings, action="deposit", symbol=symbol),
        networks_for_asset_kb(settings, matched, "receive", symbol),
    )


async def _selected_wallet(
    user_id: int,
    wallet_service: WalletService,
) -> Wallet | None:
    wallets = await wallet_service.list_wallets(user_id)
    selected = next((wallet for wallet in wallets if wallet.is_selected), None)
    if selected is not None:
        return selected
    return wallets[0] if len(wallets) == 1 else None


def _tron_provision_error(exc: Exception) -> str:
    message = str(exc).casefold()
    if "scoped to another asset or network" in message:
        return "Выберите или создайте кошелёк TRX для сети Shasta."
    if "cooldown" in message:
        return "Подождите немного перед созданием следующего тестового адреса."
    if "limit" in message or "maximum" in message:
        return "Достигнут лимит адресов тестовой сети. Попробуйте позже."
    return "Не удалось подготовить тестовый TRON-адрес. Попробуйте позже."


@router.callback_query(F.data == "menu:more")
async def menu_more(callback: CallbackQuery, settings: Settings) -> None:
    await _safe_edit(callback, texts.more_text(settings), more_kb(settings))
    await callback.answer()


def _kb_button(
    settings: Settings | None,
    *,
    text: str,
    callback_data: str,
    emoji_key: str | None = None,
) -> InlineKeyboardButton:
    kwargs: dict = {"text": text, "callback_data": callback_data}
    if settings is not None and emoji_key:
        emoji_id = custom_emoji_id(settings, emoji_key)
        if emoji_id:
            kwargs["icon_custom_emoji_id"] = emoji_id
            kwargs["text"] = text
        else:
            kwargs["text"] = f"{emoji_unicode(emoji_key)} {text}"
    return InlineKeyboardButton(**kwargs)


def _wallets_keyboard(
    wallets: list,
    settings: Settings | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for wallet in wallets:
        mark = f"{emoji_unicode('success')} " if wallet.is_selected else ""
        rows.append([
            InlineKeyboardButton(
                text=f"{mark}{wallet.label[:55]}",
                callback_data=f"wallet:select:{wallet.id}",
            ),
            _kb_button(
                settings,
                text="Переименовать",
                callback_data=f"wallet:rename:{wallet.id}",
                emoji_key="edit",
            ),
        ])
        if wallet.status == "active":
            rows.append([
                _kb_button(
                    settings,
                    text="История",
                    callback_data=f"wallet:history:{wallet.id}",
                    emoji_key="history",
                ),
            ])
    rows.append([
        _kb_button(
            settings,
            text="Создать кошелёк",
            callback_data="wallet:create",
            emoji_key="wallet",
        ),
        _kb_button(
            settings,
            text="Импорт",
            callback_data="wallet:import",
            emoji_key="add",
        ),
    ])
    rows.append([
        _kb_button(
            settings,
            text="В меню",
            callback_data="menu:home",
            emoji_key="back",
        ),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _render_wallets(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    user_id: int,
) -> None:
    wallets = await wallet_service.list_wallets(user_id)
    if wallets:
        m = marks(settings)
        lines = [f"{m.wallet} <b>Кошельки</b>"]
        for wallet in wallets:
            selected = f"{m.ok} " if wallet.is_selected else ""
            lines.append(f"\n{selected}<b>{escape(wallet.label)}</b>")
            wallet_network = (
                await NetworkRepository(session).get_by_id(wallet.network_id)
                if wallet.network_id is not None
                else None
            )
            wallet_token = (
                next(
                    (
                        token
                        for token in wallet_network.tokens
                        if token.id == wallet.asset_token_id
                    ),
                    None,
                )
                if wallet_network is not None
                else None
            )
            if wallet_token is not None and wallet_network is not None:
                lines.append(
                    f"{escape(wallet_token.symbol)} · "
                    f"{escape(_display_network(wallet_network))}"
                )
            addresses = [
                address
                for address in wallet.addresses
                if wallet.network_id is None or address.network_id == wallet.network_id
            ]
            for address in addresses:
                network_name = (
                    _display_network(address.network)
                    if address.network is not None
                    else "Сеть"
                )
                lines.append(
                    f"{escape(network_name)} · {texts.format_code_lines(address.address)}"
                )
        text = "\n".join(lines)
    else:
        text = "У вас пока нет кошельков. Создайте первый — пополнение не требуется."
    await _safe_edit(callback, text, _wallets_keyboard(wallets, settings))


@router.callback_query(F.data == "menu:wallets")
async def menu_wallets(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала откройте бота", show_alert=True)
        return
    await _render_wallets(callback, session, settings, wallet_service, user.id)
    await callback.answer()


@router.callback_query(F.data.in_({"wallet:create", "receive:create"}))
async def wallet_create(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    state: FSMContext,
) -> None:
    return_to_receive = callback.data == "receive:create"
    await state.clear()
    await state.update_data(
        return_to_receive=return_to_receive,
        idempotency_key=f"telegram-wallet:{callback.from_user.id}:{uuid4()}",
    )
    await _prompt_wallet_create_asset(
        callback,
        session,
        settings,
        wallet_service,
        state,
    )
    await callback.answer()


async def _prompt_wallet_create_asset(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    state: FSMContext,
) -> None:
    networks = await NetworkRepository(session).list_active(settings.is_testnet)
    routes = available_wallet_routes(networks, settings, wallet_service.adapters)
    symbols = customer_picker_symbols({token.symbol for _, token in routes})
    data = await state.get_data()
    return_target = "receive:start" if data.get("return_to_receive") else "menu:wallets"
    await state.set_state(WalletCreateStates.choosing_asset)
    await state.update_data(asset_symbol=None, network_key=None, asset_token_id=None)
    m = marks(settings)
    await callback.message.answer(
        f"{m.wallet} <b>Новый кошелёк</b>\n\nВыберите актив",
        parse_mode="HTML",
        reply_markup=wallet_create_assets_kb(
            settings,
            symbols,
            back_callback=return_target,
        ),
    )


@router.callback_query(F.data.regexp(r"^wallet:create:asset:[a-z0-9]{1,12}$"))
async def wallet_create_asset(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    state: FSMContext,
) -> None:
    data = await state.get_data()
    if (
        not isinstance(data.get("return_to_receive"), bool)
        or await state.get_state() != WalletCreateStates.choosing_asset.state
    ):
        await callback.answer("Сессия создания кошелька устарела.", show_alert=True)
        return
    symbol = (callback.data or "").rsplit(":", 1)[-1].upper()
    if symbol not in {"USDT", "USDC"}:
        await callback.answer("Выберите USDT или USDC.", show_alert=True)
        return
    networks = await NetworkRepository(session).list_active(settings.is_testnet)
    routes = available_wallet_routes(networks, settings, wallet_service.adapters)
    supported_networks = {
        network.key: network
        for network, token in routes
        if token.symbol.upper() == symbol
    }
    if not supported_networks:
        await callback.answer("Для этого актива нет доступных сетей.", show_alert=True)
        return
    await state.update_data(asset_symbol=symbol, network_key=None)
    await state.set_state(WalletCreateStates.choosing_network)
    network_note = (
        " Тестовые сети только для проверки."
        if settings.is_testnet
        else ""
    )
    await callback.message.answer(
        f"{marks(settings).network} <b>{escape(symbol)}</b>\n\n"
        f"Выберите сеть.{network_note}",
        parse_mode="HTML",
        reply_markup=wallet_create_networks_kb(
            settings,
            sort_networks_for_symbol(list(supported_networks.values()), symbol),
            back_callback="wallet:create:back:assets",
        ),
    )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^wallet:create:network:[a-z0-9_]+$"))
async def wallet_create_network(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    state: FSMContext,
) -> None:
    data = await state.get_data()
    if (
        not isinstance(data.get("return_to_receive"), bool)
        or await state.get_state() != WalletCreateStates.choosing_network.state
        or not isinstance(data.get("asset_symbol"), str)
    ):
        await callback.answer("Сессия создания кошелька устарела.", show_alert=True)
        return
    network_key = (callback.data or "").rsplit(":", 1)[-1]
    networks = await NetworkRepository(session).list_active(settings.is_testnet)
    routes = available_wallet_routes(networks, settings, wallet_service.adapters)
    selected_route = next(
        (
            (network, token)
            for network, token in routes
            if network.key == network_key
            and token.symbol.upper() == data["asset_symbol"]
        ),
        None,
    )
    if selected_route is None:
        await callback.answer(
            "Эта сеть не поддерживает выбранный актив.",
            show_alert=True,
        )
        return
    network, token = selected_route
    await state.update_data(network_key=network.key)
    await state.set_state(WalletCreateStates.waiting_name)
    await callback.message.answer(
        f"Введите имя кошелька для {escape(token.symbol)} "
        f"в сети «{escape(_display_network(network))}» (1–64 символа).",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Назад",
                        callback_data="wallet:create:back:network",
                    )
                ],
                [InlineKeyboardButton(text="Отмена", callback_data="wallet:create:cancel")],
            ]
        ),
    )
    await callback.answer()


@router.callback_query(F.data == "wallet:create:back:assets")
async def wallet_create_back_to_assets(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    state: FSMContext,
) -> None:
    data = await state.get_data()
    current_state = await state.get_state()
    if (
        not isinstance(data.get("return_to_receive"), bool)
        or current_state
        not in {
            WalletCreateStates.choosing_network.state,
            WalletCreateStates.waiting_name.state,
        }
    ):
        await callback.answer("Сессия создания кошелька устарела.", show_alert=True)
        return
    await _prompt_wallet_create_asset(
        callback,
        session,
        settings,
        wallet_service,
        state,
    )
    await callback.answer()


@router.callback_query(F.data == "wallet:create:back:network")
async def wallet_create_back_to_network(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    state: FSMContext,
) -> None:
    data = await state.get_data()
    if (
        not isinstance(data.get("return_to_receive"), bool)
        or await state.get_state()
        not in {
            WalletCreateStates.waiting_name.state,
            WalletCreateStates.confirming.state,
        }
        or not isinstance(data.get("asset_symbol"), str)
    ):
        await callback.answer("Сессия создания кошелька устарела.", show_alert=True)
        return
    networks = await NetworkRepository(session).list_active(settings.is_testnet)
    routes = available_wallet_routes(networks, settings, wallet_service.adapters)
    supported = {
        network.key: network
        for network, token in routes
        if token.symbol.upper() == data["asset_symbol"]
    }
    await state.set_state(WalletCreateStates.choosing_network)
    await callback.message.answer(
        f"{marks(settings).network} <b>{escape(data['asset_symbol'])}</b>\n\n"
        "Выберите сеть",
        parse_mode="HTML",
        reply_markup=wallet_create_networks_kb(
            settings,
            sort_networks_for_symbol(
                list(supported.values()),
                data["asset_symbol"],
            ),
            back_callback="wallet:create:back:assets",
        ),
    )
    await callback.answer()


@router.callback_query(F.data == "wallet:create:cancel")
async def wallet_create_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    if not isinstance(data.get("return_to_receive"), bool):
        await callback.answer("Сессия создания кошелька устарела.", show_alert=True)
        return
    await state.clear()
    if callback.message:
        target = "receive:start" if data.get("return_to_receive") else "menu:wallets"
        await callback.message.answer(
            "Создание кошелька отменено.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="Назад", callback_data=target)]
                ]
            ),
        )
    await callback.answer("Создание кошелька отменено")


@router.message(WalletCreateStates.waiting_name, F.text, ~F.text.startswith("/"))
async def wallet_create_name(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
) -> None:
    name = (message.text or "").strip()
    if not 1 <= len(name) <= 64 or any(
        ord(character) < 32 or ord(character) == 127 for character in name
    ):
        await message.answer("Имя должно содержать от 1 до 64 символов.")
        return

    data = await state.get_data()
    network_key = data.get("network_key")
    asset_symbol = data.get("asset_symbol")
    if (
        not isinstance(data.get("return_to_receive"), bool)
        or not isinstance(network_key, str)
        or not isinstance(asset_symbol, str)
    ):
        await state.clear()
        await message.answer(
            "Выбор сети устарел. Откройте создание кошелька ещё раз.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="Кошельки", callback_data="menu:wallets")]
                ]
            ),
        )
        return
    networks = await NetworkRepository(session).list_active(settings.is_testnet)
    network = next((item for item in networks if item.key == network_key), None)
    token = (
        next(
            (
                item
                for item in network.tokens
                if item.symbol.upper() == asset_symbol.upper() and item.is_active
            ),
            None,
        )
        if network is not None
        else None
    )
    if network is None or token is None:
        await state.clear()
        target = "receive:start" if data.get("return_to_receive") else "menu:wallets"
        await message.answer(
            "Выбранная сеть больше недоступна. Начните создание кошелька заново.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="Назад", callback_data=target)]
                ]
            ),
        )
        return
    await state.update_data(wallet_name=name, asset_token_id=token.id)
    await state.set_state(WalletCreateStates.confirming)
    await message.answer(
        f"{marks(settings).wallet} <b>Создание кошелька</b>\n\n"
        f"Актив: <b>{escape(token.symbol)}</b>\n"
        f"Сеть: <b>{escape(_display_network(network))}</b>\n"
        f"Название: <b>{escape(name)}</b>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Создать кошелёк",
                        callback_data="wallet:create:confirm",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="Назад",
                        callback_data="wallet:create:back:network",
                    ),
                    InlineKeyboardButton(
                        text="Отмена",
                        callback_data="wallet:create:cancel",
                    ),
                ],
            ]
        ),
    )


@router.callback_query(F.data == "wallet:create:confirm")
async def wallet_create_confirm(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    data = await state.get_data()
    if (
        await state.get_state() != WalletCreateStates.confirming.state
        or not isinstance(data.get("return_to_receive"), bool)
        or not isinstance(data.get("network_key"), str)
        or isinstance(data.get("asset_token_id"), bool)
        or not isinstance(data.get("asset_token_id"), int)
        or not isinstance(data.get("asset_symbol"), str)
        or not isinstance(data.get("wallet_name"), str)
        or not isinstance(data.get("idempotency_key"), str)
    ):
        await callback.answer("Сессия создания кошелька устарела.", show_alert=True)
        return
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await state.clear()
        await callback.answer("Сначала откройте бота.", show_alert=True)
        return
    try:
        wallet = await wallet_service.create_wallet(
            user,
            name=data["wallet_name"],
            idempotency_key=data["idempotency_key"],
            network_key=data["network_key"],
            asset_token_id=data["asset_token_id"],
            select_new=True,
        )
        wallet = await wallet_service.get_wallet(wallet.id, user.id)
        if wallet is None:
            raise RuntimeError("Created wallet could not be reloaded")
        network = await NetworkRepository(session).get_by_key(data["network_key"])
        if network is None:
            raise RuntimeError("Created wallet network could not be reloaded")
        address = wallet_service.address_for_network(wallet, network.id)
        if address is None:
            raise RuntimeError("Created wallet address could not be reloaded")
    except (PermissionError, ValueError) as exc:
        if "already exists" in str(exc).lower():
            await state.set_state(WalletCreateStates.waiting_name)
            await callback.message.answer(
                "Кошелёк с таким именем уже есть. Введите другое имя.",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="Назад",
                                callback_data="wallet:create:back:network",
                            ),
                            InlineKeyboardButton(
                                text="Отмена",
                                callback_data="wallet:create:cancel",
                            ),
                        ]
                    ]
                ),
            )
            await callback.answer()
            return
        await state.clear()
        message = (
            "Подождите немного перед созданием следующего кошелька."
            if "cooldown" in str(exc).lower() or "rate limit" in str(exc).lower()
            else "Достигнут лимит кошельков."
            if "maximum" in str(exc).lower()
            else "Не удалось создать кошелёк. Попробуйте позже."
        )
        await callback.message.answer(message)
        await callback.answer()
        return
    except RuntimeError:
        await state.clear()
        await callback.message.answer(
            "Не удалось безопасно подготовить кошелёк. Проверьте список кошельков "
            "перед повторной попыткой."
        )
        await callback.answer()
        return
    await state.clear()
    await callback.message.answer(
        f"{marks(settings).ok} <b>Кошелёк создан</b>\n\n"
        f"{escape(data['wallet_name'])}\n"
        f"{escape(data['asset_symbol'])} · {escape(_display_network(network))}\n\n"
        f"Адрес:\n<code>{escape(address)}</code>",
        parse_mode="HTML",
        reply_markup=receive_actions_kb(
            settings,
            network_key=network.key,
            symbol=data["asset_symbol"],
            address=address,
            wallet_id=wallet.id,
        ),
    )
    await callback.answer("Кошелёк создан")


@router.callback_query(F.data.startswith("wallet:select:"))
async def wallet_select(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    try:
        wallet_id = int(callback.data.split(":")[-1])
    except (AttributeError, ValueError):
        await callback.answer("Некорректный кошелёк.", show_alert=True)
        return
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала откройте бота.", show_alert=True)
        return
    try:
        await wallet_service.select_wallet(wallet_id, user.id)
    except (LookupError, ValueError) as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await _render_wallets(callback, session, settings, wallet_service, user.id)
    await callback.answer("Кошелёк выбран")


@router.callback_query(F.data.startswith("wallet:archive:"))
async def wallet_archive(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    try:
        wallet_id = int(callback.data.split(":")[-1])
    except (AttributeError, ValueError):
        await callback.answer("Некорректный кошелёк.", show_alert=True)
        return
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала откройте бота.", show_alert=True)
        return
    try:
        await wallet_service.archive_wallet(wallet_id, user.id)
    except LookupError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await _render_wallets(callback, session, settings, wallet_service, user.id)
    await callback.answer("Кошелёк архивирован")


@router.callback_query(F.data == "menu:wallet_archive")
async def menu_wallet_archive(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала откройте бота.", show_alert=True)
        return
    wallets = [
        wallet
        for wallet in await wallet_service.list_wallets(user.id, include_archived=True)
        if wallet.status == "archived"
    ]
    if not wallets:
        await callback.answer("Архив пуст.", show_alert=True)
        return
    await _safe_edit(
        callback,
        "<b>Архив кошельков</b>\n"
        "Ключи сохранены. Восстановите кошелёк, чтобы снова пользоваться средствами.",
        _wallets_keyboard(wallets),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("wallet:unarchive:"))
async def wallet_unarchive(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    try:
        wallet_id = int(callback.data.split(":")[-1])
    except (AttributeError, ValueError):
        await callback.answer("Некорректный кошелёк.", show_alert=True)
        return
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала откройте бота.", show_alert=True)
        return
    try:
        await wallet_service.unarchive_wallet(wallet_id, user.id)
    except (LookupError, ValueError) as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await _render_wallets(callback, session, settings, wallet_service, user.id)
    await callback.answer("Кошелёк восстановлен")


@router.callback_query(F.data.regexp(r"^wallet:rename:\d+$"))
async def wallet_rename(
    callback: CallbackQuery,
    state: FSMContext,
) -> None:
    try:
        wallet_id = int(callback.data.split(":")[-1])
    except (AttributeError, ValueError):
        await callback.answer("Некорректный кошелёк.", show_alert=True)
        return
    await state.update_data(wallet_id=wallet_id)
    await state.set_state(WalletRenameStates.waiting_name)
    await callback.message.answer(
        "Введите новое имя кошелька (1–64 символа).",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="Отмена", callback_data="wallet:rename:cancel")]
            ]
        ),
    )
    await callback.answer()


@router.callback_query(F.data == "wallet:rename:cancel")
async def wallet_rename_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if callback.message:
        await callback.message.answer(
            "Переименование отменено.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="Кошельки", callback_data="menu:wallets")]
                ]
            ),
        )
    await callback.answer()


@router.message(WalletRenameStates.waiting_name)
async def wallet_rename_name(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    wallet_service: WalletService,
) -> None:
    data = await state.get_data()
    wallet_id = data.get("wallet_id")
    if isinstance(wallet_id, bool) or not isinstance(wallet_id, int) or wallet_id <= 0:
        await state.clear()
        await message.answer(
            "Сессия переименования устарела. Откройте список кошельков и попробуйте снова.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="Кошельки", callback_data="menu:wallets")]
                ]
            ),
        )
        return
    user = await UserRepository(session).get_by_telegram_id(message.from_user.id)
    if user is None:
        await state.clear()
        await message.answer("Сессия устарела. Откройте бота командой /start.")
        return
    try:
        wallet = await wallet_service.rename_wallet(
            wallet_id,
            user.id,
            message.text or "",
        )
    except (LookupError, ValueError) as exc:
        if "already exists" in str(exc).lower():
            error = "Кошелёк с таким именем уже есть. Выберите другое имя."
        else:
            error = "Имя должно содержать от 1 до 64 символов без переносов строк."
        await message.answer(error)
        return
    await state.clear()
    await message.answer(
        f"Имя кошелька обновлено: «{escape(wallet.label)}».",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="Кошельки", callback_data="menu:wallets")]
            ]
        ),
    )


@router.callback_query(F.data == "menu:balances")
async def menu_balances(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    balance_service: BalanceService,
) -> None:
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала откройте бота.", show_alert=True)
        return
    wallets = await wallet_service.list_wallets(user.id)
    if not wallets:
        await _render_wallets(callback, session, settings, wallet_service, user.id)
        await callback.answer("Сначала создайте кошелёк.")
        return
    try:
        lines = []
        total = Decimal("0")
        for wallet in wallets:
            wallet_lines = await balance_service.get_wallet_balances(wallet)
            for line in wallet_lines:
                line.wallet_label = wallet.label
                lines.append(line)
            _, wallet_total = await balance_service.get_wallet_accounting_balances(
                wallet.id
            )
            total += wallet_total
    except Exception:
        await callback.answer(
            "Не удалось получить баланс: сеть или RPC недоступны. Повторите позже.",
            show_alert=True,
        )
        return
    selected = next((wallet for wallet in wallets if wallet.is_selected), None)
    await _safe_edit(
        callback,
        texts.balances_text(
            settings,
            total,
            lines,
            wallet_name=selected.label if selected and len(wallets) == 1 else None,
        ),
        back_kb(settings),
    )
    await callback.answer()


@router.callback_query(F.data == "menu:addresses")
async def menu_addresses(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала откройте бота.", show_alert=True)
        return
    wallet = await _selected_wallet(user.id, wallet_service)
    if wallet is None:
        await _render_wallets(callback, session, settings, wallet_service, user.id)
        await callback.answer("Выберите кошелёк для просмотра адресов.")
        return
    networks = await NetworkRepository(session).list_active(settings.is_testnet)
    by_id = {n.id: n for n in networks}
    pairs: list[tuple[str, str, str]] = []
    for item in wallet.addresses:
        net = by_id.get(item.network_id)
        if net:
            pairs.append((net.key, net.name, item.address))
    pairs.sort(key=lambda p: 0 if p[0] == "solana" else 1)
    await _safe_edit(
        callback,
        texts.addresses_text(settings, pairs, wallet_name=wallet.label),
        wallet_addresses_kb(settings, pairs),
    )
    await callback.answer()


@router.callback_query(F.data == "menu:receive")
async def receive_start(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    await state.clear()
    await state.set_state(ReceiveStates.choosing_asset)
    await _show_receive_assets(callback, session, settings, wallet_service)
    await callback.answer()


@router.callback_query(F.data == "receive:start")
async def receive_wallets(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    await state.clear()
    await state.set_state(ReceiveStates.choosing_asset)
    await _show_receive_assets(callback, session, settings, wallet_service)
    await callback.answer()


@router.callback_query(F.data == "receive:wallets")
async def receive_wallet_selection(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    data = await state.get_data()
    if isinstance(data.get("network_key"), str) and isinstance(data.get("symbol"), str):
        await _show_receive_wallet_selection(
            callback, session, settings, state, wallet_service
        )
    else:
        await _show_receive_wallets(callback, session, settings, wallet_service)
    await callback.answer()


@router.callback_query(F.data == "receive:network:back")
async def receive_network_back(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    data = await state.get_data()
    symbol = data.get("symbol")
    if not isinstance(symbol, str):
        await state.clear()
        await _show_receive_assets(callback, session, settings, wallet_service)
        await callback.answer()
        return
    networks = await NetworkRepository(session).list_active(settings.is_testnet)
    matched = sort_networks_for_symbol(
        list(
            {
                network.key: network
                for network, token in available_wallet_routes(
                    networks,
                    settings,
                    wallet_service.adapters,
                )
                if token.symbol.upper() == symbol.upper()
            }.values()
        ),
        symbol,
    )
    await state.set_state(ReceiveStates.choosing_network)
    await _safe_edit(
        callback,
        texts.pick_network_prompt(settings, action="deposit", symbol=symbol),
        networks_for_asset_kb(settings, matched, "receive", symbol),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("receive:wallet:"))
async def receive_wallet_action(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    parts = (callback.data or "").split(":")
    if len(parts) < 3:
        await callback.answer("Некорректный запрос.", show_alert=True)
        return
    try:
        wallet_id = int(parts[2])
    except ValueError:
        await callback.answer("Некорректный кошелёк.", show_alert=True)
        return

    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала откройте бота командой /start.", show_alert=True)
        return
    wallet = await wallet_service.get_wallet(wallet_id, user.id)
    if wallet is None or wallet.status != "active" or not wallet.is_active:
        await callback.answer("Кошелёк не найден или архивирован.", show_alert=True)
        return

    if len(parts) == 3:
        data = await state.get_data()
        network_key = data.get("network_key")
        symbol = data.get("symbol")
        if (
            await state.get_state() == ReceiveStates.choosing_wallet.state
            and isinstance(network_key, str)
            and isinstance(symbol, str)
        ):
            try:
                await wallet_service.select_wallet(wallet_id, user.id)
            except (LookupError, ValueError) as exc:
                await callback.answer(str(exc), show_alert=True)
                return
            await _present_receive(
                callback,
                session,
                settings,
                wallet_service,
                network_key,
                symbol,
                wallet_id=wallet_id,
            )
            await callback.answer("Кошелёк выбран")
            return
        try:
            wallet = await wallet_service.select_wallet(wallet_id, user.id)
        except (LookupError, ValueError) as exc:
            await callback.answer(str(exc), show_alert=True)
            return
        await _show_receive_assets(callback, session, settings, wallet_service, wallet)
        await callback.answer("Кошелёк выбран")
        return
    action = parts[3]
    if action == "start" and len(parts) == 4:
        await _show_receive_assets(callback, session, settings, wallet_service, wallet)
        await callback.answer()
        return
    if action == "sym" and len(parts) == 5:
        await _receive_symbol_for_wallet(
            callback,
            session,
            settings,
            wallet_service,
            wallet,
            parts[4],
        )
        return
    if action == "asset" and len(parts) == 6:
        await _present_receive(
            callback,
            session,
            settings,
            wallet_service,
            parts[4],
            parts[5],
            wallet_id=wallet_id,
        )
        return
    if action == "qr" and len(parts) == 6:
        await _present_receive(
            callback,
            session,
            settings,
            wallet_service,
            parts[4],
            parts[5],
            wallet_id=wallet_id,
        )
        return
    if action == "tron" and len(parts) == 5 and parts[4] == "preview":
        await _show_tron_mainnet_unavailable(callback, settings)
        return
    if action == "tron" and len(parts) == 5 and parts[4] == "shasta":
        if not settings.is_testnet:
            await callback.answer(
                "Тестовая сеть TRON недоступна в текущем режиме.",
                show_alert=True,
            )
            return
        try:
            address = await wallet_service.provision_tron_address(wallet_id, user.id)
        except (LookupError, PermissionError, ValueError, RuntimeError) as exc:
            await callback.answer(_tron_provision_error(exc), show_alert=True)
            return
        await _show_shasta_wallet_card(
            callback.message,
            session,
            settings,
            wallet,
            address,
        )
        await callback.answer()
        return
    await callback.answer(
        "Действие устарело. Откройте «Получить» ещё раз.",
        show_alert=True,
    )


async def _show_tron_mainnet_unavailable(
    callback: CallbackQuery,
    settings: Settings,
) -> None:
    await _safe_edit(
        callback,
        f"{marks(settings).warn} <b>TRON · переводы недоступны</b>\n\n"
        "Получение и отправка USDT в этой сети пока не поддерживаются.\n"
        "Адреса тестовой среды предназначены только для проверки — не отправляйте "
        "на них реальные средства.",
        back_kb(settings, "receive:start"),
    )
    await callback.answer()


async def _show_shasta_wallet_card(
    message: Message | None,
    session: AsyncSession,
    settings: Settings,
    wallet: Wallet,
    address: str,
) -> None:
    if message is None:
        return
    deposits = await TransactionRepository(session).list_deposits_for_wallet(
        wallet.user_id,
        wallet.id,
        limit=3,
    )
    history = (
        "\n".join(
            f"· {texts.format_amount(tx.amount)} {escape(tx.asset_symbol)} · "
            f"{escape(_display_network(tx.network))} · "
            f"{escape(status_label(tx.status))} · "
            f"{texts.format_code_lines(tx.tx_hash or '—')}"
            for tx in deposits
        )
        if deposits
        else "Пока нет зачислений."
    )
    display_network = network_display_name(
        "tron_shasta",
        "TRON",
        is_testnet=True,
    )
    text = (
        f"{marks(settings).deposit} <b>Тестовый TRON-адрес</b>\n\n"
        f"Кошелёк · <b>{escape(wallet.label)}</b>\n"
        f"<b>Сеть:</b> {escape(display_network)}\n"
        "Актив · TRX · только для тестирования\n\n"
        f"Адрес\n{texts.format_code_lines(address)}\n\n"
        f"<b>История</b>\n{history}\n\n"
        "⚠️ Адрес работает только в тестовой среде. "
        "Депозиты TRX отслеживаются после подтверждения. Отправка отключена."
    )
    from app.bot.receive_card import render_receive_qr

    png = render_receive_qr(
        address=address,
        symbol="TRX · тест",
        network_name=display_network,
    )
    await message.answer_photo(
        photo=BufferedInputFile(png, filename="nori_tron_shasta.png"),
        caption=text,
        parse_mode="HTML",
        reply_markup=receive_actions_kb(
            settings,
            network_key="tron_shasta",
            symbol="TRX",
            address=address,
            wallet_id=wallet.id,
        ),
    )


async def _send_created_wallet_receive_card(
    message: Message,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    wallet: Wallet,
    network_key: str,
) -> None:
    network = await NetworkRepository(session).get_by_key(network_key)
    if network is None:
        raise RuntimeError("Created wallet network is no longer available")
    address = wallet_service.address_for_network(wallet, network.id)
    if not address:
        raise RuntimeError("Created wallet address is missing")
    if network.key == "tron_shasta":
        await _show_shasta_wallet_card(
            message,
            session,
            settings,
            wallet,
            address,
        )
        return

    symbol = network.native_symbol
    token = next((item for item in network.tokens if item.symbol == symbol), None)
    balances = await FinancialLedgerService(session).wallet_account_balances(wallet.id)
    available = sum(
        (
            amount
            for balance_network, balance_symbol, amount in balances
            if balance_network == network.key and balance_symbol.upper() == symbol.upper()
        ),
        Decimal("0"),
    )
    deposits = await TransactionRepository(session).list_deposits_for_wallet(
        wallet.user_id,
        wallet.id,
        limit=3,
    )
    deposit_history = (
        "\n".join(
            f"· {texts.format_amount(tx.amount)} {escape(tx.asset_symbol)} · "
            f"{escape(_display_network(tx.network))} · "
            f"{escape(status_label(tx.status))} · "
            f"{texts.format_code_lines(tx.tx_hash or '—')}"
            for tx in deposits
        )
        if deposits
        else "Пока нет зачислений."
    )
    caption = texts.receive_card(
        settings,
        network_key=network.key,
        network_name=network.name,
        symbol=symbol,
        address=address,
        contract=token.contract_address if token else None,
        min_amount="0.001",
        wallet_name=wallet.label,
        balance_text=f"{texts.format_amount(available)} {symbol}",
        deposit_history_text=deposit_history,
    )
    from app.bot.receive_card import render_receive_qr

    png = render_receive_qr(
        address=address,
        symbol=symbol,
        network_name=network.name,
    )
    await message.answer_photo(
        photo=BufferedInputFile(png, filename="norix_receive.png"),
        caption=caption,
        parse_mode="HTML",
        reply_markup=receive_actions_kb(
            settings,
            network_key=network.key,
            symbol=symbol,
            address=address,
            wallet_id=wallet.id,
        ),
    )


@router.callback_query(F.data == "receive:tron:preview")
async def receive_tron_preview(
    callback: CallbackQuery,
    settings: Settings,
) -> None:
    await _show_tron_mainnet_unavailable(callback, settings)


@router.callback_query(F.data.startswith("receive:sym:"))
async def receive_symbol(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    symbol = callback.data.split(":")[-1].upper()  # type: ignore[union-attr]
    if symbol not in {"USDT", "USDC"}:
        await callback.answer("Выберите USDT или USDC.", show_alert=True)
        return
    await _show_receive_networks(
        callback,
        session,
        settings,
        state,
        wallet_service,
        symbol,
    )


async def _receive_symbol_for_wallet(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    wallet: Wallet,
    symbol: str,
) -> None:
    networks = await NetworkRepository(session).list_active(settings.is_testnet)
    matched = networks_with_symbol(networks, symbol)
    if wallet.network_id is not None:
        matched = [
            network
            for network in matched
            if network.id == wallet.network_id
            and any(
                token.id == wallet.asset_token_id
                and token.symbol.upper() == symbol.upper()
                for token in network.tokens
            )
        ]
    else:
        address_network_ids = {
            address.network_id for address in wallet.addresses
        }
        matched = [
            network for network in matched if network.id in address_network_ids
        ]
    if not matched:
        await callback.answer(
            "Для этого кошелька нет доступной сети с таким активом.",
            show_alert=True,
        )
        return
    if len(matched) == 1:
        await _present_receive(
            callback,
            session,
            settings,
            wallet_service,
            matched[0].key,
            symbol,
            wallet_id=wallet.id,
        )
        return
    await _safe_edit(
        callback,
        texts.pick_network_prompt(settings, action="deposit", symbol=symbol),
        networks_for_asset_kb(
            settings,
            matched,
            "receive",
            symbol,
            wallet_id=wallet.id,
        ),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("receive:asset:"))
async def receive_asset(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    _, _, network_key, symbol = callback.data.split(":", 3)  # type: ignore[union-attr]
    network = await NetworkRepository(session).get_by_key(network_key)
    token = next(
        (
            item
            for item in (network.tokens if network else [])
            if item.symbol.upper() == symbol.upper() and item.is_active
        ),
        None,
    )
    if (
        network is None
        or not network.is_active
        or network.network_family == "tron"
        or network.is_testnet != settings.is_testnet
        or token is None
    ):
        await callback.answer("Сеть или актив недоступны.", show_alert=True)
        return
    await state.update_data(
        network_key=network.key,
        network_name=network.name,
        symbol=token.symbol,
    )
    await _show_receive_wallet_selection(
        callback, session, settings, state, wallet_service
    )


async def _present_receive(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    network_key: str,
    symbol: str,
    *,
    wallet_id: int | None = None,
) -> None:
    network = await NetworkRepository(session).get_by_key(network_key)
    if network is None:
        await callback.answer("Сеть не найдена", show_alert=True)
        return
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала откройте бота командой /start.", show_alert=True)
        return
    wallet = (
        await wallet_service.get_wallet(wallet_id, user.id)
        if wallet_id is not None
        else await _selected_wallet(user.id, wallet_service)
    )
    if wallet is None or wallet.status != "active" or not wallet.is_active:
        await _show_receive_wallets(callback, session, settings, wallet_service)
        await callback.answer("Сначала выберите кошелёк.", show_alert=True)
        return
    token = next(
        (item for item in network.tokens if item.symbol.upper() == symbol.upper()),
        None,
    )
    wallet_network_id = getattr(wallet, "network_id", None)
    if wallet_network_id is not None and (
        wallet_network_id != network.id
        or getattr(wallet, "asset_token_id", None) is None
        or token is None
        or getattr(wallet, "asset_token_id", None) != token.id
    ):
        await callback.answer(
            "Этот кошелёк предназначен для другого актива или сети.",
            show_alert=True,
        )
        return
    if not (network.key == "tron_shasta" and symbol.upper() == "TRX"):
        is_available = any(
            route_network.id == network.id
            and route_token.symbol.upper() == symbol.upper()
            for route_network, route_token in available_wallet_routes(
                await NetworkRepository(session).list_active(settings.is_testnet),
                settings,
                wallet_service.adapters,
            )
        )
        if not is_available:
            await callback.answer("Этот актив или сеть сейчас недоступны.", show_alert=True)
            return
    if network_key == "tron_shasta" and symbol.upper() in {"TRX", "USDT"}:
        if symbol.upper() == "USDT":
            await callback.answer(
                "USDT в сети TRON пока недоступен. Переводы реальных средств отключены.",
                show_alert=True,
            )
            return
        try:
            address = wallet_service.address_for_network(wallet, network.id)
            if not address:
                if not settings.is_testnet:
                    await callback.answer(
                        "Тестовая сеть TRON недоступна в текущем режиме.",
                        show_alert=True,
                    )
                    return
                address = await wallet_service.provision_tron_address(wallet.id, user.id)
        except (LookupError, PermissionError, ValueError, RuntimeError) as exc:
            await callback.answer(_tron_provision_error(exc), show_alert=True)
            return
        await _show_shasta_wallet_card(
            callback.message,
            session,
            settings,
            wallet,
            address,
        )
        await callback.answer()
        return
    address = wallet_service.address_for_network(wallet, network.id)
    if not address:
        await callback.answer("Адрес не найден", show_alert=True)
        return

    token = next((t for t in network.tokens if t.symbol == symbol), None)
    contract = token.contract_address if token else None
    min_amount = "0.1" if symbol.upper() in {"USDT", "USDC"} else "0.001"
    balances = await FinancialLedgerService(session).wallet_account_balances(wallet.id)
    available = sum(
        (
            amount
            for balance_network, balance_symbol, amount in balances
            if balance_network == network.key and balance_symbol.upper() == symbol.upper()
        ),
        Decimal("0"),
    )
    deposits = await TransactionRepository(session).list_deposits_for_wallet(
        user.id,
        wallet.id,
        limit=3,
    )
    deposit_history = (
        "\n".join(
            f"· {texts.format_amount(tx.amount)} {escape(tx.asset_symbol)} · "
            f"{escape(_display_network(tx.network))} · "
            f"{escape(status_label(tx.status))} · "
            f"{texts.format_code_lines(tx.tx_hash or '—')}"
            for tx in deposits
        )
        if deposits
        else "Пока нет зачислений."
    )
    text = texts.receive_card(
        settings,
        network_key=network.key,
        network_name=network.name,
        symbol=symbol,
        address=address,
        contract=contract,
        min_amount=min_amount,
        wallet_name=wallet.label,
        balance_text=f"{texts.format_amount(available)} {symbol}",
        deposit_history_text=deposit_history,
    )
    markup = receive_actions_kb(
        settings,
        network_key=network_key,
        symbol=symbol,
        address=address,
        wallet_id=wallet.id,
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


@router.callback_query(F.data.startswith("wallet:history:"))
async def wallet_history(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    try:
        wallet_id = int(callback.data.split(":")[-1])
    except (AttributeError, ValueError):
        await callback.answer("Некорректный кошелёк.", show_alert=True)
        return
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала откройте бота.", show_alert=True)
        return
    wallet = await wallet_service.get_wallet(wallet_id, user.id)
    if wallet is None:
        await callback.answer("Кошелёк не найден.", show_alert=True)
        return
    transactions = await TransactionRepository(session).list_for_user(
        user.id,
        limit=10,
        wallet_id=wallet.id,
    )
    if not transactions:
        text = f"<b>История · {escape(wallet.label)}</b>\n\nПока пусто."
    else:
        lines = [f"<b>История · {escape(wallet.label)}</b>"]
        for tx in transactions:
            lines.append(
                f"\n{escape(status_label(tx.status))} · {escape(str(tx.amount))} · "
                f"{escape(tx.direction.value)}"
            )
            if tx.tx_hash:
                lines.append(f"<code>{escape(tx.tx_hash)}</code>")
        text = "\n".join(lines)
    await _safe_edit(callback, text, back_kb(settings, "menu:wallets"))
    await callback.answer()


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
    offset = page * limit
    transactions = await TransactionRepository(session).list_for_user(
        user.id,
        limit=offset + limit + 1,
    )
    execution_by_transaction = {}
    if transactions:
        executions = await session.scalars(
            select(EthereumWithdrawalExecution).where(
                EthereumWithdrawalExecution.transaction_id.in_(
                    [tx.id for tx in transactions]
                )
            )
        )
        execution_by_transaction = {
            execution.transaction_id: execution for execution in executions
        }
    reviewed_rows = await session.execute(
        select(
            FinancialOperation,
            TransferQuote,
            SupportedNetwork,
            SupportedToken,
            Wallet,
            Transaction,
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
        .limit(offset + limit + 1)
    )
    reviewed_by_transaction = {}
    entries = [
        (tx.created_at, "transaction", tx)
        for tx in transactions
    ]
    tron_deposits = await session.execute(
        select(TronDepositObservation, SupportedToken, SupportedNetwork, Wallet)
        .join(
            WalletAddress,
            WalletAddress.id == TronDepositObservation.wallet_address_id,
        )
        .join(Wallet, Wallet.id == WalletAddress.wallet_id)
        .join(
            SupportedNetwork,
            SupportedNetwork.id == TronDepositObservation.network_id,
        )
        .join(
            SupportedToken,
            SupportedToken.id == TronDepositObservation.token_id,
        )
        .where(
            Wallet.user_id == user.id,
            SupportedNetwork.key == "tron_mainnet",
        )
        .order_by(TronDepositObservation.created_at.desc())
        .limit(offset + limit + 1)
    )
    for observation, token, network, wallet in tron_deposits:
        entries.append(
            (
                observation.created_at,
                "tron_deposit",
                {
                    "observation": observation,
                    "token": token,
                    "network": network,
                    "wallet": wallet,
                    "status": tron_deposit_display_status(observation.state),
                },
            )
        )
    reviewed_items = []
    for operation, quote, network, token, wallet, transaction in reviewed_rows:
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
        if transaction is not None:
            reviewed_by_transaction[transaction.id] = (status, quote, wallet)
            continue
        reviewed_items.append(
            {
                "created_at": operation.created_at,
                "amount": quote.amount,
                "symbol": token.symbol,
                "network": network,
                "wallet": wallet,
                "status": status,
                "quote": quote,
            }
        )
        entries.append((operation.created_at, "reviewed_withdrawal", reviewed_items[-1]))
    entries.sort(
        key=lambda item: item[0].timestamp() if item[0] is not None else 0,
        reverse=True,
    )
    has_more = len(entries) > offset + limit
    entries = entries[offset : offset + limit]
    displayed_transactions = [
        item[2] for item in entries if item[1] == "transaction"
    ]
    deposits_by_transaction = {}
    if displayed_transactions:
        deposit_rows = await session.scalars(
            select(Deposit).where(
                Deposit.transaction_id.in_([tx.id for tx in displayed_transactions])
            )
        )
        deposits_by_transaction = {
            deposit.transaction_id: deposit for deposit in deposit_rows
        }
    m = marks(settings)
    parts = [texts.history_header(settings), ""]
    if not entries:
        parts = [texts.history_empty(settings)]
    else:
        for _, entry_type, item in entries:
            if entry_type == "tron_deposit":
                observation = item["observation"]
                token = item["token"]
                network = item["network"]
                wallet = item["wallet"]
                status = item["status"]
                amount = Decimal(str(observation.amount_base_units)).scaleb(
                    -token.decimals
                )
                parts.append(
                    f"{m.deposit} +<b>{texts.format_amount(amount)} "
                    f"{escape(token.symbol)}</b>  "
                    f"{emoji_markup(settings, status_emoji_key(status))} "
                    f"{escape(status_label(status))}\n"
                    f"<i>Получение · {escape(wallet.label)} · "
                    f"{escape(_display_network(network))}</i>\n"
                    f"<i>Блок {observation.block_number} · "
                    f"подтверждений {observation.confirmations}</i>\n"
                    f"Хэш\n{texts.format_code_lines(observation.transaction_hash)}\n"
                )
                continue
            if entry_type == "reviewed_withdrawal":
                quote = item["quote"]
                network = item["network"]
                wallet = item["wallet"]
                status = item["status"]
                fee_details = []
                platform_fee_usd = Decimal(
                    str(getattr(quote, "platform_fee_usd", 0) or 0)
                )
                network_fee_usd = Decimal(
                    str(getattr(quote, "estimated_network_fee_usd", 0) or 0)
                )
                if platform_fee_usd > 0:
                    fee_details.append(f"комиссия сервиса ≈ ${platform_fee_usd}")
                if network_fee_usd > 0:
                    fee_details.append(f"оценка комиссии сети ≈ ${network_fee_usd}")
                fee_line = (
                    f"<i>{escape(' · '.join(fee_details))}</i>\n"
                    if fee_details
                    else ""
                )
                parts.append(
                    f"{m.withdraw} −<b>{texts.format_amount(item['amount'])} "
                    f"{escape(item['symbol'])}</b>  "
                    f"{emoji_markup(settings, status_emoji_key(status))} "
                    f"{escape(status_label(status))}\n"
                    f"<i>Отправка · {escape(wallet.label)} · "
                    f"{escape(_display_network(network))}</i>\n"
                    f"{fee_line}"
                    f"<i>{item['created_at']:%d.%m.%Y %H:%M}</i>\n"
                    f"Заявка на проверку\n"
                )
                continue

            tx = item
            if tx.direction == TxDirection.DEPOSIT:
                arrow = f"{m.deposit} +"
                direction = "Получение"
                counterpart = tx.from_address
                deposit = deposits_by_transaction.get(tx.id)
                display_status = deposit_display_status(
                    tx.status,
                    deposit.ledger_state if deposit is not None else None,
                )
            else:
                arrow = f"{m.withdraw} −"
                direction = "Отправка"
                counterpart = tx.to_address
                display_status = tx.status
            reviewed = reviewed_by_transaction.get(tx.id)
            if reviewed is not None:
                display_status, quote, reviewed_wallet = reviewed
            status_icon = emoji_markup(settings, status_emoji_key(display_status))
            tx_status_label = status_label(display_status)
            wallet_label = escape(tx.wallet.label) if tx.wallet is not None else "Кошелёк"
            if reviewed is not None:
                wallet_label = escape(reviewed_wallet.label)
            counterpart_text = (
                escape(counterpart[:10] + "…" + counterpart[-8:])
                if counterpart and len(counterpart) > 24
                else escape(counterpart) if counterpart else "—"
            )
            fee_details = []
            service_fee_usd = Decimal(
                str(getattr(tx, "service_fee_usd", 0) or 0)
            )
            network_fee_usd = getattr(tx, "network_fee_usd", None)
            if reviewed is not None:
                service_fee_usd = Decimal(
                    str(getattr(quote, "platform_fee_usd", 0) or 0)
                )
                network_fee_usd = getattr(quote, "estimated_network_fee_usd", None)
            if service_fee_usd > 0:
                fee_details.append(f"комиссия сервиса ≈ ${service_fee_usd}")
            if network_fee_usd is not None and Decimal(str(network_fee_usd)) > 0:
                fee_name = (
                    "комиссия сети"
                    if getattr(tx, "network_fee_is_actual", False)
                    else "оценка комиссии сети"
                )
                fee_details.append(f"{fee_name} ≈ ${network_fee_usd}")
            fee_line = (
                f"<i>{escape(' · '.join(fee_details))}</i>\n"
                if fee_details
                else ""
            )
            parts.append(
                f"{arrow}<b>{texts.format_amount(tx.amount)} "
                f"{escape(tx.asset_symbol)}</b>  {status_icon} {tx_status_label}\n"
                f"<i>{direction} · {wallet_label} · "
                f"{escape(_display_network(tx.network))}</i>\n"
                f"Адрес · <code>{counterpart_text}</code>\n"
                f"{fee_line}"
                f"<i>{tx.created_at:%d.%m.%Y %H:%M}</i>\n"
                + (
                    f"Хэш\n{texts.format_code_lines(tx.tx_hash)}\n"
                    if tx.tx_hash
                    else ""
                )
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
        settings_kb(settings),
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
        f"&text={quote('Залетай в NORI — удобный крипто-кошелёк')}"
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
    from app.bot.keyboards.menus import help_kb

    await _safe_edit(callback, texts.help_text(settings), help_kb(settings))
    await callback.answer()


@router.callback_query(F.data.startswith("help:"))
async def help_topic(callback: CallbackQuery, settings: Settings) -> None:
    from app.bot.keyboards.menus import help_kb

    topic = (callback.data or "").split(":", 1)[-1]
    await _safe_edit(callback, texts.help_topic_text(settings, topic), help_kb(settings))
    await callback.answer()


@router.callback_query(F.data == "menu:exchange")
async def exchange_menu(callback: CallbackQuery, settings: Settings) -> None:
    await _safe_edit(callback, texts.exchange_soon(settings), back_kb(settings))
    await callback.answer()


@router.callback_query(F.data == "menu:security")
async def security_menu(
    callback: CallbackQuery,
    settings: Settings,
    prefs: object,
    session: AsyncSession,
) -> None:
    from app.database.repositories import UserRepository
    from app.services.prefs_service import PrefsService

    assert isinstance(prefs, PrefsService)
    p = await prefs.get(callback.from_user.id)
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    pin_configured = bool(user and user.withdrawal_pin_hash)
    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Создать PIN" if not pin_configured else "Сменить PIN",
                    callback_data=(
                        "security:pin:create"
                        if not pin_configured
                        else "security:pin:reset"
                    ),
                )
            ],
            [InlineKeyboardButton(text="Назад", callback_data="menu:settings")],
        ]
    )
    await _safe_edit(
        callback,
        texts.settings_text(
            settings, hide_balance=p["hide_balance"], hide_zero=p["hide_zero"]
        ),
        markup,
    )
    await callback.answer()


@router.callback_query(F.data == "menu:cabinet")
async def menu_cabinet(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала откройте бота.", show_alert=True)
        return
    wallets = await wallet_service.list_wallets(user.id)
    pin_state = "задан" if user.withdrawal_pin_hash else "не задан"
    m = marks(settings)
    text = (
        f"{m.user} <b>Кабинет</b>\n\n"
        f"ID · <code>{user.telegram_id}</code>\n"
        f"Кошельки · <b>{len(wallets)}</b>\n"
        f"PIN · <b>{pin_state}</b>\n"
        f"Сеть · <b>{'тестовая' if settings.is_testnet else 'основная'}</b>"
    )
    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Кошельки", callback_data="menu:wallets")],
            [InlineKeyboardButton(text="Адресная книга", callback_data="menu:addressbook")],
            [InlineKeyboardButton(text="Безопасность", callback_data="menu:security")],
            [InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu:home")],
        ]
    )
    await _safe_edit(callback, text, markup)
    await callback.answer()


@router.callback_query(F.data == "wallet:import")
async def wallet_import_start(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    state: FSMContext,
) -> None:
    networks = await NetworkRepository(session).list_active(settings.is_testnet)
    if not networks:
        await callback.answer("Нет доступных сетей.", show_alert=True)
        return
    rows = [
        [
            InlineKeyboardButton(
                text=_display_network(network),
                callback_data=f"wallet:importnet:{network.key}",
            )
        ]
        for network in networks
        if network.is_testnet == settings.is_testnet
    ]
    rows.append([InlineKeyboardButton(text="Отмена", callback_data="menu:wallets")])
    await state.set_state(WalletImportStates.choosing_network)
    await _safe_edit(
        callback,
        f"{marks(settings).wallet} <b>Импорт</b>\n\n"
        "Выберите сеть. Ключ удалится из чата и сохранится в зашифрованном виде.",
        InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("wallet:importnet:"))
async def wallet_import_network(
    callback: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
) -> None:
    network_key = callback.data.split(":")[-1]
    network = await NetworkRepository(session).get_by_key(network_key)
    if network is None or not network.tokens:
        await callback.answer("Сеть недоступна.", show_alert=True)
        return
    token = next((item for item in network.tokens if item.is_active), network.tokens[0])
    await state.update_data(import_network_key=network.key, import_token_id=token.id)
    await state.set_state(WalletImportStates.entering_private_key)
    await callback.answer()
    await callback.message.answer(  # type: ignore[union-attr]
        "Отправьте приватный ключ. Сообщение будет удалено. Не пересылайте ключ никому."
    )


@router.message(WalletImportStates.entering_private_key)
async def wallet_import_key_entered(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    secret = (message.text or "").strip()
    try:
        await message.delete()
    except Exception:
        pass
    data = await state.get_data()
    network_key = data.get("import_network_key")
    token_id = data.get("import_token_id")
    user = await UserRepository(session).get_by_telegram_id(message.from_user.id)
    if user is None or not isinstance(network_key, str) or not isinstance(token_id, int):
        await state.clear()
        await message.answer("Сессия импорта устарела. Начните заново.")
        return
    try:
        wallet = await wallet_service.import_custodial_wallet(
            user,
            network_key=network_key,
            asset_token_id=token_id,
            private_key=secret,
        )
    except (PermissionError, ValueError, LookupError) as exc:
        await message.answer(f"Импорт не выполнен: {exc}")
        return
    finally:
        secret = ""
    await state.clear()
    await message.answer(f"Кошелёк «{wallet.label}» импортирован.")


@router.callback_query(F.data == "security:pin:create")
async def security_pin_create(
    callback: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
) -> None:
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала откройте бота командой /start.", show_alert=True)
        return
    if user.withdrawal_pin_hash:
        await callback.answer("Для смены PIN подтвердите текущий PIN.", show_alert=True)
        return
    await state.set_state(SecurityStates.entering_pin_create)
    await callback.answer()
    await callback.message.answer("Введите новый PIN из 4 цифр.")  # type: ignore[union-attr]


@router.callback_query(F.data == "security:pin:reset")
async def security_pin_reset(
    callback: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
) -> None:
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала откройте бота командой /start.", show_alert=True)
        return
    if not user.withdrawal_pin_hash:
        await callback.answer("Сначала создайте PIN.", show_alert=True)
        return
    await state.set_state(SecurityStates.entering_pin_reset_old)
    await callback.answer()
    await callback.message.answer("Введите текущий PIN.")  # type: ignore[union-attr]


async def _delete_pin_message(message: Message) -> None:
    try:
        await message.delete()
    except Exception:
        pass


@router.message(SecurityStates.entering_pin_create)
async def security_pin_create_entered(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    await _delete_pin_message(message)
    from app.services.withdrawal_pin_service import WithdrawalPinError, WithdrawalPinService

    pin = message.text or ""
    try:
        WithdrawalPinService.validate_pin(pin)
    except WithdrawalPinError as exc:
        await message.answer(str(exc))
        return
    user = await UserRepository(session).get_by_telegram_id(message.from_user.id)
    if user is None:
        await state.clear()
        await message.answer("Сначала откройте бота командой /start.")
        return
    if user.withdrawal_pin_hash:
        await state.clear()
        await message.answer("PIN уже настроен. Используйте смену PIN.")
        return
    from app.services.check_password import hash_check_password

    await state.update_data(pending_pin_hash=hash_check_password(pin))
    await state.set_state(SecurityStates.entering_pin_create_confirm)
    await message.answer("Повторите PIN для подтверждения.")


@router.message(SecurityStates.entering_pin_create_confirm)
async def security_pin_create_confirmed(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    await _delete_pin_message(message)
    from app.services.check_password import verify_check_password
    from app.services.withdrawal_pin_service import WithdrawalPinError, WithdrawalPinService

    data = await state.get_data()
    pending_hash = data.get("pending_pin_hash")
    pin = message.text or ""
    if not isinstance(pending_hash, str) or not verify_check_password(pin, pending_hash):
        await state.set_state(SecurityStates.entering_pin_create)
        await message.answer("PIN не совпал. Введите новый PIN из 4 цифр.")
        return
    user = await UserRepository(session).get_by_telegram_id(message.from_user.id)
    if user is None:
        await state.clear()
        await message.answer("Сначала откройте бота командой /start.")
        return
    try:
        await WithdrawalPinService(session).set_pin(user, pin)
    except WithdrawalPinError as exc:
        await message.answer(str(exc))
        return
    await state.clear()
    await message.answer("PIN сохранён.")


@router.message(SecurityStates.entering_pin_reset_old)
async def security_pin_reset_old_entered(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    await _delete_pin_message(message)
    from app.services.withdrawal_pin_service import (
        WithdrawalPinError,
        WithdrawalPinLocked,
        WithdrawalPinService,
    )

    user = await UserRepository(session).get_by_telegram_id(message.from_user.id)
    if user is None:
        await state.clear()
        await message.answer("Сначала откройте бота командой /start.")
        return
    try:
        valid = await WithdrawalPinService(session).verify_pin(user, message.text or "")
    except WithdrawalPinLocked as exc:
        await state.clear()
        await message.answer(str(exc))
        return
    except WithdrawalPinError as exc:
        await message.answer(str(exc))
        return
    if not valid:
        await message.answer("Текущий PIN неверен.")
        return
    await state.update_data(
        withdrawal_pin_reset_authorized=True,
        withdrawal_pin_reset_authorized_at=time.time(),
    )
    await state.set_state(SecurityStates.entering_pin_reset_new)
    await message.answer("Введите новый PIN из 4 цифр.")


@router.message(SecurityStates.entering_pin_reset_new)
async def security_pin_reset_new_entered(
    message: Message,
    state: FSMContext,
) -> None:
    await _delete_pin_message(message)
    from app.services.withdrawal_pin_service import WithdrawalPinError, WithdrawalPinService

    state_data = await state.get_data()
    authorized_at = state_data.get("withdrawal_pin_reset_authorized_at")
    if (
        state_data.get("withdrawal_pin_reset_authorized") is not True
        or not isinstance(authorized_at, (int, float))
        or not 0 <= time.time() - authorized_at <= 300
    ):
        await state.clear()
        await message.answer("Сессия смены PIN истекла. Начните заново.")
        return
    pin = message.text or ""
    try:
        WithdrawalPinService.validate_pin(pin)
    except WithdrawalPinError as exc:
        await message.answer(str(exc))
        return
    from app.services.check_password import hash_check_password

    await state.update_data(pending_pin_hash=hash_check_password(pin))
    await state.set_state(SecurityStates.entering_pin_reset_confirm)
    await message.answer("Повторите новый PIN.")


@router.message(SecurityStates.entering_pin_reset_confirm)
async def security_pin_reset_confirmed(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    await _delete_pin_message(message)
    from app.services.check_password import verify_check_password
    from app.services.withdrawal_pin_service import WithdrawalPinError, WithdrawalPinService

    data = await state.get_data()
    pending_hash = data.get("pending_pin_hash")
    pin = message.text or ""
    if not isinstance(pending_hash, str) or not verify_check_password(pin, pending_hash):
        await state.set_state(SecurityStates.entering_pin_reset_new)
        await message.answer("PIN не совпал. Введите новый PIN из 4 цифр.")
        return
    user = await UserRepository(session).get_by_telegram_id(message.from_user.id)
    if user is None:
        await state.clear()
        await message.answer("Сначала откройте бота командой /start.")
        return
    try:
        await WithdrawalPinService(session).set_pin(user, pin)
    except WithdrawalPinError as exc:
        await message.answer(str(exc))
        return
    await state.clear()
    await message.answer("PIN изменён.")
