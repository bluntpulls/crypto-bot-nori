"""NoriX marks — mint custom-emoji pack + unicode fallbacks."""

from __future__ import annotations

from dataclasses import dataclass

from app.core.config import Settings

FALLBACK = {
    "wallet": "🏠",
    "deposit": "⬇️",
    "withdraw": "⬆️",
    "history": "📊",
    "settings": "⚙️",
    "check": "✅",
    "back": "‹",
    "ok": "✅",
    "wait": "⌛",
    "fail": "❌",
    "open_app": "✨",
    "refresh": "🔄",
    "assets": "💰",
    "address": "📍",
    "fire": "🔥",
    "star": "⭐",
    "exchange": "💱",
    "checks": "🔖",
    "copy": "📎",
    "qr": "🔍",
    "warn": "⚠️",
    "usdt": "💎",
    "usdc": "💵",
    "sol": "🪐",
    "eth": "🌐",
    "bnb": "☀️",
    "matic": "🌈",
    "create_check": "🆕",
    "my_checks": "🔖",
    "privacy": "👁",
    "invite": "💌",
    "magic": "⚡️",
    "net_ethereum": "🌐",
    "net_bsc": "☀️",
    "net_polygon": "🌈",
    "net_arbitrum": "🔵",
    "net_base": "🌙",
    "net_solana": "🪐",
    "filter_zero": "💰",
    "explorer": "🔍",
    "share": "💌",
    "claim": "✅",
    "confirm": "✅",
    "cancel": "❌",
    "next": "✨",
    "skip": "❌",
}

ASSET_TO_KEY = {
    "USDT": "usdt",
    "USDC": "usdc",
    "SOL": "sol",
    "ETH": "eth",
    "BNB": "bnb",
    "MATIC": "matic",
    "POL": "matic",
}

NETWORK_TO_KEY = {
    "ethereum": "net_ethereum",
    "bsc": "net_bsc",
    "polygon": "net_polygon",
    "arbitrum": "net_arbitrum",
    "base": "net_base",
    "solana": "net_solana",
}

# Unicode fallbacks used by old imports / button text when CE missing
ASSET_EMOJI = {
    "USDT": FALLBACK["usdt"],
    "USDC": FALLBACK["usdc"],
    "SOL": FALLBACK["sol"],
    "ETH": FALLBACK["eth"],
    "BNB": FALLBACK["bnb"],
    "MATIC": FALLBACK["matic"],
    "POL": FALLBACK["matic"],
}


@dataclass(frozen=True)
class BrandMarks:
    wallet: str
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
    create_check: str
    my_checks: str
    privacy: str
    invite: str
    magic: str


def _ce(emoji_id: str, fallback: str) -> str:
    emoji_id = (emoji_id or "").strip()
    if not emoji_id:
        return fallback
    return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>'


def _id(settings: Settings, key: str) -> str:
    return str(getattr(settings, f"ce_{key}", "") or "").strip()


def marks(settings: Settings) -> BrandMarks:
    return BrandMarks(
        wallet=_ce(_id(settings, "wallet"), FALLBACK["wallet"]),
        deposit=_ce(_id(settings, "deposit"), FALLBACK["deposit"]),
        withdraw=_ce(_id(settings, "withdraw"), FALLBACK["withdraw"]),
        history=_ce(_id(settings, "history"), FALLBACK["history"]),
        settings=_ce(_id(settings, "settings"), FALLBACK["settings"]),
        check=_ce(_id(settings, "check") or _id(settings, "ok"), FALLBACK["check"]),
        back=_ce(_id(settings, "back"), FALLBACK["back"]),
        ok=_ce(_id(settings, "ok"), FALLBACK["ok"]),
        wait=_ce(_id(settings, "wait"), FALLBACK["wait"]),
        fail=_ce(_id(settings, "fail"), FALLBACK["fail"]),
        open_app=_ce(_id(settings, "open_app"), FALLBACK["open_app"]),
        refresh=_ce(_id(settings, "refresh"), FALLBACK["refresh"]),
        assets=_ce(_id(settings, "assets"), FALLBACK["assets"]),
        address=_ce(_id(settings, "address"), FALLBACK["address"]),
        fire=_ce(_id(settings, "fire"), FALLBACK["fire"]),
        star=_ce(_id(settings, "star"), FALLBACK["star"]),
        exchange=_ce(_id(settings, "exchange"), FALLBACK["exchange"]),
        checks=_ce(_id(settings, "checks"), FALLBACK["checks"]),
        copy=_ce(_id(settings, "copy"), FALLBACK["copy"]),
        qr=_ce(_id(settings, "qr"), FALLBACK["qr"]),
        warn=_ce(_id(settings, "warn"), FALLBACK["warn"]),
        usdt=_ce(_id(settings, "usdt"), FALLBACK["usdt"]),
        create_check=_ce(
            _id(settings, "create_check") or _id(settings, "checks"), FALLBACK["create_check"]
        ),
        my_checks=_ce(_id(settings, "my_checks") or _id(settings, "checks"), FALLBACK["my_checks"]),
        privacy=_ce(_id(settings, "privacy"), FALLBACK["privacy"]),
        invite=_ce(_id(settings, "invite") or _id(settings, "star"), FALLBACK["invite"]),
        magic=_ce(_id(settings, "magic"), FALLBACK["magic"]),
    )


