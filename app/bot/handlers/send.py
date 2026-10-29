from __future__ import annotations

from decimal import Decimal, InvalidOperation

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.branding import asset_mark, marks, network_label
from app.bot.keyboards.menus import (
    assets_pick_kb,
    collect_symbols,
    confirm_send_kb,
    explorer_kb,
    networks_for_asset_kb,
    networks_with_symbol,
    send_recipient_kb,
)
from app.bot.states.forms import SendStates
from app.bot.ui import texts
from app.core.config import Settings
from app.database.repositories import NetworkRepository, UserRepository
from app.services.fee_service import FeeService
from app.services.transaction_service import TransactionService
from app.services.wallet_service import WalletService

router = Router(name="send")


async def _safe_edit(callback: CallbackQuery, text: str, markup=None) -> None:
    from app.bot.ui.photos import edit_caption_or_text

    await edit_caption_or_text(callback, text, markup)


async def _quote_platform_fee(
    session: AsyncSession,
    settings: Settings,
    *,
    symbol: str,
    network_key: str,
    wallet,
    balance_service: object | None,
) -> tuple[FeeService, Decimal]:
    """USD→asset fee quote (same approach as Mini App transfer)."""
    fee_svc = FeeService(session, settings)
    unit_price: Decimal | None = None
    if balance_service is not None and wallet is not None:
        lines = await balance_service.get_wallet_balances(wallet)  # type: ignore[union-attr]
        for line in lines:
            if line.network_key == network_key and line.symbol == symbol:
                if line.usd is not None and line.amount and Decimal(str(line.amount)) > 0:
                    unit_price = Decimal(str(line.usd)) / Decimal(str(line.amount))
                break
    fee_amt = fee_svc.fee_in_asset(symbol=symbol, unit_price_usd=unit_price)
    return fee_svc, fee_amt


async def _send_confirm_photo(message: Message, *, caption: str, markup, amount: str, symbol: str, dest: str) -> None:
    from aiogram.types import BufferedInputFile

    from app.bot.render_async import send_confirm_png

    # strip HTML tags for banner dest line
    plain = dest.replace("<code>", "").replace("</code>", "").replace("<b>", "").replace("</b>", "")
    png = await send_confirm_png(amount=amount, symbol=symbol, dest=plain)
    photo = BufferedInputFile(png, filename="norix_send.png")
    await message.answer_photo(photo, caption=caption, reply_markup=markup, parse_mode="HTML")


@router.callback_query(F.data.in_({"menu:send", "send:start"}))
async def send_start(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
) -> None:
    from app.bot.render_async import banner_png
    from app.bot.ui.photos import _STATIC_FILE_IDS, ack, show_static_card

    await ack(callback)
    if not settings.custodial_enabled:
        await _safe_edit(
            callback,
            texts.send_prompt(
                settings,
                "Отправить",
                "Отправка выключена: CUSTODIAL_ENABLED=false.",
            ),
        )
        return
    await state.clear()
    await state.set_state(SendStates.choosing_asset)
    networks = await NetworkRepository(session).list_active(settings.is_testnet)
    symbols = collect_symbols(networks)
    png = None if "send" in _STATIC_FILE_IDS else await banner_png(title="Отправить", kind="setup")
    await show_static_card(
        callback,
        key="send",
        png=png,
        caption=texts.pick_asset_prompt(settings, action="withdraw"),
        markup=assets_pick_kb(settings, symbols, "send"),
        filename="norix_send_pick.png",
    )


@router.callback_query(F.data.startswith("send:sym:"), SendStates.choosing_asset)
async def send_symbol(
    callback: CallbackQuery, state: FSMContext, session: AsyncSession, settings: Settings
) -> None:
    symbol = callback.data.split(":")[-1]  # type: ignore[union-attr]
    networks = await NetworkRepository(session).list_active(settings.is_testnet)
    matched = networks_with_symbol(networks, symbol)
    if not matched:
        await callback.answer("Нет сетей для этого актива", show_alert=True)
        return
    await state.update_data(symbol=symbol)
    # CryptoBot: single network → skip step
    if len(matched) == 1:
        network = matched[0]
        await state.update_data(
            network_key=network.key, network_name=network.name, symbol=symbol
        )
        await state.set_state(SendStates.choosing_recipient)
        am = asset_mark(settings, symbol)
        await _safe_edit(
            callback,
            texts.send_prompt(
                settings,
                "Отправить",
                f"{am} <b>{symbol}</b>  ·  {network_label(settings, network.key, network.name)}\n\n"
                "Куда отправить?",
            ),
            send_recipient_kb(settings),
        )
        await callback.answer()
        return
    await state.set_state(SendStates.choosing_network)
    await _safe_edit(
        callback,
        texts.pick_network_prompt(settings, action="withdraw", symbol=symbol),
        networks_for_asset_kb(settings, matched, "send", symbol),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("send:asset:"), SendStates.choosing_network)
