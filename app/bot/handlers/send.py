from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from html import escape
from typing import Literal

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.branding import marks
from app.bot.keyboards.menus import (
    assets_pick_kb,
    customer_picker_symbols,
    networks_for_asset_kb,
    send_cancel_kb,
    send_recipient_kb,
    send_wallet_picker_kb,
    sort_networks_for_symbol,
    transfer_quote_review_kb,
)
from app.bot.states.forms import SendStates
from app.bot.ui import texts
from app.bot.ui.registry import emoji_unicode, network_display_name
from app.core.config import Settings
from app.core.redis import get_redis
from app.database.enums import AssetKind
from app.database.models import (
    SupportedNetwork,
    SupportedToken,
    TransferQuote,
    TronWithdrawalIntent,
    User,
)
from app.database.repositories import NetworkRepository, UserRepository, WalletRepository
from app.services.address_book_service import AddressBookService
from app.services.price_service import PriceService
from app.services.transfer_quote_service import (
    TransferQuoteIntegrityError,
    TransferQuoteService,
    TransferQuoteUnavailable,
)
from app.services.wallet_service import WalletService, available_wallet_routes

router = Router(name="send")

_REVIEWED_TESTNET_IDENTITIES: dict[str, tuple[str, int, str]] = {
    "ethereum": ("evm", 11155111, "ETH"),
    "arbitrum": ("evm", 421614, "ETH"),
    "base": ("evm", 84532, "ETH"),
    "bsc": ("evm", 97, "BNB"),
    "polygon": ("evm", 80002, "POL"),
    "solana": ("solana", 103, "SOL"),
}


def _supports_reviewed_withdrawal_route(
    network: SupportedNetwork | None,
    token: SupportedToken | None,
    fee_token: SupportedToken | None,
    settings: Settings,
) -> bool:
    if (
        network is None
        or token is None
        or fee_token is None
        or not settings.is_testnet
        or fee_token.network_id != network.id
        or not fee_token.is_active
        or fee_token.symbol.upper() != "USDT"
        or fee_token.decimals != 6
    ):
        return False
    expected = _REVIEWED_TESTNET_IDENTITIES.get(network.key)
    if (
        expected is None
        or (network.network_family, network.chain_id, network.native_symbol.upper())
        != expected
        or not network.is_active
        or not network.is_testnet
        or not token.is_active
        or token.network_id != network.id
        or token.kind == AssetKind.TRC20
    ):
        return False
    if network.key == "solana":
        return (
            token.kind == AssetKind.NATIVE
            and token.symbol.upper() == "SOL"
            and token.contract_address is None
        )
    if token.kind == AssetKind.NATIVE:
        return (
            token.symbol.upper() == network.native_symbol.upper()
            and token.contract_address is None
        )
    return (
        token.kind == AssetKind.ERC20
        and isinstance(token.contract_address, str)
        and bool(token.contract_address.strip())
    )


async def _safe_edit(callback: CallbackQuery, text: str, markup=None) -> None:
    from app.bot.ui.photos import edit_caption_or_text

    await edit_caption_or_text(callback, text, markup)


