from __future__ import annotations

from html import escape

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.branding import marks
from app.bot.keyboards.menus import (
    address_book_assets_kb,
    address_book_delete_kb,
    address_book_entry_kb,
    address_book_input_kb,
    address_book_networks_kb,
    address_book_root_kb,
    send_recipient_kb,
)
from app.bot.states.forms import AddressBookStates, SendStates
from app.bot.ui.registry import network_display_name
from app.bot.ui.texts import format_code_lines
from app.core.config import Settings
from app.database.models import SavedRecipient, SupportedNetwork, SupportedToken
from app.database.repositories import NetworkRepository, UserRepository
from app.services.address_book_service import AddressBookService

router = Router(name="address_book")
type Target = CallbackQuery | Message


def _display_network(network: SupportedNetwork) -> str:
    return network_display_name(
        network.key,
        network.name,
        is_testnet=getattr(network, "is_testnet", None),
    )


async def _present(
    target: Target, text: str, markup: InlineKeyboardMarkup | None = None
) -> None:
    if isinstance(target, Message):
        await target.answer(text, reply_markup=markup, parse_mode="HTML")
        return
    from app.bot.ui.photos import edit_caption_or_text

    await edit_caption_or_text(target, text, markup)


def _entry_text(
    settings: Settings,
    recipient: SavedRecipient,
    network: SupportedNetwork,
    token: SupportedToken,
) -> str:
    m = marks(settings)
    return (
        f"{m.address} <b>{escape(recipient.name)}</b>\n\n"
        f"<b>Актив:</b> {escape(token.symbol)}\n"
        f"<b>Сеть:</b> {escape(_display_network(network))}\n"
        f"<b>Адрес:</b>\n{format_code_lines(recipient.address)}"
    )


async def _show_root(
    target: Target,
    session: AsyncSession,
    settings: Settings,
    user_id: int,
    *,
    search: str | None = None,
    search_results: bool = False,
) -> None:
    entries = await AddressBookService(session, settings).list_for_user(
        user_id, search=search, limit=11
    )
    has_more = len(entries) > 10
    entries = entries[:10]
    if not entries:
        text = (
            "Совпадений не найдено."
            if search_results
            else "Адресная книга пуста. Добавьте получателя, чтобы выбирать его при отправке."
        )
    else:
        m = marks(settings)
        heading = (
            f"{m.search} <b>Результаты поиска</b>\n\n"
            if search_results
            else f"{m.address} <b>Адресная книга</b>\n\n"
        )
        text = heading + "\n".join(
            f"• <b>{escape(recipient.name)}</b> · "
            f"{escape(token.symbol)} / "
            f"{escape(_display_network(network))}\n"
            f"  {format_code_lines(recipient.address)}"
            for recipient, network, token in entries
        )
        if has_more:
            text += "\n\nПоказаны первые 10 записей. Используйте поиск для остальных."
    rows = [
        (recipient.id, recipient.name, token.symbol, network.name)
        for recipient, network, token in entries
    ]
    await _present(
        target,
        text,
        address_book_root_kb(settings, rows, search_results=search_results),
    )


async def _send_picker(
    target: Target,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    user_id: int,
    *,
    note: str | None = None,
) -> bool:
    data = await state.get_data()
    if not data.get("addressbook_return_to_send"):
        return False
    network_key = data.get("network_key")
    symbol = data.get("symbol")
    if not isinstance(network_key, str) or not isinstance(symbol, str):
        await state.clear()
        await _present(target, "Сессия отправки устарела. Начните отправку заново.")
        return True
    network = await NetworkRepository(session).get_by_key(network_key)
    token = next(
        (
            item
            for item in (network.tokens if network else [])
            if item.symbol.upper() == symbol.upper() and item.is_active
        ),
        None,
    )
    if network is None or token is None:
        await state.clear()
        await _present(target, "Сеть или актив больше недоступны. Начните отправку заново.")
        return True
    entries = await AddressBookService(session, settings).list_for_user(
        user_id,
        network_id=network.id,
        token_id=token.id,
        limit=20,
    )
    saved = [
        (recipient.id, recipient.name, asset.symbol, entry_network.name)
        for recipient, entry_network, asset in entries
    ]
    await state.update_data(addressbook_return_to_send=False)
    await state.set_state(SendStates.choosing_recipient)
    text = note or (
        f"Получатель · {escape(symbol)} / "
        f"{escape(_display_network(network))}\n\n"
        "Выберите сохранённый адрес или введите новый."
    )
    await _present(
        target,
        text,
        send_recipient_kb(settings, saved_recipients=saved),
    )
    return True


