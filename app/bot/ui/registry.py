from __future__ import annotations

import re
from dataclasses import dataclass
from html import escape
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.core.config import Settings


class EmojiKey:
    BRAND = "brand"
    WALLET = "wallet"
    BALANCE = "balance"
    RECEIVE = "receive"
    SEND = "send"
    HISTORY = "history"
    SETTINGS = "settings"
    NETWORK = "network"
    ETHEREUM = "ethereum"
    BNB = "bnb"
    POLYGON = "polygon"
    SOLANA = "solana"
    TRON = "tron"
    ARBITRUM = "arbitrum"
    BASE = "base"
    USDT = "usdt"
    USDC = "usdc"
    SUCCESS = "success"
    ERROR = "error"
    WARNING = "warning"
    PENDING = "pending"
    CONFIRM = "confirm"
    CANCEL = "cancel"
    BACK = "back"
    SECURITY = "security"
    FEE = "fee"
    ADDRESS = "address"
    QR = "qr"
    SEARCH = "search"
    USER = "user"
    ADMIN = "admin"
    HELP = "help"
    COPY = "copy"
    CHECKS = "checks"
    GIFT = "gift"
    REFRESH = "refresh"
    INVITE = "invite"
    EXCHANGE = "exchange"
    PRIVACY = "privacy"
    ZERO_FILTER = "zero_filter"
    OPEN_APP = "open_app"
    MAGIC = "magic"
    CREATE_CHECK = "create_check"
    MY_CHECKS = "my_checks"
    FIRE = "fire"
    STAR = "star"
    EDIT = "edit"
    ARCHIVE = "archive"
    ADD = "add"
    MORE = "more"


@dataclass(frozen=True)
class EmojiSpec:
    fallback: str
    settings_field: str | None = None


EMOJI_REGISTRY: dict[str, EmojiSpec] = {
    EmojiKey.BRAND: EmojiSpec("💎"),
    EmojiKey.WALLET: EmojiSpec("👛", "ce_wallet"),
    EmojiKey.BALANCE: EmojiSpec("💰", "ce_assets"),
    EmojiKey.RECEIVE: EmojiSpec("📥", "ce_deposit"),
    EmojiKey.SEND: EmojiSpec("📤", "ce_withdraw"),
    EmojiKey.HISTORY: EmojiSpec("📊", "ce_history"),
    EmojiKey.SETTINGS: EmojiSpec("⚙️", "ce_settings"),
    EmojiKey.NETWORK: EmojiSpec("🌐"),
    EmojiKey.ETHEREUM: EmojiSpec("🟣", "ce_eth"),
    EmojiKey.BNB: EmojiSpec("🟡", "ce_bnb"),
    EmojiKey.POLYGON: EmojiSpec("🟪", "ce_matic"),
    EmojiKey.SOLANA: EmojiSpec("🟢", "ce_sol"),
    EmojiKey.TRON: EmojiSpec("🔴"),
    EmojiKey.ARBITRUM: EmojiSpec("🔵", "ce_net_arbitrum"),
    EmojiKey.BASE: EmojiSpec("🔷", "ce_net_base"),
    EmojiKey.USDT: EmojiSpec("💵", "ce_usdt"),
    EmojiKey.USDC: EmojiSpec("💲", "ce_usdc"),
    EmojiKey.SUCCESS: EmojiSpec("✅", "ce_ok"),
    EmojiKey.ERROR: EmojiSpec("❌", "ce_fail"),
    EmojiKey.WARNING: EmojiSpec("⚠️", "ce_warn"),
    EmojiKey.PENDING: EmojiSpec("⏳", "ce_wait"),
    EmojiKey.CONFIRM: EmojiSpec("✅", "ce_ok"),
    EmojiKey.CANCEL: EmojiSpec("✖️", "ce_fail"),
    EmojiKey.BACK: EmojiSpec("◀️", "ce_back"),
    EmojiKey.SECURITY: EmojiSpec("🔒"),
    EmojiKey.FEE: EmojiSpec("🧾"),
    EmojiKey.ADDRESS: EmojiSpec("📍", "ce_address"),
    EmojiKey.QR: EmojiSpec("📷", "ce_qr"),
    EmojiKey.SEARCH: EmojiSpec("🔎"),
    EmojiKey.USER: EmojiSpec("👤"),
    EmojiKey.ADMIN: EmojiSpec("🛡️"),
    EmojiKey.HELP: EmojiSpec("❔"),
    EmojiKey.COPY: EmojiSpec("📋", "ce_copy"),
    EmojiKey.CHECKS: EmojiSpec("🎫", "ce_checks"),
    EmojiKey.GIFT: EmojiSpec("🎁"),
    EmojiKey.REFRESH: EmojiSpec("🔄", "ce_refresh"),
    EmojiKey.INVITE: EmojiSpec("👥", "ce_invite"),
    EmojiKey.EXCHANGE: EmojiSpec("⇄", "ce_exchange"),
    EmojiKey.PRIVACY: EmojiSpec("👁", "ce_privacy"),
    EmojiKey.ZERO_FILTER: EmojiSpec("◉", "ce_assets"),
    EmojiKey.OPEN_APP: EmojiSpec("✨", "ce_open_app"),
    EmojiKey.MAGIC: EmojiSpec("⚡️", "ce_magic"),
    EmojiKey.CREATE_CHECK: EmojiSpec("➕", "ce_create_check"),
    EmojiKey.MY_CHECKS: EmojiSpec("🗂️", "ce_my_checks"),
    EmojiKey.FIRE: EmojiSpec("🔥", "ce_fire"),
    EmojiKey.STAR: EmojiSpec("⭐", "ce_star"),
    EmojiKey.EDIT: EmojiSpec("✏️"),
    EmojiKey.ARCHIVE: EmojiSpec("📦"),
    EmojiKey.ADD: EmojiSpec("➕"),
    EmojiKey.MORE: EmojiSpec("🧭"),
    "net_ethereum": EmojiSpec("🟣", "ce_net_ethereum"),
    "net_bsc": EmojiSpec("🟡", "ce_net_bsc"),
    "net_polygon": EmojiSpec("🟪", "ce_net_polygon"),
    "net_arbitrum": EmojiSpec("🔵", "ce_net_arbitrum"),
    "net_base": EmojiSpec("🔷", "ce_net_base"),
    "net_solana": EmojiSpec("🟢", "ce_net_solana"),
}

