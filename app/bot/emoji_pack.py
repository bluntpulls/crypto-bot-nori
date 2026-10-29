"""Create / load NoriX custom emoji sticker set for the bot."""

from __future__ import annotations

import json
from pathlib import Path

from aiogram import Bot
from aiogram.types import FSInputFile, InputSticker

from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)

EMOJI_DIR = Path(__file__).resolve().parent / "assets" / "emoji"
CACHE_FILE = Path(__file__).resolve().parents[2] / ".aura_emoji_ids.json"

# Bump to force re-upload when icon art changes.
PACK_VERSION = 3
SET_PREFIX = "norix_mint_v3"

# key -> associated unicode for Telegram sticker emoji_list
PACK_ITEMS: list[tuple[str, str]] = [
    ("wallet", "💠"),
    ("deposit", "📥"),
    ("withdraw", "📤"),
    ("checks", "🎫"),
    ("create_check", "➕"),
    ("my_checks", "🔖"),
    ("ok", "✅"),
    ("fail", "❌"),
    ("check", "✅"),
    ("usdt", "💵"),
    ("usdc", "💲"),
    ("sol", "🪐"),
    ("eth", "🌐"),
    ("bnb", "☀️"),
    ("matic", "🟣"),
    ("star", "⭐"),
    ("fire", "🔥"),
    ("copy", "📋"),
    ("qr", "📷"),
    ("settings", "⚙️"),
    ("history", "📊"),
    ("assets", "💰"),
    ("open_app", "✨"),
    ("warn", "⚠️"),
    ("magic", "⚡️"),
    ("refresh", "🔄"),
    ("address", "📍"),
    ("exchange", "💱"),
    ("wait", "⌛"),
    ("privacy", "👁"),
    ("invite", "💌"),
    ("back", "◀️"),
    ("net_ethereum", "🔷"),
    ("net_bsc", "🟡"),
    ("net_polygon", "🟣"),
    ("net_arbitrum", "🔵"),
    ("net_base", "⚪"),
    ("net_solana", "🟢"),
]

ENV_MAP = {
    "wallet": "CE_WALLET",
    "deposit": "CE_DEPOSIT",
    "withdraw": "CE_WITHDRAW",
    "checks": "CE_CHECKS",
    "ok": "CE_OK",
    "fail": "CE_FAIL",
    "usdt": "CE_USDT",
    "usdc": "CE_USDC",
    "sol": "CE_SOL",
    "eth": "CE_ETH",
    "bnb": "CE_BNB",
    "matic": "CE_MATIC",
    "net_ethereum": "CE_NET_ETHEREUM",
    "net_bsc": "CE_NET_BSC",
    "net_polygon": "CE_NET_POLYGON",
    "net_arbitrum": "CE_NET_ARBITRUM",
    "net_base": "CE_NET_BASE",
    "net_solana": "CE_NET_SOLANA",
    "star": "CE_STAR",
    "fire": "CE_FIRE",
    "copy": "CE_COPY",
    "qr": "CE_QR",
    "settings": "CE_SETTINGS",
    "history": "CE_HISTORY",
    "assets": "CE_ASSETS",
    "open_app": "CE_OPEN_APP",
    "warn": "CE_WARN",
    "magic": "CE_MAGIC",
    "refresh": "CE_REFRESH",
    "address": "CE_ADDRESS",
    "exchange": "CE_EXCHANGE",
    "wait": "CE_WAIT",
    "privacy": "CE_PRIVACY",
    "invite": "CE_INVITE",
    "create_check": "CE_CREATE_CHECK",
    "check": "CE_CHECK",
    "back": "CE_BACK",
    "my_checks": "CE_MY_CHECKS",
}


def load_cached_ids() -> dict[str, str]:
    if CACHE_FILE.exists():
        try:
            data = json.loads(CACHE_FILE.read_text())
            if int(data.get("_version", 0)) != PACK_VERSION:
                return {}
            return {k: v for k, v in data.items() if not k.startswith("_") and isinstance(v, str)}
        except Exception:
            return {}
    return {}


