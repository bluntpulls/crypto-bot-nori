"""Admin-only link to the operator panel."""

from __future__ import annotations

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.core.config import Settings

router = Router(name="admin_panel")


def _panel_url(settings: Settings) -> str:
    raw = (settings.miniapp_url or "").rstrip("/")
    if raw.endswith("/miniapp"):
        raw = raw[: -len("/miniapp")]
    base = raw or "http://127.0.0.1:8000"
    return f"{base}/panel/"


@router.message(Command("admin"))
async def open_admin(message: Message, settings: Settings) -> None:
    user = message.from_user
    if user is None or user.id not in settings.admin_id_set:
        return
    url = _panel_url(settings)
    await message.answer(
        "Панель NoriX — все переводы, чеки, комиссии и поиск.\n"
        "Вход по ключу API из .env.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="Открыть панель", url=url)]]
        ),
    )
