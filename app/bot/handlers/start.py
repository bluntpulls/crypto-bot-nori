from __future__ import annotations

from decimal import Decimal

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.keyboards.menus import main_menu_kb, onboarding_kb, onboarding_setup_kb
from app.bot.ui import texts
from app.core.config import Settings
from app.database.repositories import TransactionRepository, UserRepository
from app.database.seed import seed_networks
from app.services.balance_service import BalanceService
from app.services.prefs_service import PrefsService
from app.services.wallet_service import WalletService

router = Router(name="start")


def _split_addresses(wallet) -> tuple[str, str]:
    evm = "—"
    sol = "—"
    for item in wallet.addresses:
        if item.address.startswith("0x"):
            evm = item.address
        else:
            sol = item.address
    return evm, sol


async def render_home(
    *,
    settings: Settings,
    session: AsyncSession,
    telegram_id: int,
    wallet_service: WalletService,
    balance_service: BalanceService,
    prefs: PrefsService,
) -> tuple[str, object, str]:
    """Returns (caption, markup, balance_display for banner)."""
    user = await UserRepository(session).get_by_telegram_id(telegram_id)
    assert user is not None
    wallet = await wallet_service.ensure_user_wallet(user)
    lines = await balance_service.get_wallet_balances(wallet)
    total = sum((line.usd or Decimal("0") for line in lines), Decimal("0"))
    evm, sol = _split_addresses(wallet)
    pending = await TransactionRepository(session).count_open(user.id)
    p = await prefs.get(telegram_id)
    has_usdt = any(line.symbol == "USDT" and line.amount > 0 for line in lines)
    tip = texts.smart_tip(total_usd=total, has_usdt=has_usdt, pending=pending)
    recent = None
    txs = await TransactionRepository(session).list_for_user(user.id, limit=1)
    if txs:
        tx = txs[0]
        from app.bot.branding import marks
        from app.database.enums import TxDirection

        m = marks(settings)
        sign = "+" if tx.direction == TxDirection.DEPOSIT else "−"
        recent = (
            f"{m.history} {sign}{texts.format_amount(Decimal(str(tx.amount)))} "
            f"{tx.asset_symbol}"
        )

    text = texts.wallet_home(
        settings,
        total_usd=total,
        lines=lines,
        evm_address=evm,
        sol_address=sol,
        pending_count=pending,
        hide_balance=p["hide_balance"],
        hide_zero=p["hide_zero"],
        tip=tip,
        recent_line=recent,
        with_banner=True,
    )
    bal = "••••••" if p["hide_balance"] else f"${texts.format_money(total)}"
    return text, main_menu_kb(settings, hide_balance=p["hide_balance"]), bal


async def _send_or_replace_photo(
    target: Message | CallbackQuery,
    *,
    png: bytes,
    caption: str,
    markup,
    filename: str = "norix.png",
) -> None:
    from app.bot.ui.photos import replace_photo

    await replace_photo(
        target, png=png, caption=caption, markup=markup, filename=filename
    )


async def present_home(
    target: Message | CallbackQuery,
    *,
    settings: Settings,
    session: AsyncSession,
    telegram_id: int,
    wallet_service: WalletService,
    balance_service: BalanceService,
    prefs: PrefsService,
    redis=None,
) -> None:
    from app.bot.render_async import wallet_banner_png
    from app.bot.ui.photos import replace_photo

    if isinstance(target, CallbackQuery):
        try:
            await target.answer()
        except Exception:
            pass
    text, markup, bal = await render_home(
        settings=settings,
        session=session,
        telegram_id=telegram_id,
        wallet_service=wallet_service,
        balance_service=balance_service,
        prefs=prefs,
    )
    # Aggressive Telegram file_id reuse for wallet banner (keyed by balance string).
    file_id = None
    cache_key = f"norix:wallet_banner:v4:{bal}"
    if redis is not None:
        try:
            raw = await redis.get(cache_key)
            if raw is not None:
                file_id = raw.decode() if isinstance(raw, bytes) else str(raw)
        except Exception:
            file_id = None

    if file_id:
        new_id = await replace_photo(
            target,
            file_id=file_id,
            caption=text,
            markup=markup,
            filename="norix_wallet.png",
        )
    else:
        png = await wallet_banner_png(balance=bal, subtitle="доступно")
        new_id = await replace_photo(
            target,
            png=png,
            caption=text,
            markup=markup,
            filename="norix_wallet.png",
        )
        if new_id and redis is not None:
            try:
                await redis.setex(cache_key, 60 * 60 * 6, new_id)
            except Exception:
                pass


