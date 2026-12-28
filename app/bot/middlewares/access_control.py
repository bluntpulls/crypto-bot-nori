from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject, Update

from app.core.config import Settings
from app.database.enums import UserStatus
from app.database.models import TelegramUserAccess
from app.database.repositories import UserRepository
from app.services.telegram_access_service import is_telegram_user_approved


def _message(event: TelegramObject) -> Message | None:
    if isinstance(event, Update):
        return event.message or event.edited_message
    return event if isinstance(event, Message) else None


def _callback(event: TelegramObject) -> CallbackQuery | None:
    if isinstance(event, Update):
        return event.callback_query
    return event if isinstance(event, CallbackQuery) else None


def _sender(event: TelegramObject):
    if isinstance(event, Update):
        for value in vars(event).values():
            sender = getattr(value, "from_user", None)
            if sender is not None:
                return sender
        return None
    return getattr(event, "from_user", None)


def _is_start(message: Message | None) -> bool:
    if message is None or not message.text:
        return False
    command = message.text.split(maxsplit=1)[0].split("@", maxsplit=1)[0].lower()
    return command == "/start"


class AccessControlMiddleware(BaseMiddleware):
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        message = _message(event)
        callback = _callback(event)
        sender = _sender(event)
        if sender is None or sender.id in self.settings.admin_id_set or _is_start(message):
            return await handler(event, data)

        session = data.get("session")
        if session is None:
            raise RuntimeError("Telegram access control requires a database session")

        access = await session.get(TelegramUserAccess, sender.id)
        user = await UserRepository(session).get_by_telegram_id(sender.id)
        is_approved = await is_telegram_user_approved(
            session,
            sender.id,
            self.settings.admin_id_set,
            access=access,
            user=user,
        )
        if is_approved:
            return await handler(event, data)

        is_blocked = (access is not None and access.status == "blocked") or (
            user is not None and user.status == UserStatus.BLOCKED
        )
        denial = (
            "Доступ заблокирован. Обратитесь в поддержку."
            if is_blocked
            else "Доступ ожидает подтверждения. Отправьте /start, чтобы запросить доступ."
        )
        if message is not None:
            await message.answer(denial)
        elif callback is not None:
            await callback.answer(denial, show_alert=True)
        elif isinstance(event, Update) and event.inline_query is not None:
            await event.inline_query.answer([], cache_time=0, is_personal=True)
        return None