EMOJI_ALIASES = {
    "deposit": EmojiKey.RECEIVE,
    "withdraw": EmojiKey.SEND,
    "assets": EmojiKey.BALANCE,
    "ok": EmojiKey.SUCCESS,
    "fail": EmojiKey.ERROR,
    "warn": EmojiKey.WARNING,
    "wait": EmojiKey.PENDING,
    "check": EmojiKey.SUCCESS,
    "eth": EmojiKey.ETHEREUM,
    "matic": EmojiKey.POLYGON,
    "pol": EmojiKey.POLYGON,
    "sol": EmojiKey.SOLANA,
    "filter_zero": EmojiKey.ZERO_FILTER,
    "explorer": EmojiKey.SEARCH,
    "share": EmojiKey.INVITE,
    "claim": EmojiKey.SUCCESS,
    "quick_usdt": EmojiKey.MAGIC,
    "privacy_show": EmojiKey.PRIVACY,
    "next": EmojiKey.OPEN_APP,
    "skip": EmojiKey.ERROR,
    "forward": EmojiKey.INVITE,
    "send_friend": EmojiKey.INVITE,
    "send_card": EmojiKey.MAGIC,
    "addresses": EmojiKey.ADDRESS,
}

@dataclass(frozen=True)
class NetworkPresentation:
    name: str
    emoji: str


@dataclass(frozen=True)
class AssetPresentation:
    emoji: str
    priority: int


ASSET_UI_REGISTRY: dict[str, AssetPresentation] = {
    "USDT": AssetPresentation(EmojiKey.USDT, 0),
    "USDC": AssetPresentation(EmojiKey.USDC, 1),
    "SOL": AssetPresentation(EmojiKey.SOLANA, 2),
    "ETH": AssetPresentation(EmojiKey.ETHEREUM, 3),
    "BNB": AssetPresentation(EmojiKey.BNB, 4),
    "MATIC": AssetPresentation(EmojiKey.POLYGON, 5),
    "POL": AssetPresentation(EmojiKey.POLYGON, 5),
    "TRX": AssetPresentation(EmojiKey.TRON, 6),
}