async def _ensure_user(session: AsyncSession, message: Message):
    users = UserRepository(session)
    assert message.from_user is not None
    user = await users.get_by_telegram_id(message.from_user.id)
    if user is None:
        user = await users.create(
            telegram_id=message.from_user.id,
            username=message.from_user.username,
            language=message.from_user.language_code or "ru",
        )
        await session.commit()
        return user, True
    await users.touch(user, username=message.from_user.username)
    await session.commit()
    return user, False


async def _safe_edit(callback: CallbackQuery, text: str, markup) -> None:
    from app.bot.ui.photos import edit_caption_or_text

    await edit_caption_or_text(callback, text, markup)


async def _send_setup_banner(message: Message, settings: Settings) -> None:
    from aiogram.types import BufferedInputFile

    from app.bot.render_async import banner_png

    png = await banner_png(title="Настройте свой аккаунт", kind="setup")
    photo = BufferedInputFile(png, filename="norix_setup.png")
    await message.answer_photo(
        photo,
        caption=texts.onboarding_welcome(settings),
        reply_markup=onboarding_setup_kb(settings),
        parse_mode="HTML",
    )


@router.message(CommandStart())
async def cmd_start(
    message: Message,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    balance_service: BalanceService,
    check_service: object,
    prefs: PrefsService,
    redis: object = None,
    invoice_service: object = None,
) -> None:
    await seed_networks(session, settings)
    user, is_new = await _ensure_user(session, message)
    assert message.from_user

    payload = ""
    if message.text and " " in message.text:
        payload = message.text.split(maxsplit=1)[1].strip()
    if payload.lower().startswith("check_"):
        from app.bot.handlers.checks import show_claimable_check
        from app.services.check_service import CheckService

        assert isinstance(check_service, CheckService)
        await show_claimable_check(
            message,
            session,
            settings,
            check_service,
            payload.split("_", 1)[1],
            redis=redis,
        )
        return

    if payload.lower().startswith("inv_"):
        from app.bot.handlers.invoices import show_invoice
        from app.services.invoice_service import InvoiceService

        if not isinstance(invoice_service, InvoiceService):
            invoice_service = InvoiceService(
                session, wallet_service, balance_service, check_service  # type: ignore[arg-type]
            )
        await show_invoice(
            message, session, settings, invoice_service, payload.split("_", 1)[1]
        )
        return

    # CryptoBot: create wallet first, then hero setup card for new users
    await wallet_service.ensure_user_wallet(user)

    p = await prefs.get(message.from_user.id)
    force_setup = payload.lower() in {"setup", "onboard", "welcome"}
    if force_setup or is_new or not p["onboarded"]:
        if force_setup:
            await prefs.set_flag(message.from_user.id, "onboarded", False)
        await _send_setup_banner(message, settings)
        return

    try:
        await present_home(
            message,
            settings=settings,
            session=session,
            telegram_id=message.from_user.id,
            wallet_service=wallet_service,
            balance_service=balance_service,
            prefs=prefs,
            redis=redis,
        )
    except RuntimeError as exc:
        await message.answer(str(exc))
        return


