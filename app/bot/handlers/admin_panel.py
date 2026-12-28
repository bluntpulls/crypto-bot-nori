"""Admin-only Telegram controls for the private NORI wallet."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    WebAppInfo,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.ui.registry import emoji_unicode
from app.core.config import Settings
from app.database.models import SupportedNetwork, Transaction, User, Wallet
from app.services.telegram_access_service import TelegramAccessService

router = Router(name="admin_panel")


def _panel_url(settings: Settings) -> str:
    raw = (settings.miniapp_url or "").rstrip("/")
    if raw.endswith("/miniapp"):
        raw = raw[: -len("/miniapp")]
    base = raw or "http://127.0.0.1:8000"
    return f"{base}/panel/"


def _admin_kb(settings: Settings) -> InlineKeyboardMarkup:
    url = _panel_url(settings)
    panel_button = (
        InlineKeyboardButton(
            text=f"{emoji_unicode('admin')} Веб-панель",
            web_app=WebAppInfo(url=url),
        )
        if url.startswith("https://")
        else InlineKeyboardButton(
            text=f"{emoji_unicode('admin')} Веб-панель",
            url=url,
        )
    )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Пользователи", callback_data="admin:users"),
                InlineKeyboardButton(text="Заявки", callback_data="admin:pending"),
            ],
            [
                InlineKeyboardButton(text="Статистика", callback_data="admin:stats"),
                InlineKeyboardButton(text="Сети", callback_data="admin:networks"),
            ],
            [
                InlineKeyboardButton(text="Транзакции", callback_data="admin:txs"),
                InlineKeyboardButton(text="Режим", callback_data="admin:mode"),
            ],
            [panel_button],
        ]
    )


def _is_admin(user_id: int | None, settings: Settings) -> bool:
    return user_id is not None and user_id in settings.admin_id_set


@router.message(Command("admin"))
async def open_admin(message: Message, settings: Settings) -> None:
    user = message.from_user
    if user is None or not _is_admin(user.id, settings):
        return
    await message.answer(
        f"{emoji_unicode('admin')} <b>NORI ADMIN</b>\n\n"
        "Пользователи, статистика, сети и статусы операций.\n"
        "Администратор не может извлечь приватные ключи или изменить сумму перевода.\n"
        "Команды: /pending · /approve ID · /revoke ID · /block ID",
        reply_markup=_admin_kb(settings),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "admin:pending")
async def admin_pending(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
) -> None:
    if not _is_admin(callback.from_user.id, settings):
        await callback.answer()
        return
    users = await TelegramAccessService(session).list_pending()
    if not users:
        text = "Заявок на доступ нет."
    else:
        text = "Ожидают подтверждения:\n" + "\n".join(
            f"<code>{item.telegram_id}</code>" for item in users
        )
    await callback.message.answer(text, parse_mode="HTML")  # type: ignore[union-attr]
    await callback.answer()


@router.callback_query(F.data == "admin:users")
async def admin_users(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
) -> None:
    if not _is_admin(callback.from_user.id, settings):
        await callback.answer()
        return
    rows = (
        await session.execute(
            select(User.telegram_id, User.status, func.count(Wallet.id))
            .outerjoin(Wallet, Wallet.user_id == User.id)
            .group_by(User.id)
            .order_by(User.id.asc())
            .limit(20)
        )
    ).all()
    if not rows:
        text = "Пользователей пока нет."
    else:
        text = "Пользователи:\n" + "\n".join(
            (
                f"<code>{telegram_id}</code> · "
                f"{status.value if hasattr(status, 'value') else status} · "
                f"кошельков {count}"
            )
            for telegram_id, status, count in rows
        )
    await callback.message.answer(text, parse_mode="HTML")  # type: ignore[union-attr]
    await callback.answer()


@router.callback_query(F.data == "admin:stats")
async def admin_stats(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
) -> None:
    if not _is_admin(callback.from_user.id, settings):
        await callback.answer()
        return
    users = await session.scalar(select(func.count()).select_from(User))
    wallets = await session.scalar(select(func.count()).select_from(Wallet))
    txs = await session.scalar(select(func.count()).select_from(Transaction))
    await callback.message.answer(  # type: ignore[union-attr]
        f"Пользователи: {users or 0}\nКошельки: {wallets or 0}\nТранзакции: {txs or 0}"
    )
    await callback.answer()


@router.callback_query(F.data == "admin:networks")
async def admin_networks(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
) -> None:
    if not _is_admin(callback.from_user.id, settings):
        await callback.answer()
        return
    networks = list(
        await session.scalars(select(SupportedNetwork).order_by(SupportedNetwork.id.asc()))
    )
    lines = [
        f"{network.key} · {'testnet' if network.is_testnet else 'mainnet'} · "
        f"{'on' if network.is_active else 'off'}"
        for network in networks
    ]
    await callback.message.answer("Сети:\n" + "\n".join(lines) if lines else "Сети не найдены.")  # type: ignore[union-attr]
    await callback.answer()


@router.callback_query(F.data == "admin:txs")
async def admin_txs(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings,
) -> None:
    if not _is_admin(callback.from_user.id, settings):
        await callback.answer()
        return
    rows = (
        await session.execute(
            select(Transaction.status, func.count())
            .group_by(Transaction.status)
            .order_by(Transaction.status.asc())
        )
    ).all()
    if not rows:
        text = "Транзакций пока нет."
    else:
        text = "Статусы транзакций:\n" + "\n".join(
            f"{status.value if hasattr(status, 'value') else status}: {count}"
            for status, count in rows
        )
    await callback.message.answer(text)
    await callback.answer()


@router.callback_query(F.data == "admin:mode")
async def admin_mode(callback: CallbackQuery, settings: Settings) -> None:
    if not _is_admin(callback.from_user.id, settings):
        await callback.answer()
        return
    await callback.message.answer(  # type: ignore[union-attr]
        "Режим сети задаётся конфигурацией окружения и не переключается из чата.\n"
        f"NETWORK_MODE={'testnet' if settings.is_testnet else 'mainnet'}\n"
        f"TESTNET_FINANCIAL_EXECUTION_ENABLED="
        f"{settings.testnet_financial_execution_enabled}\n"
        "Mainnet broadcasting remains disabled by application policy."
    )
    await callback.answer()