NETWORK_UI_REGISTRY = {
    "ethereum": NetworkPresentation("Ethereum", "net_ethereum"),
    "ethereum_mainnet": NetworkPresentation("Ethereum", "net_ethereum"),
    "bsc": NetworkPresentation("BNB Smart Chain", "net_bsc"),
    "bsc_mainnet": NetworkPresentation("BNB Smart Chain", "net_bsc"),
    "polygon": NetworkPresentation("Polygon", "net_polygon"),
    "polygon_mainnet": NetworkPresentation("Polygon", "net_polygon"),
    "arbitrum": NetworkPresentation("Arbitrum", "net_arbitrum"),
    "arbitrum_mainnet": NetworkPresentation("Arbitrum", "net_arbitrum"),
    "base": NetworkPresentation("Base", "net_base"),
    "base_mainnet": NetworkPresentation("Base", "net_base"),
    "solana": NetworkPresentation("Solana", "net_solana"),
    "solana_mainnet": NetworkPresentation("Solana", "net_solana"),
    "tron_shasta": NetworkPresentation("TRON", EmojiKey.TRON),
    "tron_mainnet": NetworkPresentation("TRON", EmojiKey.TRON),
}

USDT_NETWORK_ORDER = {
    "tron_mainnet": 0,
    "tron_shasta": 0,
    "ethereum_mainnet": 1,
    "ethereum": 1,
    "arbitrum_mainnet": 2,
    "arbitrum": 2,
    "bsc_mainnet": 3,
    "bsc": 3,
    "polygon_mainnet": 4,
    "polygon": 4,
    "solana_mainnet": 5,
    "solana": 5,
    "base_mainnet": 6,
    "base": 6,
}

NETWORK_EMOJI_KEYS = {
    key: presentation.emoji for key, presentation in NETWORK_UI_REGISTRY.items()
}

NETWORK_TEST_MARKERS = (
    "testnet",
    "test net",
    "devnet",
    "sepolia",
    "amoy",
    "shasta",
    "mumbai",
    "goerli",
    "holesky",
)

EMOJI_PACK_ITEMS = (
    ("wallet", EmojiKey.WALLET),
    ("deposit", EmojiKey.RECEIVE),
    ("withdraw", EmojiKey.SEND),
    ("checks", EmojiKey.CHECKS),
    ("create_check", EmojiKey.CREATE_CHECK),
    ("my_checks", EmojiKey.MY_CHECKS),
    ("ok", EmojiKey.SUCCESS),
    ("fail", EmojiKey.ERROR),
    ("check", EmojiKey.SUCCESS),
    ("usdt", EmojiKey.USDT),
    ("usdc", EmojiKey.USDC),
    ("sol", EmojiKey.SOLANA),
    ("eth", EmojiKey.ETHEREUM),
    ("bnb", EmojiKey.BNB),
    ("matic", EmojiKey.POLYGON),
    ("star", EmojiKey.STAR),
    ("fire", EmojiKey.FIRE),
    ("copy", EmojiKey.COPY),
    ("qr", EmojiKey.QR),
    ("settings", EmojiKey.SETTINGS),
    ("history", EmojiKey.HISTORY),
    ("assets", EmojiKey.BALANCE),
    ("open_app", EmojiKey.OPEN_APP),
    ("warn", EmojiKey.WARNING),
    ("magic", EmojiKey.MAGIC),
    ("refresh", EmojiKey.REFRESH),
    ("address", EmojiKey.ADDRESS),
    ("exchange", EmojiKey.EXCHANGE),
    ("wait", EmojiKey.PENDING),
    ("privacy", EmojiKey.PRIVACY),
    ("invite", EmojiKey.INVITE),
    ("back", EmojiKey.BACK),
    ("net_ethereum", "net_ethereum"),
    ("net_bsc", "net_bsc"),
    ("net_polygon", "net_polygon"),
    ("net_arbitrum", "net_arbitrum"),
    ("net_base", "net_base"),
    ("net_solana", "net_solana"),
)

EMOJI_PACK_SETTINGS_FIELDS = {
    "wallet": "ce_wallet",
    "deposit": "ce_deposit",
    "withdraw": "ce_withdraw",
    "checks": "ce_checks",
    "create_check": "ce_create_check",
    "my_checks": "ce_my_checks",
    "ok": "ce_ok",
    "fail": "ce_fail",
    "check": "ce_check",
    "usdt": "ce_usdt",
    "usdc": "ce_usdc",
    "sol": "ce_sol",
    "eth": "ce_eth",
    "bnb": "ce_bnb",
    "matic": "ce_matic",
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
    "back": "ce_back",
    "net_ethereum": "ce_net_ethereum",
    "net_bsc": "ce_net_bsc",
    "net_polygon": "ce_net_polygon",
    "net_arbitrum": "ce_net_arbitrum",
    "net_base": "ce_net_base",
    "net_solana": "ce_net_solana",
}

