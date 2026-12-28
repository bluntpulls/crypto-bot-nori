"""Telegram notifications for deposits and withdrawals."""

from __future__ import annotations

from decimal import Decimal

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from app.bot.branding import btn, marks
from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)


def format_amount(amount: Decimal) -> str:
    normalized = amount.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def deposit_notification_text(
    settings: Settings,
    *,
    amount: Decimal,
    symbol: str,
    network_name: str,
    tx_hash: str,
    explorer_url: str,
    fiat_usd: Decimal | None = None,
    fiat_uah: Decimal | None = None,
) -> str:
    m = marks(settings)
    amount_text = f"{format_amount(amount)} {symbol}"
    fiat_bits: list[str] = []
    if fiat_uah is not None and fiat_uah > 0:
        fiat_bits.append(f"{fiat_uah:,.2f} UAH".replace(",", " "))
    if fiat_usd is not None and fiat_usd > 0:
        fiat_bits.append(f"${fiat_usd:,.2f}".replace(",", " "))
    fiat = f" ({', '.join(fiat_bits)})" if fiat_bits else ""

    return (
        f"{m.star} <b>Успешное пополнение · NoriX</b>\n"
        f"Вы получили <b>{amount_text}</b>{fiat}.\n"
        f'<a href="{explorer_url}">открыть в explorer</a>\n'
        f"<i>{network_name}</i>"
    )


def open_wallet_kb(settings: Settings) -> InlineKeyboardMarkup:
    label = btn(settings, "open_app", "Кошелёк")
    if settings.miniapp_url:
        button = InlineKeyboardButton(
            text="Открыть кошелёк",
            web_app=WebAppInfo(url=settings.miniapp_url),
        )
    else:
        button = InlineKeyboardButton(text="Открыть кошелёк", callback_data="menu:home")
    return InlineKeyboardMarkup(inline_keyboard=[[button]])


class NotificationService:
    def __init__(self, bot: Bot, settings: Settings | None = None) -> None:
        self.bot = bot
        self.settings = settings

    async def notify(
        self,
        telegram_id: int,
        text: str,
        *,
        reply_markup: InlineKeyboardMarkup | None = None,
        parse_mode: str | None = "HTML",
    ) -> bool:
        try:
            await self.bot.send_message(
                telegram_id,
                text,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
                disable_web_page_preview=True,
            )
            return True
        except Exception as exc:
            logger.warning("notify_failed", telegram_id=telegram_id, error=str(exc))
            return False

    async def notify_deposit(
        self,
        telegram_id: int,
        *,
        amount: Decimal,
        symbol: str,
        network_name: str,
        tx_hash: str,
        explorer_base: str,
        fiat_usd: Decimal | None = None,
        fiat_uah: Decimal | None = None,
    ) -> bool:
        settings = self.settings
        if settings is None:
            from app.core.config import get_settings

            settings = get_settings()
        explorer_url = f"{explorer_base.rstrip('/')}/tx/{tx_hash}"
        text = deposit_notification_text(
            settings,
            amount=amount,
            symbol=symbol,
            network_name=network_name,
            tx_hash=tx_hash,
            explorer_url=explorer_url,
            fiat_usd=fiat_usd,
            fiat_uah=fiat_uah,
        )
        return await self.notify(
            telegram_id,
            text,
            reply_markup=open_wallet_kb(settings),
        )