@router.callback_query(F.data == "menu:addressbook")
async def address_book_start(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
) -> None:
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала откройте бота командой /start.", show_alert=True)
        return
    await state.clear()
    await _show_root(callback, session, settings, user.id)
    await callback.answer()


@router.callback_query(F.data == "addressbook:start")
async def address_book_return_root(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
) -> None:
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала откройте бота командой /start.", show_alert=True)
        return
    if await _send_picker(callback, state, session, settings, user.id):
        await callback.answer()
        return
    await state.clear()
    await _show_root(callback, session, settings, user.id)
    await callback.answer()


@router.callback_query(F.data == "addressbook:add")
async def address_book_add(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
) -> None:
    await state.clear()
    networks = await NetworkRepository(session).list_active(settings.is_testnet)
    networks = [
        network
        for network in networks
        if network.network_family != "tron" and network.tokens
    ]
    await state.set_state(AddressBookStates.choosing_network)
    await _present(
        callback,
        "Выберите сеть получателя:",
        address_book_networks_kb(settings, networks),
    )
    await callback.answer()


@router.callback_query(F.data == "addressbook:add:send", SendStates.choosing_recipient)
async def address_book_add_from_send(
    callback: CallbackQuery,
    state: FSMContext,
    settings: Settings,
) -> None:
    data = await state.get_data()
    if not isinstance(data.get("network_key"), str) or not isinstance(data.get("symbol"), str):
        await callback.answer("Сначала выберите актив и сеть.", show_alert=True)
        return
    await state.update_data(addressbook_return_to_send=True)
    await state.set_state(AddressBookStates.entering_name)
    await _present(
        callback,
        "Введите имя получателя для адресной книги:",
        address_book_input_kb(settings),
    )
    await callback.answer()


@router.callback_query(
    F.data.startswith("addressbook:network:"),
    AddressBookStates.choosing_network,
)
async def address_book_choose_network(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
) -> None:
    network_key = (callback.data or "").removeprefix("addressbook:network:")
    network = await NetworkRepository(session).get_by_key(network_key)
    if (
        network is None
        or not network.is_active
        or network.network_family == "tron"
        or network.is_testnet != settings.is_testnet
    ):
        await callback.answer("Сеть недоступна.", show_alert=True)
        return
    from app.bot.keyboards.menus import _active_tokens

    tokens = _active_tokens(network)
    if not tokens:
        await callback.answer("Для этой сети нет доступных активов.", show_alert=True)
        return
    await state.update_data(network_key=network.key)
    await state.set_state(AddressBookStates.choosing_asset)
    await _present(
        callback,
        f"Выберите актив в сети "
        f"{escape(_display_network(network))}:",
        address_book_assets_kb(settings, network.key, tokens),
    )
    await callback.answer()


@router.callback_query(F.data == "addressbook:network:back")
async def address_book_network_back(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
) -> None:
    networks = await NetworkRepository(session).list_active(settings.is_testnet)
    networks = [
        network
        for network in networks
        if network.network_family != "tron" and network.tokens
    ]
    await state.set_state(AddressBookStates.choosing_network)
    await _present(
        callback,
        "Выберите сеть получателя:",
        address_book_networks_kb(settings, networks),
    )
    await callback.answer()


@router.callback_query(
    F.data.regexp(r"^addressbook:asset:[a-z0-9_]+:[A-Za-z0-9]+$"),
    AddressBookStates.choosing_asset,
)
async def address_book_choose_asset(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
) -> None:
    _, _, network_key, symbol = callback.data.split(":", 3)  # type: ignore[union-attr]
    network = await NetworkRepository(session).get_by_key(network_key)
    if network is None or network.is_testnet != settings.is_testnet:
        await callback.answer("Сеть недоступна.", show_alert=True)
        return
    token = next(
        (
            item
            for item in network.tokens
            if item.symbol.upper() == symbol.upper()
            and item.is_active
            and (item.kind.value == "native" or item.contract_address)
        ),
        None,
    )
    if token is None:
        await callback.answer("Актив недоступен в этой сети.", show_alert=True)
        return
    await state.update_data(network_key=network.key, symbol=token.symbol)
    await state.set_state(AddressBookStates.entering_name)
    await _present(
        callback,
        "Введите имя получателя:",
        address_book_input_kb(settings),
    )
    await callback.answer()