BUTTON_EMOJI_KEYS = {
    "deposit": EmojiKey.RECEIVE,
    "withdraw": EmojiKey.SEND,
    "assets": EmojiKey.BALANCE,
    "wallet": EmojiKey.WALLET,
    "history": EmojiKey.HISTORY,
    "settings": EmojiKey.SETTINGS,
    "network": EmojiKey.NETWORK,
    "address": EmojiKey.ADDRESS,
    "addresses": EmojiKey.ADDRESS,
    "copy": EmojiKey.COPY,
    "qr": EmojiKey.QR,
    "confirm": EmojiKey.CONFIRM,
    "claim": EmojiKey.SUCCESS,
    "cancel": EmojiKey.CANCEL,
    "back": EmojiKey.BACK,
    "check": EmojiKey.HELP,
    "help": EmojiKey.HELP,
    "warn": EmojiKey.WARNING,
    "warning": EmojiKey.WARNING,
    "wait": EmojiKey.PENDING,
    "pending": EmojiKey.PENDING,
    "ok": EmojiKey.SUCCESS,
    "fail": EmojiKey.ERROR,
    "refresh": EmojiKey.REFRESH,
    "create_check": EmojiKey.CREATE_CHECK,
    "my_checks": EmojiKey.MY_CHECKS,
    "checks": EmojiKey.CHECKS,
    "exchange": EmojiKey.EXCHANGE,
    "privacy": EmojiKey.PRIVACY,
    "privacy_show": EmojiKey.PRIVACY,
    "filter_zero": EmojiKey.ZERO_FILTER,
    "invite": EmojiKey.INVITE,
    "share": EmojiKey.INVITE,
    "forward": EmojiKey.INVITE,
    "send_friend": EmojiKey.INVITE,
    "send_card": EmojiKey.MAGIC,
    "magic": EmojiKey.MAGIC,
    "quick_usdt": EmojiKey.MAGIC,
    "open_app": EmojiKey.OPEN_APP,
    "next": EmojiKey.OPEN_APP,
    "skip": EmojiKey.ERROR,
    "explorer": EmojiKey.SEARCH,
    "search": EmojiKey.SEARCH,
    "fee": EmojiKey.FEE,
    "security": EmojiKey.SECURITY,
    "user": EmojiKey.USER,
    "admin": EmojiKey.ADMIN,
    "edit": EmojiKey.EDIT,
    "archive": EmojiKey.ARCHIVE,
    "add": EmojiKey.ADD,
    "more": EmojiKey.MORE,
}

BUTTON_TITLES = {
    "back": "Назад",
    "open_app": "Открыть приложение",
    "confirm": "Подтвердить",
    "cancel": "Отмена",
    "explorer": "В обозревателе",
    "refresh": "Обновить",
    "qr": "QR-код",
    "copy": "Копировать",
    "quick_usdt": "USDT · Solana",
    "addresses": "Адресная книга",
    "checks": "Чеки",
    "create_check": "Создать чек",
    "my_checks": "Мои чеки",
    "exchange": "Обмен",
    "deposit": "Получить",
    "withdraw": "Отправить",
    "history": "История",
    "assets": "Баланс",
    "settings": "Настройки",
    "wallet": "Мои кошельки",
    "check": "Помощь",
    "help": "Помощь",
    "claim": "Получить",
    "share": "Поделиться",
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
    "search": "Поиск",
    "fee": "Комиссия",
    "security": "Безопасность",
    "user": "Пользователь",
    "admin": "Администратор",
    "edit": "Переименовать",
    "archive": "Архивировать",
}

