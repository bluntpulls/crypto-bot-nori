"""Compatibility helpers backed by the centralized Telegram UI registry."""

from __future__ import annotations

from dataclasses import dataclass
from html import escape

from app.bot.ui.registry import (
    ASSET_UI_REGISTRY,
    BUTTON_EMOJI_KEYS,
    BUTTON_TITLES,
    EMOJI_ALIASES,
    EMOJI_REGISTRY,
    NETWORK_EMOJI_KEYS,
    asset_display_name,
    asset_emoji_key,
    emoji_markup,
    emoji_unicode,
    network_display_name,
    network_emoji_key,
)
from app.bot.ui.registry import (
    custom_emoji_id as registry_custom_emoji_id,
)
from app.core.config import Settings

FALLBACK = {key: spec.fallback for key, spec in EMOJI_REGISTRY.items()}
FALLBACK.update(
    {key: emoji_unicode(value) for key, value in EMOJI_ALIASES.items()}
)
FALLBACK.update(
    {
        "net_ethereum": emoji_unicode("net_ethereum"),
        "net_bsc": emoji_unicode("net_bsc"),
        "net_polygon": emoji_unicode("net_polygon"),
        "net_arbitrum": emoji_unicode("net_arbitrum"),
        "net_base": emoji_unicode("net_base"),
        "net_solana": emoji_unicode("net_solana"),
    }
)

ASSET_TO_KEY = {
    symbol: entry.emoji for symbol, entry in ASSET_UI_REGISTRY.items()
}
NETWORK_TO_KEY = NETWORK_EMOJI_KEYS
ASSET_EMOJI = {
    symbol: emoji_unicode(entry.emoji)
    for symbol, entry in ASSET_UI_REGISTRY.items()
}


@dataclass(frozen=True)
class BrandMarks:
    brand: str
    wallet: str
    balance: str
    deposit: str
    withdraw: str
    history: str
    settings: str
    check: str
    back: str
    ok: str
    wait: str
    fail: str
    open_app: str
    refresh: str
    assets: str
    address: str
    fire: str
    star: str
    exchange: str
    checks: str
    copy: str
    qr: str
    warn: str
    usdt: str
    usdc: str
    sol: str
    eth: str
    bnb: str
    matic: str
    create_check: str
    my_checks: str
    privacy: str
    invite: str
    magic: str
    security: str
    fee: str
    search: str
    user: str
    admin: str
    network: str


def marks(settings: Settings) -> BrandMarks:
    return BrandMarks(
        brand=emoji_markup(settings, "brand"),
        wallet=emoji_markup(settings, "wallet"),
        balance=emoji_markup(settings, "balance"),
        deposit=emoji_markup(settings, "receive"),
        withdraw=emoji_markup(settings, "send"),
        history=emoji_markup(settings, "history"),
        settings=emoji_markup(settings, "settings"),
        check=emoji_markup(settings, "success"),
        back=emoji_markup(settings, "back"),
        ok=emoji_markup(settings, "success"),
        wait=emoji_markup(settings, "pending"),
        fail=emoji_markup(settings, "error"),
        open_app=emoji_markup(settings, "open_app"),
        refresh=emoji_markup(settings, "refresh"),
        assets=emoji_markup(settings, "balance"),
        address=emoji_markup(settings, "address"),
        fire=emoji_markup(settings, "fire"),
        star=emoji_markup(settings, "star"),
        exchange=emoji_markup(settings, "exchange"),
        checks=emoji_markup(settings, "checks"),
        copy=emoji_markup(settings, "copy"),
        qr=emoji_markup(settings, "qr"),
        warn=emoji_markup(settings, "warning"),
        usdt=emoji_markup(settings, "usdt"),
        usdc=emoji_markup(settings, "usdc"),
        sol=emoji_markup(settings, "solana"),
        eth=emoji_markup(settings, "ethereum"),
        bnb=emoji_markup(settings, "bnb"),
        matic=emoji_markup(settings, "polygon"),
        create_check=emoji_markup(settings, "create_check"),
        my_checks=emoji_markup(settings, "my_checks"),
        privacy=emoji_markup(settings, "privacy"),
        invite=emoji_markup(settings, "invite"),
        magic=emoji_markup(settings, "magic"),
        security=emoji_markup(settings, "security"),
        fee=emoji_markup(settings, "fee"),
        search=emoji_markup(settings, "search"),
        user=emoji_markup(settings, "user"),
        admin=emoji_markup(settings, "admin"),
        network=emoji_markup(settings, "network"),
    )


def asset_mark(settings: Settings, symbol: str) -> str:
    return emoji_markup(settings, asset_emoji_key(symbol))


def asset_emoji_id(settings: Settings, symbol: str) -> str | None:
    return registry_custom_emoji_id(settings, asset_emoji_key(symbol))


def network_mark(settings: Settings, key: str) -> str:
    return emoji_markup(settings, network_emoji_key(key))


def network_emoji_id(settings: Settings, key: str) -> str | None:
    return registry_custom_emoji_id(settings, network_emoji_key(key))


def btn(settings: Settings, key: str, title: str) -> str:
    clean = BUTTON_TITLES.get(key, title)
    if title and key in BUTTON_TITLES and title != BUTTON_TITLES[key]:
        clean = title
    emoji_key = BUTTON_EMOJI_KEYS.get(key, key)
    if registry_custom_emoji_id(settings, emoji_key):
        return clean
    glyph = emoji_unicode(emoji_key)
    return f"{glyph} {clean}"


def custom_emoji_id(settings: Settings, key: str) -> str | None:
    return registry_custom_emoji_id(settings, key)


def network_label(
    settings: Settings,
    key: str,
    name: str,
    *,
    is_testnet: bool | None = None,
) -> str:
    label = network_display_name(
        key,
        name,
        is_testnet=settings.is_testnet if is_testnet is None else is_testnet,
    )
    return f"{network_mark(settings, key)} {escape(label)}"


def asset_label(settings: Settings, symbol: str) -> str:
    label = asset_display_name(symbol)
    return f"{asset_mark(settings, symbol)}  {escape(label)}"