async def _show_send_assets(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    from app.bot.render_async import banner_png
    from app.bot.ui.photos import _STATIC_FILE_IDS, show_static_card

    networks = await NetworkRepository(session).list_active(settings.is_testnet)
    symbols = customer_picker_symbols(
        {
            token.symbol
            for _, token in available_wallet_routes(
                networks,
                settings,
                wallet_service.adapters,
            )
        }
    )
    png = None if "send" in _STATIC_FILE_IDS else await banner_png(
        title="Отправить",
        kind="setup",
    )
    await show_static_card(
        callback,
        key="send",
        png=png,
        caption=texts.pick_asset_prompt(settings, action="withdraw"),
        markup=assets_pick_kb(
            settings,
            symbols,
            "send",
            include_tron_preview=False,
        ),
        filename="norix_send_pick.png",
    )


async def _show_send_wallets(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await _safe_edit(
            callback,
            "Сначала запусти бота командой /start.",
            send_cancel_kb(settings),
        )
        return
    wallets = await wallet_service.list_wallets(user.id)
    data = await state.get_data()
    network_key = data.get("network_key")
    symbol = data.get("symbol")
    if isinstance(network_key, str) and isinstance(symbol, str):
        network = await NetworkRepository(session).get_by_key(network_key)
        token = next(
            (
                item
                for item in (network.tokens if network is not None else [])
                if item.symbol.upper() == symbol.upper() and item.is_active
            ),
            None,
        )
        if network is None or token is None:
            wallets = []
        else:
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
    await state.set_state(SendStates.choosing_wallet)
    await _safe_edit(
        callback,
        "Выберите исходный кошелёк:",
        send_wallet_picker_kb(settings, wallets),
    )


async def _show_send_recipients(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    user_id: int,
) -> None:
    data = await state.get_data()
    network_key = data.get("network_key")
    symbol = data.get("symbol")
    if not isinstance(network_key, str) or not isinstance(symbol, str):
        await state.clear()
        await _safe_edit(
            callback,
            "Сессия отправки устарела. Начните заново.",
            send_cancel_kb(settings),
        )
        return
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
        await _safe_edit(callback, "Сеть или актив больше недоступны.", send_cancel_kb(settings))
        return
    display_network = network_display_name(
        network.key,
        network.name,
        is_testnet=getattr(network, "is_testnet", None),
    )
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
    await state.set_state(SendStates.choosing_recipient)
    await _safe_edit(
        callback,
        f"Получатель · {escape(symbol)} / "
        f"{escape(display_network)}\n\n"
        "Выберите сохранённый адрес или введите новый.",
        send_recipient_kb(settings, saved_recipients=saved),
    )


def _quote_recipient_address(payload: dict) -> str | None:
    recipient = payload.get("recipient")
    if not isinstance(recipient, dict) or recipient.get("type") != "address":
        return None
    address = recipient.get("address")
    return str(address) if isinstance(address, str) and address else None


def _quote_review_text(
    payload: dict,
    *,
    recipient_label: str | None = None,
    source_wallet_name: str | None = None,
    source_address: str | None = None,
    network_name: str | None = None,
    withdrawal_status: str | None = None,
    transaction_id: str | None = None,
) -> str:
    recipient = recipient_label or payload["recipient"].get(
        "address",
        "Пользователь NORI",
    )
    recipient_text = str(recipient)
    if recipient_label and " · " in recipient_text:
        recipient_name, recipient_address = recipient_text.rsplit(" · ", 1)
        recipient_html = (
            f"<b>{escape(recipient_name)}</b>\n"
            f"{texts.format_code_lines(recipient_address)}"
        )
    elif recipient_text.startswith("@"):
        recipient_html = escape(recipient_text)
    elif _quote_recipient_address(payload):
        recipient_html = texts.format_code_lines(recipient_text)
    else:
        recipient_html = escape(recipient_text)
    debits = "\n".join(
        f"• {escape(item['amount'])} {escape(item['asset'])}"
        for item in payload["total_debit_by_asset"]
    )
    network_fee = payload["network_fee"]
    network_amount = (
        f"{network_fee['amount']} {network_fee['asset']}"
        if network_fee["asset"]
        else "—"
    )
    maximum_network_amount = (
        f"{network_fee['maximum_amount']} {network_fee['asset']}"
        if network_fee.get("maximum_amount") and network_fee["asset"]
        else None
    )
    expires_at = escape(
        datetime.fromisoformat(payload["expires_at"]).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    )
    execution_status = payload.get("execution_status")
    transaction_payload = payload.get("transaction")
    has_transaction = isinstance(transaction_payload, dict)
    if payload["operation_type"] == "ledger_transfer" and execution_status == "completed":
        heading = f"{emoji_unicode('fee')} <b>Внутренний перевод · ЗАЧИСЛЕН</b>"
        footer = "<b>Проводка сохранена в финансовом журнале.</b>"
    elif payload["status"] == "expired":
        if payload["operation_type"] == "withdrawal":
            heading = f"{emoji_unicode('fee')} <b>Квота вывода · ИСТЕКЛА</b>"
            footer = "<b>Квота истекла. Вывод не выполнялся.</b>"
        else:
            heading = f"{emoji_unicode('fee')} <b>Квота перевода · ИСТЕКЛА</b>"
            footer = "<b>Квота истекла. Перевод не выполнялся.</b>"
    elif payload["operation_type"] == "ledger_transfer":
        heading = f"{emoji_unicode('fee')} <b>Внутренний перевод · ОЖИДАЕТ ПОДТВЕРЖДЕНИЯ</b>"
        footer = (
            "<b>Подтверждение выполнит внутреннюю журнальную проводку.</b>\n"
            "Глобальный финансовый шлюз приложения пока блокирует исполнение."
        )
    elif execution_status == "completed":
        heading = f"{emoji_unicode('fee')} <b>Вывод · ЗАВЕРШЁН</b>"
        footer = "<b>Сеть подтвердила транзакцию; комиссия учтена.</b>"
    elif execution_status == "failed":
        heading = f"{emoji_unicode('fee')} <b>Вывод · НЕ ВЫПОЛНЕН</b>"
        footer = "<b>Вывод завершился ошибкой; резерв комиссии освобождён.</b>"
    elif execution_status == "manual_review":
        heading = f"{emoji_unicode('fee')} <b>Вывод · ТРЕБУЕТ СВЕРКИ</b>"
        footer = (
            "<b>Результат отправки неоднозначен.</b> Не повторяйте вывод; "
            "транзакция проверяется по сохранённой идентичности."
        )
    elif execution_status == "pending_review":
        heading = f"{emoji_unicode('fee')} <b>Вывод · ОЖИДАЕТ ПРОВЕРКИ</b>"
        footer = (
            "<b>Заявка передана администратору.</b> Средства зарезервированы; "
            "транзакция не отправлена."
        )
    elif execution_status == "processing" or has_transaction:
        heading = f"{emoji_unicode('fee')} <b>Вывод · ОЖИДАЕТ ПОДТВЕРЖДЕНИЯ</b>"
        footer = (
            "<b>Вывод сохранён и ожидает проверки сети.</b> "
            "Комиссия будет окончательно учтена после подтверждения."
        )
    else:
        heading = f"{emoji_unicode('fee')} <b>Квота вывода · ОЖИДАЕТ ПОДТВЕРЖДЕНИЯ</b>"
        footer = (
            "<b>Это только расчёт.</b> Финансовое исполнение приложения отключено; "
            "средства не зарезервированы и транзакция не отправлена."
        )
    lines = [f"{heading}\n\n"]
    display_network = network_display_name(
        str(payload["network"]),
        network_name or str(payload["network"]),
    )
    if source_wallet_name:
        source_value = f"<b>{escape(source_wallet_name)}</b>"
        if source_address:
            source_value += f" · {texts.format_code_lines(source_address)}"
        lines.append(f"Кошелёк отправителя: {source_value}\n")
    lines.extend(
        [
            f"<b>Получатель</b>\n{recipient_html}\n\n",
            f"Сеть · <b>{escape(display_network)}</b>\n",
            f"Актив · <b>{escape(payload['asset'])}</b>\n",
            f"Отправляешь · <b>{escape(payload['amount'])} "
            f"{escape(payload['asset'])}</b>\n",
            f"Получит · <b>{escape(payload['recipient_amount'])} "
            f"{escape(payload['asset'])}</b>\n\n",
            "<b>Комиссии</b>\n",
            f"Сервис · <b>{escape(payload['platform_fee']['amount'])} "
            f"{escape(payload['platform_fee']['asset'])}</b> "
            f"(≈ ${escape(payload['platform_fee']['usd'])})\n",
            f"Сеть · <b>{escape(network_amount)}</b> "
            f"(≈ ${escape(network_fee['usd'])})\n",
        ]
    )
    if maximum_network_amount:
        lines.append(
            f"Максимальная комиссия сети · <b>{escape(maximum_network_amount)}</b>\n"
        )
    lines.extend(
        [
            f"\n<b>Общий расход</b>\n{debits}\n",
            f"Эквивалент · <b>${escape(payload['total_cost_usd'])}</b>\n",
            f"Квота действует до · {expires_at}\n\n",
        ]
    )
    if withdrawal_status:
        lines.append(f"Статус вывода: <b>{escape(withdrawal_status)}</b>\n")
    if transaction_id:
        lines.append(
            f"Хэш транзакции\n{texts.format_code_lines(transaction_id)}\n"
        )
    lines.append(footer)
    return "".join(lines)


@router.callback_query(F.data.in_({"menu:send", "send:start"}))
async def send_start(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    from app.bot.ui.photos import ack

    await ack(callback)
    if not settings.custodial_enabled:
        await _safe_edit(
            callback,
            "Отправка временно отключена.",
            send_cancel_kb(settings),
        )
        return
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await _safe_edit(
            callback,
            "Сначала запусти бота командой /start.",
            send_cancel_kb(settings),
        )
        return
    await state.clear()
    await state.set_state(SendStates.choosing_asset)
    await _show_send_assets(callback, session, settings, wallet_service)


@router.callback_query(F.data.startswith("send:wallet:"), SendStates.choosing_wallet)
async def send_wallet_select(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    try:
        wallet_id = int((callback.data or "").split(":")[-1])
    except ValueError:
        await callback.answer("Некорректный кошелёк.", show_alert=True)
        return
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала запусти бота командой /start.", show_alert=True)
        return
    wallet = await wallet_service.get_wallet(wallet_id, user.id)
    if wallet is None or wallet.status != "active" or not wallet.is_active:
        await callback.answer("Кошелёк не найден или архивирован.", show_alert=True)
        return
    data = await state.get_data()
    if not data.get("tron_preview") and getattr(wallet, "network_id", None) is not None:
        network_key = data.get("network_key")
        symbol = data.get("symbol")
        network = (
            await NetworkRepository(session).get_by_key(network_key)
            if isinstance(network_key, str)
            else None
        )
        token = next(
            (
                item
                for item in (network.tokens if network is not None else [])
                if item.symbol.upper() == str(symbol).upper()
            ),
            None,
        )
        if (
            network is None
            or token is None
            or getattr(wallet, "network_id", None) != network.id
            or getattr(wallet, "asset_token_id", None) != token.id
        ):
            await callback.answer(
                "Этот кошелёк предназначен для другого актива или сети.",
                show_alert=True,
            )
            return
    try:
        await wallet_service.select_wallet(wallet_id, user.id)
    except (LookupError, ValueError) as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await state.update_data(wallet_id=wallet_id)
    data = await state.get_data()
    if data.get("tron_preview"):
        await state.set_state(SendStates.entering_address)
        await _safe_edit(
            callback,
            "TRON · только предварительный расчёт.\n"
            "Выводы, подписание и отправка транзакций отключены.\n\n"
            "Введите TRON-адрес получателя:",
            send_cancel_kb(settings),
        )
    else:
        await _show_send_recipients(callback, state, session, settings, user.id)
    await callback.answer("Кошелёк выбран")


@router.callback_query(F.data.startswith("send:wallet:"))
async def send_wallet_select_expired(callback: CallbackQuery) -> None:
    await callback.answer(
        "Выбор кошелька устарел. Нажмите «Отправить» и начните заново.",
        show_alert=True,
    )


@router.callback_query(F.data.startswith("send:sym:"), SendStates.choosing_asset)
async def send_symbol(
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
                if token.symbol.upper() == symbol
            }.values()
        ),
        symbol,
    )
    if not matched:
        await callback.answer("Нет сетей для этого актива", show_alert=True)
        return
    await state.update_data(symbol=symbol)
    await state.set_state(SendStates.choosing_network)
    await _safe_edit(
        callback,
        texts.pick_network_prompt(settings, action="withdraw", symbol=symbol),
        networks_for_asset_kb(settings, matched, "send", symbol),
    )
    await callback.answer()


@router.callback_query(F.data == "send:tron:preview")
async def start_tron_withdrawal_preview(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    await callback.answer()
    network = await NetworkRepository(session).get_by_key("tron_mainnet")
    if network is None or network.is_active:
        await _safe_edit(
            callback,
            "Предпросмотр TRON недоступен: сеть выключена.",
            send_cancel_kb(settings),
        )
        return
    await state.update_data(
        network_key=network.key,
        network_name=f"{network.name} · только предпросмотр",
        symbol="USDT",
        recipient_mode="address",
        tron_preview=True,
    )
    await state.set_state(SendStates.choosing_wallet)
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала запусти бота командой /start.", show_alert=True)
        return
    wallets = await wallet_service.list_wallets(user.id)
    await _safe_edit(
        callback,
        "TRON · только предварительный расчёт.\n"
        "Сначала выберите исходный кошелёк.",
        send_wallet_picker_kb(settings, wallets),
    )


@router.callback_query(F.data.startswith("send:asset:"), SendStates.choosing_network)
async def send_asset(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    _, _, network_key, symbol = callback.data.split(":", 3)  # type: ignore[union-attr]
    network = await NetworkRepository(session).get_by_key(network_key)
    routes = available_wallet_routes(
        await NetworkRepository(session).list_active(settings.is_testnet),
        settings,
        wallet_service.adapters,
    )
    route_available = network is not None and any(
        route_network.id == network.id
        and token.symbol.upper() == symbol.upper()
        for route_network, token in routes
    )
    if not route_available or network is None:
        await callback.answer("Сеть или актив недоступны.", show_alert=True)
        return
    name = network.name
    await state.update_data(network_key=network_key, network_name=name, symbol=symbol)
    await _show_send_wallets(callback, state, session, settings, wallet_service)
    await callback.answer()


@router.callback_query(F.data == "send:to:user", SendStates.choosing_recipient)
async def send_to_user(callback: CallbackQuery, state: FSMContext, settings: Settings) -> None:
    await state.update_data(recipient_mode="user")
    await state.set_state(SendStates.entering_address)
    await _safe_edit(
        callback,
        texts.send_prompt(
            settings,
            "Отправить",
            "Введи <b>@username</b> получателя в Telegram.\n\n"
            "Пусть он сначала откроет NORI командой /start.",
        ),
        send_cancel_kb(settings),
    )
    await callback.answer()


@router.callback_query(F.data == "send:to:address", SendStates.choosing_recipient)
async def send_to_address(callback: CallbackQuery, state: FSMContext, settings: Settings) -> None:
    await state.update_data(recipient_mode="address")
    await state.set_state(SendStates.entering_address)
    await _safe_edit(
        callback,
        texts.send_prompt(
            settings,
            "Отправить",
            "Введи on-chain адрес получателя:",
        ),
        send_cancel_kb(settings),
    )
    await callback.answer()


@router.callback_query(
    F.data.regexp(r"^send:recipient:saved:\d+$"),
    SendStates.choosing_recipient,
)
async def send_saved_recipient(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
) -> None:
    recipient_id = int(callback.data.rsplit(":", 1)[1])  # type: ignore[union-attr]
    data = await state.get_data()
    network_key = data.get("network_key")
    symbol = data.get("symbol")
    if not isinstance(network_key, str) or not isinstance(symbol, str):
        await callback.answer("Сессия отправки устарела.", show_alert=True)
        return
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Пользователь не найден.", show_alert=True)
        return
    recipient = await AddressBookService(session, settings).get_owned(
        user.id, recipient_id
    )
    network = await NetworkRepository(session).get_by_key(network_key)
    token = (
        await NetworkRepository(session).get_token(network.id, symbol.upper())
        if network is not None
        else None
    )
    if (
        recipient is None
        or network is None
        or token is None
        or recipient.network_id != network.id
        or recipient.token_id != token.id
        or not network.is_active
        or network.is_testnet != settings.is_testnet
    ):
        await callback.answer(
            "Сохранённый адрес не соответствует выбранному активу и сети.",
            show_alert=True,
        )
        return
    try:
        address = AddressBookService(session, settings).validate_address(
            network, recipient.address
        )
    except ValueError:
        await callback.answer(
            "Сохранённый адрес больше не проходит проверку сети.",
            show_alert=True,
        )
        return
    await state.update_data(
        to_address=address,
        to_username=None,
        to_telegram_id=None,
        recipient_name=recipient.name,
    )
    await state.set_state(SendStates.entering_amount)
    await _safe_edit(
        callback,
        f"Получатель: <b>{escape(recipient.name)}</b>\n"
        f"{texts.format_code_lines(address)}\n\nВведите сумму:",
        send_cancel_kb(settings),
    )
    await callback.answer()


@router.message(SendStates.entering_address)
async def send_address(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    data = await state.get_data()
    network_key = data.get("network_key")
    if not isinstance(network_key, str):
        await state.clear()
        await message.answer("Сессия истекла. Начните отправку заново.")
        return
    network = await NetworkRepository(session).get_by_key(network_key)
    if network is None:
        await state.clear()
        await message.answer("Сеть больше недоступна. Начните отправку заново.")
        return
    raw = (message.text or "").strip()
    mode = data.get("recipient_mode") or "auto"

    to_address: str | None = None
    to_username: str | None = None
    to_telegram_id: int | None = None

    looks_like_user = mode == "user" or raw.startswith("@") or (
        mode != "address" and raw.replace("_", "").isalnum() and 3 <= len(raw.lstrip("@")) <= 32
    )

    if looks_like_user and mode != "address":
        username = raw.lstrip("@")
        if username.isdigit():
            recipient = await UserRepository(session).get_by_telegram_id(int(username))
        else:
            recipient = await UserRepository(session).get_by_username(username)
        if recipient is None:
            await message.answer(
                f"{marks(settings).fail} Пользователь "
                f"<b>@{escape(username)}</b> не найден в NORI.\n"
                "Пусть напишет боту /start — и попробуй снова.",
                parse_mode="HTML",
                reply_markup=send_cancel_kb(settings),
            )
            return
        if message.from_user and recipient.telegram_id == message.from_user.id:
            await message.answer(
                "Нельзя отправить самому себе.",
                reply_markup=send_cancel_kb(settings),
            )
            return
        recipient_wallets = await wallet_service.list_wallets(recipient.id)
        recip_wallet = next(
            (item for item in recipient_wallets if item.is_selected),
            recipient_wallets[0] if len(recipient_wallets) == 1 else None,
        )
        if recip_wallet is None:
            await message.answer(
                "У получателя нет выбранного кошелька. Попросите его создать или выбрать кошелёк.",
                reply_markup=send_cancel_kb(settings),
            )
            return
        to_address = wallet_service.address_for_network(recip_wallet, network.id)
        if not to_address:
            await message.answer(
                "У получателя нет адреса в этой сети.",
                reply_markup=send_cancel_kb(settings),
            )
            return
        to_username = recipient.username or username
        to_telegram_id = recipient.telegram_id
    else:
        try:
            if network.network_family == "tron":
                from app.services.tron_wallet import validate_tron_address

                to_address = validate_tron_address(raw)
            else:
                from app.blockchain.services.registry import AdapterRegistry

                adapter = AdapterRegistry(settings).get(
                    network.key, network.chain_id, network.native_symbol
                )
                to_address = adapter.validate_address(raw)
        except ValueError:
            await message.answer(
                "Адрес не подходит для выбранной сети.\n"
                "Проверьте сеть и вставьте адрес ещё раз или укажите @username.",
                reply_markup=send_cancel_kb(settings),
            )
            return

    await state.update_data(
        to_address=to_address,
        to_username=to_username,
        to_telegram_id=to_telegram_id,
        recipient_name=None,
    )
    await state.set_state(SendStates.entering_amount)
    dest = (
        f"@{escape(to_username)}"
        if to_username
        else texts.format_code_lines(to_address or "")
    )
    await message.answer(
        texts.send_prompt(
            settings,
            "Отправить",
            f"Получатель: {dest}\n\nВведи сумму:",
        ),
        parse_mode="HTML",
        reply_markup=send_cancel_kb(settings),
    )


@router.message(SendStates.entering_amount)
async def send_amount(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
) -> None:
    raw_amount = message.text
    try:
        if raw_amount is None:
            raise InvalidOperation
        amount = Decimal(raw_amount.replace(",", ".").strip())
        if not amount.is_finite() or amount <= 0:
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        await message.answer(
            "Сумма должна быть числом больше нуля.",
            reply_markup=send_cancel_kb(settings),
        )
        return

    data = await state.get_data()
    wallet_id = data.get("wallet_id")
    network_key = data.get("network_key")
    symbol = data.get("symbol")
    recipient_username = data.get("to_username")
    recipient_telegram_id = data.get("to_telegram_id")
    recipient_address = data.get("to_address")
    saved_recipient_name = data.get("recipient_name")
    if (
        isinstance(wallet_id, bool)
        or not isinstance(wallet_id, int)
        or wallet_id <= 0
        or not isinstance(network_key, str)
        or not network_key
        or not isinstance(symbol, str)
        or not symbol
    ):
        await state.clear()
        await message.answer(
            "Сессия вывода устарела. Начните отправку заново и выберите кошелёк."
        )
        return
    internal_recipient = (
        recipient_username is not None or recipient_telegram_id is not None
    )
    if internal_recipient:
        if (
            not isinstance(recipient_username, str)
            or not recipient_username
            or isinstance(recipient_telegram_id, bool)
            or not isinstance(recipient_telegram_id, int)
            or recipient_telegram_id <= 0
        ):
            await state.clear()
            await message.answer(
                "Сессия перевода устарела. Начните отправку заново."
            )
            return
    elif not isinstance(recipient_address, str) or not recipient_address:
        await state.clear()
        await message.answer(
            "Сессия вывода устарела. Начните отправку заново."
        )
        return

    if message.from_user is None:
        await state.clear()
        await message.answer("Не удалось определить пользователя Telegram.")
        return
    user = await UserRepository(session).get_by_telegram_id(message.from_user.id)
    if user is None:
        await state.clear()
        await message.answer("Сначала запусти бота командой /start.")
        return
    wallet = await wallet_service.get_wallet(wallet_id, user.id)
    if wallet is None:
        await state.clear()
        await message.answer(
            "Выбранный кошелёк не найден. Начните отправку заново."
        )
        return
    try:
        wallet = wallet_service.validate_financial_wallet(wallet, user_id=user.id)
    except PermissionError as exc:
        await message.answer(str(exc), reply_markup=send_cancel_kb(settings))
        return
    network = await NetworkRepository(session).get_by_key(network_key)
    if network is None:
        await message.answer("Сеть больше недоступна.", reply_markup=send_cancel_kb(settings))
        return
    source_address = wallet_service.address_for_network(wallet, network.id)
    if not source_address:
        await message.answer(
            "У выбранного кошелька нет адреса в этой сети.",
            reply_markup=send_cancel_kb(settings),
        )
        return
    operation_type: Literal["ledger_transfer", "withdrawal"] = (
        "ledger_transfer" if internal_recipient else "withdrawal"
    )
    idempotency_key = f"telegram:{user.id}:{message.chat.id}:{message.message_id}"
    try:
        from app.blockchain.services.registry import AdapterRegistry

        service = TransferQuoteService(
            session,
            settings,
            AdapterRegistry(settings),
            PriceService(settings, await get_redis()),
        )
        quote = await service.create_quote(
            user=user,
            wallet_id=wallet.id,
            operation_type=operation_type,
            network_key=network_key,
            symbol=symbol,
            amount=amount,
            recipient_address=(
                recipient_address if operation_type == "withdrawal" else None
            ),
            recipient_username=(
                recipient_username if operation_type == "ledger_transfer" else None
            ),
            idempotency_key=idempotency_key,
        )
        withdrawal_status: str | None = None
        if operation_type == "withdrawal" and network_key == "tron_mainnet":
            from app.services.tron_withdrawal import (
                TronWithdrawalIntentService,
            )

            intent = await TronWithdrawalIntentService(
                session,
                resource_max_age_seconds=(
                    settings.tron_withdrawal_resource_max_age_seconds
                ),
            ).prepare(quote_id=quote.id, user_id=user.id)
            withdrawal_status = intent.status
        payload = await service.response(quote)
    except (
        LookupError,
        PermissionError,
        ValueError,
        TransferQuoteUnavailable,
    ) as exc:
        await message.answer(
            escape(str(exc)),
            reply_markup=send_cancel_kb(settings),
        )
        return
    except TransferQuoteIntegrityError:
        await message.answer(
            "Не удалось проверить сохранённую квоту. Создай новый расчёт.",
            reply_markup=send_cancel_kb(settings),
        )
        return

    await state.clear()
    await state.set_state(SendStates.reviewing_quote)
    await state.update_data(
        quote_id=str(quote.id),
        idempotency_key=idempotency_key,
    )
    can_confirm_reviewed_withdrawal = False
    if operation_type == "withdrawal" and payload["status"] == "quoted":
        token = await session.get(SupportedToken, quote.asset_token_id)
        fee_token = await session.get(SupportedToken, quote.fee_token_id)
        can_confirm_reviewed_withdrawal = _supports_reviewed_withdrawal_route(
            network,
            token,
            fee_token,
            settings,
        )
    if operation_type == "ledger_transfer":
        recipient_label = f"@{recipient_username}"
    elif isinstance(saved_recipient_name, str) and saved_recipient_name:
        destination = recipient_address or ""
        if len(destination) > 24:
            destination = f"{destination[:10]}…{destination[-8:]}"
        recipient_label = f"{saved_recipient_name} · {destination}"
    else:
        recipient_label = recipient_address
    await message.answer(
        _quote_review_text(
            payload,
            recipient_label=recipient_label,
            source_wallet_name=wallet.label,
            source_address=source_address,
            network_name=network.name,
            withdrawal_status=withdrawal_status,
        ),
        reply_markup=transfer_quote_review_kb(
            settings,
            str(quote.id),
            recipient_address=_quote_recipient_address(payload),
            can_confirm=(
                operation_type == "ledger_transfer"
                and payload["status"] == "quoted"
            ),
            can_confirm_withdrawal=(
                operation_type == "withdrawal"
                and network_key == "tron_mainnet"
                and withdrawal_status == "AWAITING_CONFIRMATION"
            ),
            can_confirm_reviewed_withdrawal=can_confirm_reviewed_withdrawal,
            can_cancel_withdrawal=(
                operation_type == "withdrawal"
                and network_key == "tron_mainnet"
                and withdrawal_status == "AWAITING_CONFIRMATION"
            ),
        ),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "send:cancel")
async def send_cancel(callback: CallbackQuery, state: FSMContext, settings: Settings) -> None:
    from app.bot.keyboards.menus import back_kb

    await state.clear()
    m = marks(settings)
    await _safe_edit(callback, f"{m.fail} Отменено.", back_kb(settings))
    await callback.answer()


@router.callback_query(F.data.startswith("quote:review:"))
async def review_transfer_quote(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
) -> None:
    from uuid import UUID

    raw_quote_id = callback.data.removeprefix("quote:review:")  # type: ignore[union-attr]
    try:
        quote_id = UUID(raw_quote_id)
    except ValueError:
        await callback.answer("Некорректный идентификатор квоты.", show_alert=True)
        return
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала запусти бота командой /start.", show_alert=True)
        return
    from app.blockchain.services.registry import AdapterRegistry

    service = TransferQuoteService(session, settings, AdapterRegistry(settings))
    try:
        quote = await service.get_quote(quote_id=quote_id, user_id=user.id)
        payload = await service.response(quote)
    except LookupError:
        await callback.answer(
        "Квота не найдена или принадлежит другому пользователю.",
        show_alert=True,
        )
        return
    except TransferQuoteIntegrityError:
        await callback.answer("Не удалось проверить сохранённую квоту.", show_alert=True)
        return

    network = await NetworkRepository(session).get_by_id(quote.network_id)
    token = await session.get(SupportedToken, quote.asset_token_id)
    fee_token = await session.get(SupportedToken, quote.fee_token_id)
    can_confirm_reviewed_withdrawal = (
        payload["operation_type"] == "withdrawal"
        and payload["status"] == "quoted"
        and _supports_reviewed_withdrawal_route(
            network,
            token,
            fee_token,
            settings,
        )
    )
    withdrawal_status = None
    transaction_id = None
    can_confirm_withdrawal = False
    can_cancel_withdrawal = False
    if payload["network"] == "tron_mainnet":
        intent = await session.scalar(
            select(TronWithdrawalIntent)
            .join(TransferQuote, TransferQuote.id == TronWithdrawalIntent.quote_id)
            .where(
                TransferQuote.id == quote.id,
                TransferQuote.user_id == user.id,
            )
        )
        withdrawal_status = intent.status if intent is not None else "NOT_PREPARED"
        transaction_id = intent.transaction_id if intent is not None else None
        can_confirm_withdrawal = (
            payload["operation_type"] == "withdrawal"
            and intent is not None
            and intent.status == "AWAITING_CONFIRMATION"
        )
        can_cancel_withdrawal = can_confirm_withdrawal
    elif payload["operation_type"] == "withdrawal":
        transaction_payload = payload.get("transaction")
        if isinstance(transaction_payload, dict):
            withdrawal_status = transaction_payload.get("status")
            transaction_id = transaction_payload.get("tx_hash")
        elif payload.get("execution_status"):
            withdrawal_status = str(payload["execution_status"])
    recipient_label = None
    if payload["recipient"]["type"] == "user":
        from app.database.models import User as UserModel

        recipient = await session.get(UserModel, payload["recipient"]["user_id"])
        if recipient is not None and recipient.username:
            recipient_label = f"@{recipient.username}"
    elif payload["recipient"]["type"] == "address":
        saved = await AddressBookService(session, settings).list_for_user(
            user.id,
            network_id=quote.network_id,
            token_id=quote.asset_token_id,
            limit=100,
        )
        matching = next(
            (
                recipient
                for recipient, _, _ in saved
                if recipient.address == payload["recipient"]["address"]
            ),
            None,
        )
        if matching is not None:
            address = str(payload["recipient"]["address"])
            recipient_label = f"{matching.name} · {address}"
    wallet = await WalletRepository(session).get_owned(quote.wallet_id, user.id)
    source_address = None
    if wallet is not None:
        source_address = next(
            (
                item.address
                for item in wallet.addresses
                if item.network_id == quote.network_id
            ),
            None,
        )
    text = _quote_review_text(
        payload,
        recipient_label=recipient_label,
        source_wallet_name=wallet.label if wallet is not None else None,
        source_address=source_address,
        network_name=network.name if network is not None else None,
        withdrawal_status=withdrawal_status,
        transaction_id=transaction_id,
    )
    if payload["status"] == "expired":
        text = f"{emoji_unicode('pending')} <b>Срок квоты истёк.</b>\n\n{text}"
    await _safe_edit(
        callback,
        text,
        transfer_quote_review_kb(
            settings,
            str(quote.id),
            recipient_address=_quote_recipient_address(payload),
            can_confirm=(
                payload["operation_type"] == "ledger_transfer"
                and payload["status"] == "quoted"
                and payload.get("execution_status") is None
            ),
            can_confirm_withdrawal=can_confirm_withdrawal,
            can_confirm_reviewed_withdrawal=can_confirm_reviewed_withdrawal,
            can_cancel_withdrawal=can_cancel_withdrawal,
        ),
    )
    await callback.answer("Квота обновлена.")


@router.callback_query(F.data.startswith("quote:confirm-reviewed:"))
async def confirm_reviewed_withdrawal(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    state: FSMContext | None = None,
) -> None:
    from uuid import UUID

    from app.blockchain.services.registry import AdapterRegistry
    from app.core.financial_execution import FinancialExecutionDisabledError
    from app.services.financial_ledger_service import FinancialLedgerConflict
    from app.services.reviewed_withdrawal_service import ReviewedWithdrawalService
    from app.services.transaction_service import BroadcastOutcomeUncertainError

    raw_quote_id = callback.data.removeprefix("quote:confirm-reviewed:")  # type: ignore[union-attr]
    try:
        quote_id = UUID(raw_quote_id)
    except ValueError:
        await callback.answer("Некорректный идентификатор квоты.", show_alert=True)
        return
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала запусти бота командой /start.", show_alert=True)
        return

    adapters = AdapterRegistry(settings)
    quote_service = TransferQuoteService(session, settings, adapters)
    try:
        quote = await quote_service.get_quote(quote_id=quote_id, user_id=user.id)
        payload = await quote_service.response(quote)
    except LookupError:
        await callback.answer(
            "Квота не найдена или принадлежит другому пользователю.",
            show_alert=True,
        )
        return
    except TransferQuoteIntegrityError:
        await callback.answer("Не удалось проверить сохранённую квоту.", show_alert=True)
        return

    network = await NetworkRepository(session).get_by_id(quote.network_id)
    token = await session.get(SupportedToken, quote.asset_token_id)
    fee_token = await session.get(SupportedToken, quote.fee_token_id)
    if (
        payload["operation_type"] != "withdrawal"
        or quote.status not in {"quoted", "confirmed"}
        or not _supports_reviewed_withdrawal_route(
            network,
            token,
            fee_token,
            settings,
        )
    ):
        await callback.answer(
            "Эта квота недоступна для подтверждения в Telegram.",
            show_alert=True,
        )
        return

    if not user.withdrawal_pin_hash:
        await callback.answer(
            "Сначала создайте PIN в Настройки → Безопасность.",
            show_alert=True,
        )
        return
    if state is None:
        await callback.answer(
            "PIN-подтверждение недоступно в этом интерфейсе.",
            show_alert=True,
        )
        return
    pin_ok = (await state.get_data()).get("pin_verified_quote_id") == str(quote.id)
    if not pin_ok:
        await state.set_state(SendStates.entering_withdrawal_pin)
        await state.update_data(
            withdrawal_quote_id=str(quote.id),
            pin_confirm_kind="reviewed",
        )
        await callback.answer()
        await callback.message.answer("Введите PIN для подтверждения вывода.")  # type: ignore[union-attr]
        return

    try:
        operation, quote = await ReviewedWithdrawalService(
            session,
            settings,
            adapters,
            PriceService(settings, await get_redis()),
        ).request_review(
            quote_id=quote.id,
            user_id=user.id,
            idempotency_key=f"telegram-reviewed-withdrawal:{quote.id}",
        )
    except FinancialExecutionDisabledError:
        await callback.answer(
            "Выводы отключены политикой приложения. Средства не зарезервированы, "
            "транзакция не отправлена.",
            show_alert=True,
        )
        return
    except LookupError:
        await callback.answer(
            "Квота не найдена или принадлежит другому пользователю.",
            show_alert=True,
        )
        return
    except FinancialLedgerConflict as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    except BroadcastOutcomeUncertainError:
        payload = await quote_service.response(quote)
        transaction_payload = payload.get("transaction")
        if not isinstance(transaction_payload, dict):
            await callback.answer(
                "Результат отправки не подтверждён. Не повторяйте вывод; требуется сверка.",
                show_alert=True,
            )
            return
        transaction_hash = transaction_payload.get("tx_hash")
        transaction_status = transaction_payload.get("status")
        await _show_reviewed_withdrawal_result(
            callback,
            session,
            settings,
            quote,
            payload,
            network,
            transaction_status,
            transaction_hash,
        )
        await callback.answer(
            "Результат отправки не определён. Не повторяйте вывод; сверка продолжается.",
            show_alert=True,
        )
        return
    except (PermissionError, ValueError) as exc:
        payload = await quote_service.response(quote)
        transaction_payload = payload.get("transaction")
        if isinstance(transaction_payload, dict):
            await _show_reviewed_withdrawal_result(
                callback,
                session,
                settings,
                quote,
                payload,
                network,
                transaction_payload.get("status"),
                transaction_payload.get("tx_hash"),
            )
        await callback.answer(str(exc), show_alert=True)
        return

    payload = await quote_service.response(quote)
    transaction_payload = payload.get("transaction")
    await _show_reviewed_withdrawal_result(
        callback,
        session,
        settings,
        quote,
        payload,
        network,
        operation.review_status,
        (
            transaction_payload.get("tx_hash")
            if isinstance(transaction_payload, dict)
            else None
        ),
    )
    if operation.review_status == "pending_review":
        answer = (
            "Заявка передана администратору; средства зарезервированы, "
            "транзакция не отправлена."
        )
    elif operation.review_status == "rejected":
        answer = "Вывод отклонён; резерв средств освобождён."
    else:
        answer = "Статус вывода обновлён."
    await callback.answer(answer)


async def _show_reviewed_withdrawal_result(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    quote: TransferQuote,
    payload: dict,
    network: SupportedNetwork | None,
    withdrawal_status: str | None,
    transaction_hash: str | None,
) -> None:
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    wallet = (
        await WalletRepository(session).get_owned(quote.wallet_id, user.id)
        if user is not None
        else None
    )
    source_address = None
    if wallet is not None:
        source_address = next(
            (
                address.address
                for address in wallet.addresses
                if address.network_id == quote.network_id
            ),
            None,
        )
    await _safe_edit(
        callback,
        _quote_review_text(
            payload,
            source_wallet_name=wallet.label if wallet is not None else None,
            source_address=source_address,
            network_name=network.name if network is not None else None,
            withdrawal_status=withdrawal_status,
            transaction_id=transaction_hash,
        ),
        transfer_quote_review_kb(
            settings,
            str(quote.id),
            recipient_address=_quote_recipient_address(payload),
        ),
    )


@router.callback_query(F.data.startswith("quote:confirm-withdrawal:"))
async def confirm_tron_withdrawal(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    state: FSMContext | None = None,
) -> None:
    from uuid import UUID

    raw_quote_id = callback.data.removeprefix("quote:confirm-withdrawal:")  # type: ignore[union-attr]
    try:
        quote_id = UUID(raw_quote_id)
    except ValueError:
        await callback.answer("Некорректный идентификатор квоты.", show_alert=True)
        return
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала запусти бота командой /start.", show_alert=True)
        return
    if not user.withdrawal_pin_hash:
        await callback.answer(
            "Сначала создайте PIN в Настройки → Безопасность.",
            show_alert=True,
        )
        return

    if state is None:
        await callback.answer(
            "PIN-подтверждение недоступно в этом интерфейсе.",
            show_alert=True,
        )
        return
    await state.set_state(SendStates.entering_withdrawal_pin)
    await state.update_data(
        withdrawal_quote_id=str(quote_id),
        pin_setup_required=False,
        pin_confirm_kind="tron",
    )
    await callback.answer()
    await callback.message.answer("Введите PIN для подтверждения вывода.")  # type: ignore[union-attr]
    return


@router.message(SendStates.entering_withdrawal_pin)
async def confirm_tron_withdrawal_pin(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
) -> None:
    from uuid import UUID

    from app.blockchain.services.registry import AdapterRegistry
    from app.core.financial_execution import FinancialExecutionDisabledError
    from app.services.financial_ledger_service import FinancialLedgerConflict
    from app.services.tron_withdrawal import (
        TronWithdrawalError,
        TronWithdrawalIntentService,
    )
    from app.services.withdrawal_pin_service import (
        WithdrawalPinLocked,
        WithdrawalPinService,
    )

    try:
        await message.delete()
    except Exception:
        pass
    data = await state.get_data()
    raw_quote_id = data.get("withdrawal_quote_id")
    confirm_kind = data.get("pin_confirm_kind") or "tron"
    if not isinstance(raw_quote_id, str):
        await state.clear()
        await message.answer("Сессия вывода устарела. Начните заново.")
        return
    try:
        quote_id = UUID(raw_quote_id)
    except ValueError:
        await state.clear()
        await message.answer("Некорректная квота вывода.")
        return

    user = await UserRepository(session).get_by_telegram_id(message.from_user.id)
    if user is None:
        await state.clear()
        await message.answer("Сначала запусти бота командой /start.")
        return
    try:
        valid = await WithdrawalPinService(session).verify_pin(
            user,
            message.text or "",
        )
    except WithdrawalPinLocked as exc:
        await message.answer(str(exc))
        return
    except ValueError as exc:
        await message.answer(str(exc))
        return
    if not valid:
        await message.answer("PIN неверен.")
        return

    if confirm_kind in {"reviewed", "internal"}:
        await state.update_data(pin_verified_quote_id=str(quote_id))
        await state.set_state(None)
        await message.answer(
            "PIN принят. Нажмите кнопку подтверждения ещё раз, чтобы завершить операцию."
        )
        return

    await state.clear()
    try:
        intent = await TronWithdrawalIntentService(
            session,
            resource_max_age_seconds=settings.tron_withdrawal_resource_max_age_seconds,
        ).confirm(quote_id=quote_id, user_id=user.id)
    except FinancialExecutionDisabledError:
        await message.answer(
            "Выводы отключены. Средства не зарезервированы, транзакция не отправлена."
        )
        return
    except LookupError:
        await message.answer("Квота не найдена или принадлежит другому пользователю.")
        return
    except (TronWithdrawalError, FinancialLedgerConflict) as exc:
        await message.answer(str(exc))
        return
    quote_service = TransferQuoteService(
        session,
        settings,
        AdapterRegistry(settings),
    )
    try:
        quote = await quote_service.get_quote(quote_id=quote_id, user_id=user.id)
        payload = await quote_service.response(quote)
    except (LookupError, TransferQuoteIntegrityError) as exc:
        await message.answer(str(exc))
        return
    await message.answer(
        _quote_review_text(
            payload,
            withdrawal_status=intent.status,
            transaction_id=intent.transaction_id,
        ),
        reply_markup=transfer_quote_review_kb(
            settings,
            str(quote_id),
            recipient_address=_quote_recipient_address(payload),
        ),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("quote:cancel-withdrawal:"))
async def cancel_tron_withdrawal(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
) -> None:
    from uuid import UUID

    from app.services.tron_withdrawal import (
        TronWithdrawalError,
        TronWithdrawalIntentService,
    )

    raw_quote_id = callback.data.removeprefix("quote:cancel-withdrawal:")  # type: ignore[union-attr]
    try:
        quote_id = UUID(raw_quote_id)
    except ValueError:
        await callback.answer("Некорректный идентификатор квоты.", show_alert=True)
        return
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала запусти бота командой /start.", show_alert=True)
        return
    try:
        intent = await TronWithdrawalIntentService(
            session,
            resource_max_age_seconds=settings.tron_withdrawal_resource_max_age_seconds,
        ).cancel(quote_id=quote_id, user_id=user.id)
    except LookupError:
        await callback.answer(
            "Квота не найдена или принадлежит другому пользователю.",
            show_alert=True,
        )
        return
    except TronWithdrawalError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await _safe_edit(
        callback,
        f"Вывод {intent.status.lower()}. Средства не отправлялись.",
        transfer_quote_review_kb(settings, str(quote_id)),
    )
    await callback.answer("Запрос вывода отменён.", show_alert=True)


@router.callback_query(F.data.startswith("quote:confirm:"))
async def confirm_internal_transfer(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    state: FSMContext | None = None,
) -> None:
    from uuid import UUID

    from app.blockchain.services.registry import AdapterRegistry
    from app.core.financial_execution import FinancialExecutionDisabledError
    from app.services.financial_ledger_service import (
        FinancialLedgerConflict,
        FinancialLedgerService,
    )

    raw_quote_id = callback.data.removeprefix("quote:confirm:")  # type: ignore[union-attr]
    try:
        quote_id = UUID(raw_quote_id)
    except ValueError:
        await callback.answer("Некорректный идентификатор квоты.", show_alert=True)
        return
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала запусти бота командой /start.", show_alert=True)
        return
    if not user.withdrawal_pin_hash:
        await callback.answer(
            "Сначала создайте PIN в Настройки → Безопасность.",
            show_alert=True,
        )
        return
    if state is None:
        await callback.answer(
            "PIN-подтверждение недоступно в этом интерфейсе.",
            show_alert=True,
        )
        return
    pin_ok = (await state.get_data()).get("pin_verified_quote_id") == str(quote_id)
    if not pin_ok:
        await state.set_state(SendStates.entering_withdrawal_pin)
        await state.update_data(
            withdrawal_quote_id=str(quote_id),
            pin_confirm_kind="internal",
        )
        await callback.answer()
        await callback.message.answer("Введите PIN для подтверждения перевода.")  # type: ignore[union-attr]
        return
    service = TransferQuoteService(
        session,
        settings,
        AdapterRegistry(settings),
    )
    try:
        quote = await service.get_quote(quote_id=quote_id, user_id=user.id)
        if (
            quote.operation_type != "ledger_transfer"
            or not quote.idempotency_key
            or quote.recipient_user_id is None
        ):
            raise FinancialLedgerConflict(
                "Only a saved internal USDT transfer quote can be confirmed"
            )
        recipient_user_id = quote.recipient_user_id
        result = await FinancialLedgerService(session).execute_internal_transfer(
            quote_id=quote.id,
            user_id=user.id,
            idempotency_key=quote.idempotency_key,
            expected_is_testnet=settings.is_testnet,
        )
        if result.status != "completed":
            await callback.answer(
                "Перевод не завершён; проверь баланс или срок квоты.",
                show_alert=True,
            )
            return
        payload = await service.response(quote)
    except LookupError:
        await callback.answer(
            "Квота не найдена или принадлежит другому пользователю.",
            show_alert=True,
        )
        return
    except FinancialExecutionDisabledError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    except FinancialLedgerConflict as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    except TransferQuoteIntegrityError:
        await callback.answer("Не удалось проверить сохранённую квоту.", show_alert=True)
        return

    recipient_label = None
    recipient = await session.get(User, recipient_user_id)
    if recipient is not None and recipient.username:
        recipient_label = f"@{recipient.username}"
    from app.bot.ui.photos import edit_caption_or_text

    await edit_caption_or_text(
        callback,
        _quote_review_text(payload, recipient_label=recipient_label),
        transfer_quote_review_kb(
            settings,
            str(quote.id),
            recipient_address=_quote_recipient_address(payload),
        ),
    )
    await callback.answer("Внутренний перевод зачислен.", show_alert=True)


@router.callback_query(F.data == "send:confirm")
async def send_confirm(
    callback: CallbackQuery,
) -> None:
    await callback.answer(
        "Исполнение отключено. Квота доступна только для просмотра.",
        show_alert=True,
    )