STATUS_LABELS = {
    "created": "Создано",
    "pending": "В обработке",
    "signed": "Подписано",
    "broadcasted": "Отправлено в сеть",
    "pending_review": "Ожидает проверки",
    "approved": "Одобрено · ожидает исполнения",
    "signing": "Подписывается",
    "broadcast": "Отправлено в сеть",
    "confirming": "Подтверждается",
    "confirmed": "Завершено",
    "completed": "Завершено",
    "awaiting_credit": "Ожидает зачисления",
    "failed": "Не выполнено",
    "rejected": "Отклонено",
    "uncertain": "Проверяется · не повторяйте",
    "review_required": "Требуется проверка",
    "reversed": "Отменён после сверки",
    "cancelled": "Отменено",
    "active": "Активен",
    "claimed": "Получен",
    "expired": "Истёк",
    "paid": "Оплачен",
}
STATUS_EMOJI_KEYS = {
    "created": EmojiKey.PENDING,
    "pending": EmojiKey.PENDING,
    "signed": EmojiKey.PENDING,
    "broadcasted": EmojiKey.PENDING,
    "pending_review": EmojiKey.PENDING,
    "approved": EmojiKey.PENDING,
    "signing": EmojiKey.PENDING,
    "broadcast": EmojiKey.PENDING,
    "confirming": EmojiKey.PENDING,
    "confirmed": EmojiKey.SUCCESS,
    "completed": EmojiKey.SUCCESS,
    "awaiting_credit": EmojiKey.PENDING,
    "failed": EmojiKey.ERROR,
    "rejected": EmojiKey.ERROR,
    "uncertain": EmojiKey.WARNING,
    "review_required": EmojiKey.WARNING,
    "reversed": EmojiKey.ERROR,
    "cancelled": EmojiKey.ERROR,
    "active": EmojiKey.PENDING,
    "claimed": EmojiKey.SUCCESS,
    "expired": EmojiKey.WARNING,
    "paid": EmojiKey.SUCCESS,
}


def _canonical_emoji_key(key: str) -> str:
    return EMOJI_ALIASES.get(key, key)


def emoji_spec(key: str) -> EmojiSpec:
    return EMOJI_REGISTRY.get(
        _canonical_emoji_key(key),
        EmojiSpec("💠"),
    )


def emoji_unicode(key: str) -> str:
    return emoji_spec(key).fallback


def custom_emoji_id(settings: Settings | None, key: str) -> str | None:
    spec = emoji_spec(BUTTON_EMOJI_KEYS.get(key, key))
    if settings is None or spec.settings_field is None:
        return None
    value = getattr(settings, spec.settings_field, "")
    return str(value).strip() or None


def emoji_markup(settings: Settings | None, key: str) -> str:
    spec = emoji_spec(key)
    emoji_id = custom_emoji_id(settings, key)
    if emoji_id is None:
        return spec.fallback
    return f'<tg-emoji emoji-id="{escape(emoji_id, quote=True)}">{spec.fallback}</tg-emoji>'


def asset_emoji_key(symbol: str) -> str:
    entry = ASSET_UI_REGISTRY.get(symbol.upper())
    return entry.emoji if entry else EmojiKey.BRAND


def asset_display_name(symbol: str) -> str:
    return symbol.upper()


def asset_priority(symbol: str) -> int:
    entry = ASSET_UI_REGISTRY.get(symbol.upper())
    return entry.priority if entry else 50


def network_display_name(
    network_key: str,
    raw_name: str,
    *,
    is_testnet: bool | None = None,
) -> str:
    key = network_key.casefold().strip()
    raw = raw_name.strip()
    presentation = NETWORK_UI_REGISTRY.get(key)
    if presentation is None:
        raw_folded = raw.casefold()
        presentation = next(
            (
                item
                for item in NETWORK_UI_REGISTRY.values()
                if re.search(rf"\b{re.escape(item.name.casefold())}\b", raw_folded)
            ),
            None,
        )

    if presentation is not None:
        name = presentation.name
    else:
        name = raw or "Сеть"
        name = re.sub(
            r"(?i)\b(main\s*net|test\s*net|dev\s*net|sepolia|amoy|shasta|mumbai|goerli|holesky)\b",
            "",
            name,
        )
        name = re.sub(r"[_-]+", " ", name)
        name = re.sub(r"\s+", " ", name).strip(" .·")
        if not name or name.casefold() in {"network", "chain"}:
            name = "Сеть"

    if is_testnet is False:
        return name
    inferred_testnet = key == "tron_shasta" or any(
        marker in raw.casefold() for marker in NETWORK_TEST_MARKERS
    )
    testnet = inferred_testnet or is_testnet is True
    return f"{name} · тестовая среда" if testnet else name


def network_emoji_key(network_key: str) -> str:
    presentation = NETWORK_UI_REGISTRY.get(network_key.casefold().strip())
    return presentation.emoji if presentation else EmojiKey.NETWORK


def status_label(status: object) -> str:
    value = getattr(status, "value", status)
    if not isinstance(value, str):
        return "Обновляется"
    return STATUS_LABELS.get(value.casefold(), "Обновляется")


def status_emoji_key(status: object) -> str:
    value = getattr(status, "value", status)
    if not isinstance(value, str):
        return EmojiKey.PENDING
    return STATUS_EMOJI_KEYS.get(value.casefold(), EmojiKey.WARNING)
