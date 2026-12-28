from __future__ import annotations

from html import escape

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.branding import marks
from app.core.config import Settings
from app.services.telegram_access_service import TelegramAccessService

router = Router(name="user_access")
MAX_TELEGRAM_ID = 9_223_372_036_854_775_807


def _admin_id(message: Message, settings: Settings) -> int | None:
    if message.from_user is None or message.from_user.id not in settings.admin_id_set:
        return None
    return message.from_user.id


def _target_id(message: Message) -> int | None:
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        return None
    target_id = int(parts[1])
    return target_id if 0 < target_id <= MAX_TELEGRAM_ID else None


@router.message(Command("pending"))
async def list_pending_users(
    message: Message,
    session: AsyncSession,
    settings: Settings,
) -> None:
    if _admin_id(message, settings) is None:
        return
    users = await TelegramAccessService(session).list_pending()
    m = marks(settings)
    if not users:
        await message.answer(
            f"{m.admin} <b>NORI ADMIN</b>\n\nЗапросов на доступ нет.",
            parse_mode="HTML",
        )
        return
    lines = [
        (
            f"<code>{user.telegram_id}</code> — @{escape(user.username)}"
            if user.username
            else f"<code>{user.telegram_id}</code>"
        )
        for user in users
    ]
    await message.answer(
        f"{m.admin} <b>NORI ADMIN</b>\n\n"
        "Ожидают подтверждения:\n"
        + "\n".join(lines),
        parse_mode="HTML",
    )


@router.message(Command("approve"))
async def approve_user(
    message: Message,
    session: AsyncSession,
    settings: Settings,
) -> None:
    admin_id = _admin_id(message, settings)
    if admin_id is None:
        return
    target_id = _target_id(message)
    if target_id is None:
        await message.answer(
            "Формат: <code>/approve &lt;telegram_user_id&gt;</code>",
            parse_mode="HTML",
        )
        return
    if target_id in settings.admin_id_set:
        await message.answer(
            "Доступ администратора нельзя менять этой командой."
        )
        return

    user = await TelegramAccessService(session).approve(
        target_id,
        admin_id,
        username=None,
        language=None,
    )
    await session.commit()
    await message.answer(
        f"{marks(settings).ok} Доступ открыт для <code>{user.telegram_id}</code>.",
        parse_mode="HTML",
    )


@router.message(Command("revoke"))
async def revoke_user(
    message: Message,
    session: AsyncSession,
    settings: Settings,
) -> None:
    admin_id = _admin_id(message, settings)
    if admin_id is None:
        return
    target_id = _target_id(message)
    if target_id is None:
        await message.answer(
            "Формат: <code>/revoke &lt;telegram_user_id&gt;</code>",
            parse_mode="HTML",
        )
        return
    if target_id in settings.admin_id_set:
        await message.answer(
            "Доступ администратора нельзя менять этой командой."
        )
        return

    await TelegramAccessService(session).revoke(target_id, admin_id)
    await session.commit()
    await message.answer(
        f"{marks(settings).fail} Доступ отозван для <code>{target_id}</code>.",
        parse_mode="HTML",
    )


@router.message(Command("block"))
async def block_user(
    message: Message,
    session: AsyncSession,
    settings: Settings,
) -> None:
    admin_id = _admin_id(message, settings)
    if admin_id is None:
        return
    target_id = _target_id(message)
    if target_id is None:
        await message.answer(
            "Формат: <code>/block &lt;telegram_user_id&gt;</code>",
            parse_mode="HTML",
        )
        return
    if target_id in settings.admin_id_set:
        await message.answer(
            "Доступ администратора нельзя менять этой командой."
        )
        return

    await TelegramAccessService(session).block(target_id, admin_id)
    await session.commit()
    await message.answer(
        f"{marks(settings).fail} Доступ заблокирован для <code>{target_id}</code>.",
        parse_mode="HTML",
    )