def save_cached_ids(ids: dict[str, str]) -> None:
    payload = {"_version": PACK_VERSION, **ids}
    CACHE_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2))


def apply_ids_to_env_file(ids: dict[str, str], env_path: Path) -> None:
    if not env_path.exists() or not ids:
        return
    lines = env_path.read_text().splitlines()
    existing = {line.split("=", 1)[0] for line in lines if "=" in line and not line.startswith("#")}
    out = list(lines)
    # refresh comment
    for i, line in enumerate(out):
        if "Custom emoji" in line or "NewsEmoji" in line:
            out[i] = "# Custom emoji — NoriX mint pack (auto)"
            break
    for key, emoji_id in ids.items():
        env_key = ENV_MAP.get(key)
        if not env_key:
            continue
        row = f"{env_key}={emoji_id}"
        replaced = False
        for i, line in enumerate(out):
            if line.startswith(f"{env_key}="):
                out[i] = row
                replaced = True
                break
        if not replaced and env_key not in existing:
            out.append(row)
    if out and out[-1] != "":
        out.append("")
    env_path.write_text("\n".join(out) + ("\n" if out else ""))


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

    me = await bot.get_me()
    username = (me.username or "bot").lower()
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
                        logger.warning("emoji_add_failed", key=key, error=str(exc))
                existing = await bot.get_sticker_set(set_name)
                ids = _ids_from_set(existing.stickers, keys_order)
            if ids:
                save_cached_ids(ids)
                apply_ids_to_env_file(ids, Path(".env"))
                logger.info("emoji_pack_loaded", name=set_name, count=len(ids))
                return ids
        except Exception:
            pass

        await bot.create_new_sticker_set(
            user_id=owner_id,
            name=set_name,
            title="NoriX Mint",
            stickers=stickers[:50],
            sticker_type="custom_emoji",
        )
        created = await bot.get_sticker_set(set_name)
        ids = _ids_from_set(created.stickers, keys_order)
        save_cached_ids(ids)
        apply_ids_to_env_file(ids, Path(".env"))
        logger.info("emoji_pack_created", name=set_name, count=len(ids))
        return ids
    except Exception as exc:
        logger.warning("emoji_pack_failed", error=str(exc))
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
    attr = {
        "wallet": "ce_wallet",
        "deposit": "ce_deposit",
        "withdraw": "ce_withdraw",
        "checks": "ce_checks",
        "ok": "ce_ok",
        "fail": "ce_fail",
        "usdt": "ce_usdt",
        "usdc": "ce_usdc",
        "sol": "ce_sol",
        "eth": "ce_eth",
        "bnb": "ce_bnb",
        "matic": "ce_matic",
        "net_ethereum": "ce_net_ethereum",
        "net_bsc": "ce_net_bsc",
        "net_polygon": "ce_net_polygon",
        "net_arbitrum": "ce_net_arbitrum",
        "net_base": "ce_net_base",
        "net_solana": "ce_net_solana",
        "star": "ce_star",
        "fire": "ce_fire",
        "copy": "ce_copy",
        "qr": "ce_qr",
        "settings": "ce_settings",
        "history": "ce_history",
        "assets": "ce_assets",
        "open_app": "ce_open_app",
        "warn": "ce_warn",
        "magic": "ce_magic",
        "refresh": "ce_refresh",
        "address": "ce_address",
        "exchange": "ce_exchange",
        "wait": "ce_wait",
        "privacy": "ce_privacy",
        "invite": "ce_invite",
        "create_check": "ce_create_check",
        "check": "ce_check",
        "back": "ce_back",
        "my_checks": "ce_my_checks",
    }
    for key, emoji_id in ids.items():
        field = attr.get(key)
        if field and hasattr(settings, field):
            setattr(settings, field, emoji_id)
