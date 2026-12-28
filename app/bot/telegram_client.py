from __future__ import annotations

import logging

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession

from app.core.config import Settings

TELEGRAM_API_TIMEOUT_SECONDS = 30.0


class _TokenRedactionFilter(logging.Filter):
    def __init__(self, token: str) -> None:
        super().__init__()
        self._token = token

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if self._token in message:
            record.msg = message.replace(self._token, "[REDACTED]")
            record.args = ()
        if record.exc_info is not None:
            formatted = logging.Formatter().formatException(record.exc_info)
            if self._token in formatted:
                record.exc_text = formatted.replace(self._token, "[REDACTED]")
                record.exc_info = None
        if record.exc_text and self._token in record.exc_text:
            record.exc_text = record.exc_text.replace(self._token, "[REDACTED]")
        return True


def create_bot(settings: Settings) -> Bot:
    token = settings.bot_token.get_secret_value()
    redaction_filter = _TokenRedactionFilter(token)
    for handler in logging.getLogger().handlers:
        handler.addFilter(redaction_filter)
    return Bot(
        token=token,
        session=AiohttpSession(timeout=TELEGRAM_API_TIMEOUT_SECONDS),
        default=DefaultBotProperties(parse_mode="HTML"),
    )