def asset_mark(settings: Settings, symbol: str) -> str:
    key = ASSET_TO_KEY.get(symbol.upper())
    if key:
        return _ce(_id(settings, key), FALLBACK.get(key, "💠"))
    return "💠"


def asset_emoji_id(settings: Settings, symbol: str) -> str | None:
    key = ASSET_TO_KEY.get(symbol.upper())
    if not key:
        return None
    return _id(settings, key) or None


def network_mark(settings: Settings, key: str) -> str:
    ce_key = NETWORK_TO_KEY.get(key)
    if ce_key:
        return _ce(_id(settings, ce_key), FALLBACK.get(ce_key, "🔻"))
    return "🔻"


def network_emoji_id(settings: Settings, key: str) -> str | None:
    ce_key = NETWORK_TO_KEY.get(key)
    if not ce_key:
        return None
    return _id(settings, ce_key) or None


def btn(settings: Settings, key: str, title: str) -> str:
    titles = {
        "back": "Назад",
        "open_app": "Открыть приложение",
        "confirm": "Подтвердить",
        "cancel": "Отмена",
        "explorer": "В обозревателе",
        "refresh": "Обновить",
        "qr": "QR-код",
        "copy": "Копировать",
        "quick_usdt": "USDT · Solana",
        "addresses": "Адреса",
        "checks": "Чеки",
        "create_check": "Создать чек",
        "my_checks": "Мои чеки",
        "exchange": "Обмен",
        "deposit": "Получить",
        "withdraw": "Отправить",
        "history": "История",
        "assets": "Активы",
        "settings": "Ещё",
        "wallet": "Кошелёк",
        "check": "Помощь",
        "claim": "Получить",
        "share": "Отправить",
        "privacy": "Скрыть баланс",
        "privacy_show": "Показать баланс",
        "invite": "Пригласить",
        "magic": "USDT · Solana",
        "filter_zero": "Нули",
        "next": "Далее",
        "skip": "Пропустить",
        "send_friend": "Отправить другу",
        "send_card": "Отправить карточкой",
        "forward": "Переслать",
    }
    clean = titles.get(key, title)
    # Keep caller title when it's a custom label (e.g. "Отменить 1 USDT")
    if title and key in titles and title != titles[key]:
        clean = title
    id_key = "privacy" if key == "privacy_show" else key
    if key == "quick_usdt":
        id_key = "magic"
    if key == "next":
        id_key = "open_app"
    if key == "skip":
        id_key = "fail"
    if key == "send_friend":
        id_key = "invite"
    if key == "send_card":
        id_key = "magic"
    if key == "forward":
        id_key = "share"
    if custom_emoji_id(settings, id_key) or custom_emoji_id(settings, key):
        return clean
    glyph = FALLBACK.get(id_key) or FALLBACK.get(key, "·")
    if key == "back":
        return f"{glyph} {clean}"
    return f"{glyph}  {clean}"


def custom_emoji_id(settings: Settings, key: str) -> str | None:
    aliases = {
        "quick_usdt": "magic",
        "create_check": "create_check",
        "my_checks": "my_checks",
        "privacy_show": "privacy",
        "claim": "ok",
        "confirm": "ok",
        "cancel": "fail",
        "check": "ok",
        "invite": "invite",
        "next": "open_app",
        "skip": "fail",
        "share": "invite",
        "filter_zero": "assets",
        "addresses": "address",
        "explorer": "qr",
        "send_friend": "invite",
        "send_card": "magic",
        "forward": "invite",
        "wallet": "wallet",
    }
    lookup = aliases.get(key, key)
    value = _id(settings, lookup) or _id(settings, key)
    return value or None


def network_label(settings: Settings, key: str, name: str) -> str:
    return f"{network_mark(settings, key)}  {name}"


def asset_label(settings: Settings, symbol: str) -> str:
    return f"{asset_mark(settings, symbol)}  {symbol}"