@router.message(AddressBookStates.entering_name)
async def address_book_receive_name(
    message: Message, state: FSMContext, settings: Settings
) -> None:
    name = (message.text or "").strip()
    if not name or len(name) > 64 or any(ord(char) < 32 for char in name):
        await message.answer(
            "Имя должно содержать от 1 до 64 печатных символов.",
            reply_markup=address_book_input_kb(settings),
        )
        return
    await state.update_data(addressbook_name=name)
    await state.set_state(AddressBookStates.entering_address)
    await message.answer(
        "Введите адрес получателя. Он будет проверен для выбранной сети.",
        reply_markup=address_book_input_kb(settings),
    )


@router.message(AddressBookStates.entering_address)
async def address_book_receive_address(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
) -> None:
    data = await state.get_data()
    network_key = data.get("network_key")
    symbol = data.get("symbol")
    name = data.get("addressbook_name")
    if not all(isinstance(value, str) and value for value in (network_key, symbol, name)):
        await state.clear()
        await message.answer("Сессия адресной книги истекла. Начните заново.")
        return
    user = (
        await UserRepository(session).get_by_telegram_id(message.from_user.id)
        if message.from_user
        else None
    )
    if user is None:
        await state.clear()
        await message.answer("Не удалось определить пользователя.")
        return
    try:
        await AddressBookService(session, settings).add(
            user_id=user.id,
            network_key=network_key,
            symbol=symbol,
            name=name,
            address=message.text or "",
        )
    except (LookupError, ValueError) as exc:
        await message.answer(
            f"{escape(str(exc))}\n\nВведите корректный адрес:",
            reply_markup=address_book_input_kb(settings),
            parse_mode="HTML",
        )
        return
    if await _send_picker(
        message,
        state,
        session,
        settings,
        user.id,
        note=f"Получатель <b>{escape(name)}</b> сохранён. Выберите его или другого получателя.",
    ):
        return
    await state.clear()
    await _show_root(message, session, settings, user.id)


@router.callback_query(F.data.regexp(r"^addressbook:open:\d+$"))
async def address_book_open(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
) -> None:
    recipient_id = int(callback.data.rsplit(":", 1)[1])  # type: ignore[union-attr]
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Пользователь не найден.", show_alert=True)
        return
    entries = await AddressBookService(session, settings).list_for_user(
        user.id, limit=100
    )
    entry = next((row for row in entries if row[0].id == recipient_id), None)
    if entry is None:
        await callback.answer("Получатель не найден.", show_alert=True)
        return
    recipient, network, token = entry
    await _present(
        callback,
        _entry_text(settings, recipient, network, token),
        address_book_entry_kb(
            settings,
            recipient.id,
            address=recipient.address,
        ),
    )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^addressbook:rename:\d+$"))
async def address_book_rename_start(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
) -> None:
    recipient_id = int(callback.data.rsplit(":", 1)[1])  # type: ignore[union-attr]
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None or await AddressBookService(
        session, settings
    ).get_owned(user.id, recipient_id) is None:
        await callback.answer("Получатель не найден.", show_alert=True)
        return
    await state.clear()
    await state.update_data(addressbook_recipient_id=recipient_id)
    await state.set_state(AddressBookStates.renaming)
    await _present(callback, "Введите новое имя получателя:", address_book_input_kb(settings))
    await callback.answer()


@router.callback_query(F.data.regexp(r"^addressbook:edit-address:\d+$"))
async def address_book_edit_address_start(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
) -> None:
    recipient_id = int(callback.data.rsplit(":", 1)[1])  # type: ignore[union-attr]
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None or await AddressBookService(
        session, settings
    ).get_owned(user.id, recipient_id) is None:
        await callback.answer("Получатель не найден.", show_alert=True)
        return
    await state.clear()
    await state.update_data(addressbook_recipient_id=recipient_id)
    await state.set_state(AddressBookStates.editing_address)
    await _present(
        callback,
        "Введите новый адрес. Он будет проверен для исходной сети и актива.",
        address_book_input_kb(settings),
    )
    await callback.answer()


