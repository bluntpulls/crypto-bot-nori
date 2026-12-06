"""Send branded stickers (CryptoBot-style moments)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from aiogram import Bot
from aiogram.types import FSInputFile, Message

from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)

ASSETS = Path(__file__).resolve().parent / "assets" / "stickers"

# Cached Telegram file_ids after first upload (per process)
_FILE_IDS: dict[str, str] = {}


@lru_cache
def _sticker_path(name: str) -> Path | None:
    path = ASSETS / f"{name}.webp"
    return path if path.exists() else None


async def send_brand_sticker(
    message: Message,
    settings: Settings,
    name: str = "welcome",
) -> None:
    """Send a sticker if configured file_id or local webp exists."""
    env_map = {
        "welcome": getattr(settings, "sticker_welcome", "") or "",
        "deposit": getattr(settings, "sticker_deposit", "") or "",
        "success": getattr(settings, "sticker_success", "") or "",
        "wallet": getattr(settings, "sticker_wallet", "") or "",
    }
    file_id = (env_map.get(name) or _FILE_IDS.get(name) or "").strip()
    try:
        if file_id:
            await message.answer_sticker(file_id)
            return
        path = _sticker_path(name) or _sticker_path("welcome")
        if path is None:
            return
        msg = await message.answer_sticker(FSInputFile(path))
        if msg.sticker and msg.sticker.file_id:
            _FILE_IDS[name] = msg.sticker.file_id
    except Exception as exc:
        logger.warning(
            "sticker_failed",
            name=name,
            error_category=type(exc).__name__,
        )


async def warm_stickers(bot: Bot, settings: Settings, chat_id: int) -> None:
    """Optional: no-op placeholder for future pre-upload."""
    _ = (bot, settings, chat_id)
