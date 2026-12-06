"""Create / load NORI custom emoji sticker set for the bot."""

from __future__ import annotations

import json
from pathlib import Path

from aiogram import Bot
from aiogram.types import FSInputFile, InputSticker

from app.bot.ui.registry import (
    EMOJI_PACK_ITEMS,
    EMOJI_PACK_SETTINGS_FIELDS,
    emoji_unicode,
)
from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)

EMOJI_DIR = Path(__file__).resolve().parent / "assets" / "emoji"
CACHE_FILE = Path(__file__).resolve().parents[2] / ".aura_emoji_ids.json"

# Bump to force re-upload when icon art changes.
PACK_VERSION = 3
SET_PREFIX = "norix_mint_v3"

PACK_ITEMS: list[tuple[str, str]] = [
    (key, emoji_unicode(emoji_key)) for key, emoji_key in EMOJI_PACK_ITEMS
]


def load_cached_ids() -> dict[str, str]:
    if CACHE_FILE.exists():
        try:
            data = json.loads(CACHE_FILE.read_text())
            if int(data.get("_version", 0)) != PACK_VERSION:
                return {}
            return {k: v for k, v in data.items() if not k.startswith("_") and isinstance(v, str)}
        except (OSError, TypeError, ValueError):
            return {}
    return {}


def save_cached_ids(ids: dict[str, str]) -> None:
    payload = {"_version": PACK_VERSION, **ids}
    CACHE_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2))


def _build_stickers() -> tuple[list[InputSticker], list[str]]:
    stickers: list[InputSticker] = []
    keys_order: list[str] = []
    for key, emoji in PACK_ITEMS:
        path = EMOJI_DIR / f"{key}.webp"
        if not path.exists():
            continue
        stickers.append(
            InputSticker(
                sticker=FSInputFile(path),
                format="static",
                emoji_list=[emoji],
                keywords=[key, "norix", "mint"],
            )
        )
        keys_order.append(key)
    return stickers, keys_order


async def ensure_emoji_pack(bot: Bot, settings: Settings) -> dict[str, str]:
    """Create custom emoji set if missing; return {key: custom_emoji_id}."""
    cached = load_cached_ids()
    if len(cached) >= 12:
        logger.info("emoji_pack_cached", count=len(cached), version=PACK_VERSION)
        return cached

    owner_ids = list(settings.admin_id_set)
    if not owner_ids:
        logger.warning("emoji_pack_skip_no_admin")
        return cached

    username = (settings.bot_username or "bot").lower()
    set_name = f"{SET_PREFIX}_by_{username}"
    owner_id = owner_ids[0]

    stickers, keys_order = _build_stickers()
    if not stickers:
        logger.warning("emoji_pack_no_assets")
        return cached

    try:
        try:
            existing = await bot.get_sticker_set(set_name)
            ids = _ids_from_set(existing.stickers, keys_order)
            # If set is incomplete vs local assets, try to add missing
            if len(ids) < len(keys_order):
                have = set(ids)
                for idx, key in enumerate(keys_order):
                    if key in have:
                        continue
                    try:
                        await bot.add_sticker_to_set(
                            user_id=owner_id,
                            name=set_name,
                            sticker=stickers[idx],
                        )
                    except Exception as exc:
                        logger.warning(
                            "emoji_add_failed",
                            key=key,
                            error_category=type(exc).__name__,
                        )
                existing = await bot.get_sticker_set(set_name)
                ids = _ids_from_set(existing.stickers, keys_order)
            if ids:
                save_cached_ids(ids)
                logger.info("emoji_pack_loaded", name=set_name, count=len(ids))
                return ids
        except Exception:
            pass

        await bot.create_new_sticker_set(
            user_id=owner_id,
            name=set_name,
            title="NORI Mint",
            stickers=stickers[:50],
            sticker_type="custom_emoji",
        )
        created = await bot.get_sticker_set(set_name)
        ids = _ids_from_set(created.stickers, keys_order)
        save_cached_ids(ids)
        logger.info("emoji_pack_created", name=set_name, count=len(ids))
        return ids
    except Exception as exc:
        logger.warning(
            "emoji_pack_failed",
            error_category=type(exc).__name__,
        )
        return cached


def _ids_from_set(stickers, keys_order: list[str]) -> dict[str, str]:
    ids: dict[str, str] = {}
    for idx, sticker in enumerate(stickers):
        if not sticker.custom_emoji_id:
            continue
        if idx < len(keys_order):
            ids[keys_order[idx]] = sticker.custom_emoji_id
    return ids


def patch_settings_from_ids(settings: Settings, ids: dict[str, str]) -> None:
    """Mutate settings object in-memory so marks()/buttons pick up IDs without restart."""
    for key, emoji_id in ids.items():
        field = EMOJI_PACK_SETTINGS_FIELDS.get(key)
        if field and hasattr(settings, field):
            setattr(settings, field, emoji_id)