@router.callback_query(F.data.startswith("onboard:"))
async def onboard_step(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    balance_service: BalanceService,
    prefs: PrefsService,
    redis: object = None,
) -> None:
    from aiogram.types import BufferedInputFile

    from app.bot.render_async import onboard_slide_png

    action = callback.data.split(":")[1]  # type: ignore[union-attr]
    if action == "done":
        try:
            await callback.answer("Готово")
        except Exception:
            pass
        await prefs.set_flag(callback.from_user.id, "onboarded", True)
        await present_home(
            callback,
            settings=settings,
            session=session,
            telegram_id=callback.from_user.id,
            wallet_service=wallet_service,
            balance_service=balance_service,
            prefs=prefs,
            redis=redis,
        )
        return

    step = int(action)
    # Answer immediately — slide render + media can exceed Telegram's ~callback TTL.
    try:
        await callback.answer()
    except Exception:
        pass
    png = await onboard_slide_png(step)
    photo = BufferedInputFile(png, filename=f"norix_onboard_{step}.png")
    caption = texts.onboarding_slide(settings, step)
    markup = onboarding_kb(settings, step)
    msg = callback.message
    if msg is not None:
        try:
            await msg.delete()
        except Exception:
            pass
        await msg.answer_photo(
            photo, caption=caption, reply_markup=markup, parse_mode="HTML"
        )


@router.callback_query(F.data == "prefs:privacy")
async def prefs_privacy(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    balance_service: BalanceService,
    prefs: PrefsService,
    redis: object = None,
) -> None:
    p = await prefs.toggle(callback.from_user.id, "hide_balance")
    await present_home(
        callback,
        settings=settings,
        session=session,
        telegram_id=callback.from_user.id,
        wallet_service=wallet_service,
        balance_service=balance_service,
        prefs=prefs,
        redis=redis,
    )
    await callback.answer("Скрыто" if p["hide_balance"] else "Показано")


@router.callback_query(F.data == "prefs:zeros")
async def prefs_zeros(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    balance_service: BalanceService,
    prefs: PrefsService,
    redis: object = None,
) -> None:
    p = await prefs.toggle(callback.from_user.id, "hide_zero")
    await present_home(
        callback,
        settings=settings,
        session=session,
        telegram_id=callback.from_user.id,
        wallet_service=wallet_service,
        balance_service=balance_service,
        prefs=prefs,
        redis=redis,
    )
    await callback.answer("Нули скрыты" if p["hide_zero"] else "Нули видны")


@router.message(Command("wallet", "wallets", "balance"))
async def cmd_wallet(
    message: Message,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    balance_service: BalanceService,
    prefs: PrefsService,
    redis: object = None,
) -> None:
    await _ensure_user(session, message)
    try:
        await present_home(
            message,
            settings=settings,
            session=session,
            telegram_id=message.from_user.id,  # type: ignore[union-attr]
            wallet_service=wallet_service,
            balance_service=balance_service,
            prefs=prefs,
            redis=redis,
        )
    except RuntimeError as exc:
        await message.answer(str(exc))
        return


@router.message(Command("help"))
async def cmd_help(message: Message, settings: Settings) -> None:
    from app.bot.keyboards.menus import back_kb

    await message.answer(
        texts.help_text(settings),
        reply_markup=back_kb(settings),
        parse_mode="HTML",
    )


@router.message(Command("checks"))
async def cmd_checks(message: Message, settings: Settings) -> None:
    from aiogram.types import BufferedInputFile

    from app.bot.keyboards.menus import checks_hub_kb
    from app.bot.render_async import banner_png

    png = await banner_png(title="Чеки NoriX", kind="checks")
    await message.answer_photo(
        BufferedInputFile(png, filename="norix_checks.png"),
        caption=texts.checks_hub(settings),
        reply_markup=checks_hub_kb(settings),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "menu:home")
async def menu_home(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    balance_service: BalanceService,
    prefs: PrefsService,
    redis: object = None,
) -> None:
    await present_home(
        callback,
        settings=settings,
        session=session,
        telegram_id=callback.from_user.id,
        wallet_service=wallet_service,
        balance_service=balance_service,
        prefs=prefs,
        redis=redis,
    )


@router.callback_query(F.data == "menu:wallet")
async def menu_wallet_alias(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
    wallet_service: WalletService,
    balance_service: BalanceService,
    prefs: PrefsService,
    redis: object = None,
) -> None:
    await menu_home(
        callback, session, settings, wallet_service, balance_service, prefs, redis=redis
    )