async def send_asset(
    callback: CallbackQuery, state: FSMContext, session: AsyncSession, settings: Settings
) -> None:
    _, _, network_key, symbol = callback.data.split(":", 3)  # type: ignore[union-attr]
    network = await NetworkRepository(session).get_by_key(network_key)
    name = network.name if network else network_key
    await state.update_data(network_key=network_key, network_name=name, symbol=symbol)
    await state.set_state(SendStates.choosing_recipient)
    am = asset_mark(settings, symbol)
    await _safe_edit(
        callback,
        texts.send_prompt(
            settings,
            "Отправить",
            f"{am} <b>{symbol}</b>  ·  {network_label(settings, network_key, name)}\n\n"
            "Куда отправить?",
        ),
        send_recipient_kb(settings),
    )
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
            "Он должен хотя бы раз открыть NoriX (/start).",
        ),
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
    network = await NetworkRepository(session).get_by_key(data["network_key"])
    assert network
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
        recipient = await UserRepository(session).get_by_username(username)
        if recipient is None:
            await message.answer(
                f"{marks(settings).fail} Пользователь <b>@{username}</b> не найден в NoriX.\n"
                "Пусть напишет боту /start — и попробуй снова.",
                parse_mode="HTML",
            )
            return
        if message.from_user and recipient.telegram_id == message.from_user.id:
            await message.answer("Нельзя отправить самому себе.")
            return
        recip_wallet = await wallet_service.ensure_user_wallet(recipient)
        to_address = wallet_service.address_for_network(recip_wallet, network.id)
        if not to_address:
            await message.answer("У получателя нет адреса в этой сети.")
            return
        to_username = recipient.username or username
        to_telegram_id = recipient.telegram_id
    else:
        try:
            from app.blockchain.services.registry import AdapterRegistry

            adapter = AdapterRegistry(settings).get(
                network.key, network.chain_id, network.native_symbol
            )
            to_address = adapter.validate_address(raw)
        except Exception:
            await message.answer(
                "Некорректный адрес.\n"
                "Можно ввести @username друга в NoriX или on-chain адрес."
            )
            return

    await state.update_data(
        to_address=to_address,
        to_username=to_username,
        to_telegram_id=to_telegram_id,
    )
    await state.set_state(SendStates.entering_amount)
    dest = f"@{to_username}" if to_username else f"<code>{to_address}</code>"
    await message.answer(
        texts.send_prompt(
            settings,
            "Отправить",
            f"Получатель: {dest}\n\nВведи сумму:",
        ),
        parse_mode="HTML",
    )


@router.message(SendStates.entering_amount)
async def send_amount(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    tx_service: TransactionService,
    check_service: object = None,
    balance_service: object = None,
) -> None:
    try:
        amount = Decimal(message.text.replace(",", ".").strip())  # type: ignore[union-attr]
        if amount <= 0:
            raise InvalidOperation
    except Exception:
        await message.answer("Сумма должна быть числом больше нуля.")
        return

    data = await state.get_data()
    user = await UserRepository(session).get_by_telegram_id(message.from_user.id)  # type: ignore[union-attr]
    assert user
    wallet = await wallet_service.ensure_user_wallet(user)
    amount_s = texts.format_amount(amount)

    try:
        fee_svc, fee_amt = await _quote_platform_fee(
            session,
            settings,
            symbol=data["symbol"],
            network_key=data["network_key"],
            wallet=wallet,
            balance_service=balance_service,
        )
    except ValueError as exc:
        await message.answer(str(exc))
        return
    if fee_amt > 0 and await fee_svc.collector_user() is None:
        await message.answer(
            "Комиссия включена, но получатель комиссии ещё не в базе.\n"
            "Укажи FEE_COLLECTOR_TELEGRAM_ID в .env и нажми /start от этого аккаунта."
        )
        return
    fee_s = texts.format_amount(fee_amt) if fee_amt > 0 else None
    fee_usd_s = str(fee_svc.fee_usd) if fee_amt > 0 else None

    # Instant @username → ledger (no gas)
    if data.get("to_username") and data.get("to_telegram_id"):
        network = await NetworkRepository(session).get_by_key(data["network_key"])
        name = network.name if network else data["network_key"]
        await state.update_data(
            amount=amount_s,
            fee="0",
            transfer_mode="ledger",
            platform_fee=str(fee_amt),
            platform_fee_usd=str(fee_svc.fee_usd),
        )
        await state.set_state(SendStates.confirming)
        await _send_confirm_photo(
            message,
            caption=texts.send_confirm_text(
                settings,
                dest=f"@{data['to_username']}",
                amount=amount_s,
                symbol=data["symbol"],
                network_key=data["network_key"],
                network_name=name,
                fee_native="0",
                fee_symbol="—",
                platform_fee=fee_s,
                platform_fee_usd=fee_usd_s,
            )
            + "\n\n<i>Мгновенно на баланс NoriX (без газа)</i>",
            markup=confirm_send_kb(settings),
            amount=amount_s,
            symbol=data["symbol"],
            dest=f"@{data['to_username']}",
        )
        return

    try:
        network, token, from_address, to_address, fee = await tx_service.estimate_withdrawal(
            wallet,
            data["network_key"],
            data["symbol"],
            data["to_address"],
            amount,
        )
    except Exception as exc:
        await message.answer(str(exc))
        return

    await state.update_data(
        amount=amount_s,
        fee=str(fee.estimated_fee_native),
        transfer_mode="chain",
        platform_fee=str(fee_amt),
        platform_fee_usd=str(fee_svc.fee_usd),
    )
    await state.set_state(SendStates.confirming)
    dest = f"<code>{to_address}</code>"
    await _send_confirm_photo(
        message,
        caption=texts.send_confirm_text(
            settings,
            dest=dest,
            amount=amount_s,
            symbol=token.symbol,
            network_key=network.key,
            network_name=network.name,
            fee_native=str(fee.estimated_fee_native),
            fee_symbol=fee.native_symbol,
            platform_fee=fee_s,
            platform_fee_usd=fee_usd_s,
        ),
        markup=confirm_send_kb(settings),
        amount=amount_s,
        symbol=token.symbol,
        dest=to_address,
    )