@router.message(AddressBookStates.renaming)
async def address_book_rename(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
) -> None:
    data = await state.get_data()
    recipient_id = data.get("addressbook_recipient_id")
    if not isinstance(recipient_id, int):
        await state.clear()
        await message.answer("Сессия изменения имени истекла.")
        return
    user = (
        await UserRepository(session).get_by_telegram_id(message.from_user.id)
        if message.from_user
        else None
    )
    if user is None:
        await state.clear()
        await message.answer("Не удалось определить пользователя.")
        return
    try:
        recipient = await AddressBookService(session, settings).rename(
            user_id=user.id,
            recipient_id=recipient_id,
            name=message.text or "",
        )
    except (LookupError, ValueError) as exc:
        await message.answer(
            escape(str(exc)),
            parse_mode="HTML",
            reply_markup=address_book_input_kb(settings),
        )
        return
    await state.clear()
    await _show_root(message, session, settings, user.id)
    await message.answer(f"Имя «{escape(recipient.name)}» сохранено.", parse_mode="HTML")


@router.message(AddressBookStates.editing_address)
async def address_book_update_address(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
) -> None:
    data = await state.get_data()
    recipient_id = data.get("addressbook_recipient_id")
    if not isinstance(recipient_id, int):
        await state.clear()
        await message.answer("Сессия изменения адреса истекла.")
        return
    user = (
        await UserRepository(session).get_by_telegram_id(message.from_user.id)
        if message.from_user
        else None
    )
    if user is None:
        await state.clear()
        await message.answer("Не удалось определить пользователя.")
        return
    try:
        await AddressBookService(session, settings).update_address(
            user_id=user.id,
            recipient_id=recipient_id,
            address=message.text or "",
        )
    except (LookupError, ValueError) as exc:
        await message.answer(
            escape(str(exc)),
            parse_mode="HTML",
            reply_markup=address_book_input_kb(settings),
        )
        return
    await state.clear()
    await _show_root(message, session, settings, user.id)


@router.callback_query(F.data.regexp(r"^addressbook:delete:\d+$"))
async def address_book_delete_start(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
) -> None:
    recipient_id = int(callback.data.rsplit(":", 1)[1])  # type: ignore[union-attr]
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    recipient = (
        await AddressBookService(session, settings).get_owned(user.id, recipient_id)
        if user
        else None
    )
    if recipient is None:
        await callback.answer("Получатель не найден.", show_alert=True)
        return
    await _present(
        callback,
        f"Удалить получателя <b>{escape(recipient.name)}</b> из адресной книги?",
        address_book_delete_kb(settings, recipient_id),
    )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^addressbook:delete-confirm:\d+$"))
async def address_book_delete_confirm(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
) -> None:
    recipient_id = int(callback.data.rsplit(":", 1)[1])  # type: ignore[union-attr]
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None or not await AddressBookService(session, settings).delete(
        user_id=user.id, recipient_id=recipient_id
    ):
        await callback.answer("Получатель не найден.", show_alert=True)
        return
    await _show_root(callback, session, settings, user.id)
    await callback.answer("Получатель удалён.")


@router.callback_query(F.data == "addressbook:search")
async def address_book_search_start(
    callback: CallbackQuery, state: FSMContext, settings: Settings
) -> None:
    await state.clear()
    await state.set_state(AddressBookStates.searching)
    await _present(
        callback,
        "Введите имя или часть имени получателя:",
        address_book_input_kb(settings),
    )
    await callback.answer()


@router.message(AddressBookStates.searching)
async def address_book_search(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
) -> None:
    query = (message.text or "").strip()
    if not query:
        await message.answer(
            "Введите текст для поиска.",
            reply_markup=address_book_input_kb(settings),
        )
        return
    user = (
        await UserRepository(session).get_by_telegram_id(message.from_user.id)
        if message.from_user
        else None
    )
    if user is None:
        await state.clear()
        await message.answer("Не удалось определить пользователя.")
        return
    await state.clear()
    await _show_root(
        message,
        session,
        settings,
        user.id,
        search=query,
        search_results=True,
    )


@router.callback_query(F.data == "addressbook:back")
async def address_book_back(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
) -> None:
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Пользователь не найден.", show_alert=True)
        return
    data = await state.get_data()
    if data.get("addressbook_return_to_send"):
        if await _send_picker(callback, state, session, settings, user.id):
            await callback.answer()
            return
    await state.clear()
    await _show_root(callback, session, settings, user.id)
    await callback.answer()