@router.callback_query(F.data == "send:cancel")
async def send_cancel(callback: CallbackQuery, state: FSMContext, settings: Settings) -> None:
    from app.bot.keyboards.menus import back_kb

    await state.clear()
    m = marks(settings)
    await _safe_edit(callback, f"{m.fail} Отменено.", back_kb(settings))
    await callback.answer()


@router.callback_query(F.data == "send:confirm")
async def send_confirm(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    tx_service: TransactionService,
    check_service: object = None,
    balance_service: object = None,
) -> None:
    data = await state.get_data()
    if not data.get("amount") or not data.get("network_key"):
        await callback.answer("Сессия устарела — начни отправку заново.", show_alert=True)
        return
    if data.get("transfer_mode") != "ledger" and not data.get("to_address"):
        await callback.answer("Сессия устарела — начни отправку заново.", show_alert=True)
        return

    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Нажми /start", show_alert=True)
        return

    wallet = await wallet_service.ensure_user_wallet(user)
    amount = Decimal(str(data["amount"]).replace(",", "."))
    m = marks(settings)
    await _safe_edit(callback, f"{m.wait} Отправка…")

    fee_amt = Decimal(str(data.get("platform_fee") or 0))
    fee_svc = FeeService(session, settings)
    collector = await fee_svc.collector_user() if fee_amt > 0 else None
    if fee_amt > 0 and collector is None:
        await state.clear()
        await _safe_edit(
            callback,
            f"{m.fail} Комиссия включена, но FEE_COLLECTOR_TELEGRAM_ID не найден в базе "
            "(нужен /start от аккаунта-сборщика).",
        )
        await callback.answer()
        return

    # Instant internal transfer
    if data.get("transfer_mode") == "ledger" and data.get("to_telegram_id"):
        from app.services.ledger_service import LedgerService

        recipient = await UserRepository(session).get_by_telegram_id(int(data["to_telegram_id"]))
        if recipient is None:
            await callback.answer("Получатель не найден", show_alert=True)
            return
        network = await NetworkRepository(session).get_by_key(data["network_key"])
        if network is None:
            await callback.answer("Сеть не найдена", show_alert=True)
            return
        on_chain = Decimal("0")
        if balance_service is not None:
            lines = await balance_service.get_wallet_balances(wallet)  # type: ignore[union-attr]
            for line in lines:
                if line.network_key == data["network_key"] and line.symbol == data["symbol"]:
                    on_chain = line.amount
                    break
        reserved = Decimal("0")
        if check_service is not None:
            reserved = await check_service.reserved_amount(  # type: ignore[union-attr]
                user.id, network.id, data["symbol"]
            )
        try:
            await LedgerService(session).transfer(
                sender=user,
                recipient=recipient,
                network_key=data["network_key"],
                symbol=data["symbol"],
                amount=amount,
                on_chain_available=on_chain,
                check_reserved=reserved,
                platform_fee=fee_amt,
                fee_collector=collector,
                fee_usd=fee_svc.fee_usd,
            )
        except Exception as exc:
            await state.clear()
            await _safe_edit(callback, f"{m.fail} Ошибка: {exc}")
            await callback.answer()
            return
        dest = f"@{data['to_username']}"
        await state.clear()
        await _safe_edit(
            callback,
            texts.send_success_text(
                settings,
                dest=dest,
                amount=texts.format_amount(amount),
                symbol=data["symbol"],
                tx_hash="internal",
            ),
        )
        try:
            from app.bot.stickers import send_brand_sticker

            await send_brand_sticker(callback.message, settings, "success")  # type: ignore[arg-type]
        except Exception:
            pass
        await callback.answer()
        to_tg = data.get("to_telegram_id")
        if to_tg:
            try:
                from_label = (
                    f"@{callback.from_user.username}"
                    if callback.from_user.username
                    else callback.from_user.full_name
                )
                await callback.bot.send_message(
                    to_tg,
                    texts.send_incoming_text(
                        settings,
                        amount=texts.format_amount(amount),
                        symbol=data["symbol"],
                        from_label=from_label,
                    ),
                    parse_mode="HTML",
                )
            except Exception:
                pass
        return

    on_chain = Decimal("0")
    if balance_service is not None:
        lines = await balance_service.get_wallet_balances(wallet)  # type: ignore[union-attr]
        for line in lines:
            if line.network_key == data["network_key"] and line.symbol == data["symbol"]:
                on_chain = line.amount
                break
    reserved = Decimal("0")
    network_pre = await NetworkRepository(session).get_by_key(data["network_key"])
    if check_service is not None and network_pre is not None:
        reserved = await check_service.reserved_amount(  # type: ignore[union-attr]
            user.id, network_pre.id, data["symbol"]
        )
    if fee_amt > 0:
        from app.services.ledger_service import LedgerService as _LS

        if network_pre is not None:
            ledger_net = await _LS(session).net_balance(user.id, network_pre.id, data["symbol"])
            free = on_chain + ledger_net - reserved
            if amount + fee_amt > free:
                await state.clear()
                await _safe_edit(
                    callback,
                    f"{m.fail} Недостаточно средств с учётом комиссии "
                    f"${fee_svc.fee_usd} ({texts.format_amount(fee_amt)} {data['symbol']}). "
                    f"Нужно {texts.format_amount(amount + fee_amt)}, доступно {texts.format_amount(free)}.",
                )
                await callback.answer()
                return

    try:
        tx = await tx_service.create_and_broadcast(
            user_id=user.id,
            wallet=wallet,
            network_key=data["network_key"],
            symbol=data["symbol"],
            to_address=data["to_address"],
            amount=amount,
            idempotency_key=None,
            amount_usd=Decimal("0"),
        )
        if fee_amt > 0 and collector is not None:
            remain_on_chain = on_chain - amount
            if remain_on_chain < 0:
                remain_on_chain = Decimal("0")
            await fee_svc.collect(
                payer=user,
                network_key=data["network_key"],
                symbol=data["symbol"],
                fee_amount=fee_amt,
                transfer_ref=getattr(tx, "idempotency_key", None) or f"tx:{tx.id}",
                on_chain_available=remain_on_chain,
                check_reserved=reserved,
                already_debited=Decimal("0"),
            )
            await session.commit()
    except Exception as exc:
        await state.clear()
        await _safe_edit(callback, f"{m.fail} Ошибка: {exc}")
        await callback.answer()
        return

    network = await NetworkRepository(session).get_by_key(data["network_key"])
    explorer = f"{network.explorer_url}/tx/{tx.tx_hash}" if network and tx.tx_hash else ""
    dest = f"@{data['to_username']}" if data.get("to_username") else "адрес"
    await state.clear()
    await _safe_edit(
        callback,
        texts.send_success_text(
            settings,
            dest=dest,
            amount=texts.format_amount(amount),
            symbol=data["symbol"],
            tx_hash=tx.tx_hash or "—",
        ),
        explorer_kb(settings, explorer) if explorer else None,
    )
    try:
        from app.bot.stickers import send_brand_sticker

        await send_brand_sticker(callback.message, settings, "success")  # type: ignore[arg-type]
    except Exception:
        pass
    await callback.answer()

    to_tg = data.get("to_telegram_id")
    if to_tg:
        try:
            from_label = (
                f"@{callback.from_user.username}"
                if callback.from_user.username
                else callback.from_user.full_name
            )
            await callback.bot.send_message(
                to_tg,
                texts.send_incoming_text(
                    settings,
                    amount=texts.format_amount(amount),
                    symbol=data["symbol"],
                    from_label=from_label,
                ),
                parse_mode="HTML",
            )
        except Exception:
            pass
