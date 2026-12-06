from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from html.parser import HTMLParser
from types import SimpleNamespace
from unittest.mock import AsyncMock

from PIL import ImageDraw

from app.bot.receive_card import render_receive_qr
from app.bot.handlers import menu
from app.bot.handlers.send import _quote_review_text
from app.bot.ui import texts
from app.bot.ui.texts import format_code_lines, receive_card
from app.core.config import Settings


class TelegramHtmlValidator(HTMLParser):
    allowed_tags = {"a", "b", "blockquote", "code", "i", "s", "tg-emoji", "u"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.code_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        assert tag in self.allowed_tags
        self.stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        assert self.stack
        assert self.stack.pop() == tag

    def handle_data(self, data: str) -> None:
        if self.stack and self.stack[-1] == "code":
            self.code_parts.append(data)


def _validate_telegram_html(text: str) -> list[str]:
    parser = TelegramHtmlValidator()
    parser.feed(text)
    parser.close()
    assert parser.stack == []
    assert "<pre>" not in text.casefold()
    assert "</pre>" not in text.casefold()
    return parser.code_parts


def test_long_addresses_remain_continuous_in_code_runs() -> None:
    addresses = (
        "0x1234567890abcdef1234567890abcdef12345678",
        "So11111111111111111111111111111111111111112",
        "T" + "A" * 33,
    )
    for address in addresses:
        rendered = format_code_lines(address)
        code_parts = _validate_telegram_html(rendered)

        assert code_parts == [address]
        assert rendered == f"<code>{address}</code>"
        assert "\n" not in rendered


def test_receive_qr_card_renders_the_complete_address(monkeypatch) -> None:
    address = "0x1234567890abcdef1234567890abcdef12345678"
    rendered_text: list[str] = []
    original_text = ImageDraw.ImageDraw.text

    def record_text(draw, xy, text, *args, **kwargs):
        rendered_text.append(str(text))
        return original_text(draw, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", record_text)

    render_receive_qr(
        address=address,
        symbol="ETH",
        network_name="Ethereum Sepolia",
    )

    assert address in rendered_text


def test_receive_and_review_templates_have_balanced_safe_html() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="testnet",
    )
    address = "0x1234567890abcdef1234567890abcdef12345678"
    receive = receive_card(
        settings,
        network_key="ethereum",
        network_name="Ethereum Sepolia",
        symbol="<b>USDT</b>",
        address=address,
        contract="<script>contract</script>",
        wallet_name="<i>Personal</i>",
        balance_text="1.25 USDT",
    )
    payload = {
        "recipient": {"type": "address", "address": address},
        "total_debit_by_asset": [{"amount": "1.02", "asset": "USDT"}],
        "network_fee": {
            "amount": "0.001",
            "asset": "ETH",
            "usd": "2.00",
            "maximum_amount": "0.002",
        },
        "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        "execution_status": None,
        "transaction": None,
        "operation_type": "withdrawal",
        "status": "quoted",
        "network": "ethereum",
        "asset": "USDT",
        "amount": "1.00",
        "recipient_amount": "0.98",
        "platform_fee": {"amount": "0.02", "asset": "USDT", "usd": "0.02"},
        "total_cost_usd": "1.02",
    }
    review = _quote_review_text(payload, network_name="Ethereum Sepolia")

    for text in (receive, review):
        code_parts = _validate_telegram_html(text)
        assert address in code_parts
        assert "<script>" not in text
    assert "Ethereum · тестовая среда" in review
    assert "Комиссии" in review
    assert "Квота действует до" in review


def test_common_wallet_and_transfer_messages_have_balanced_safe_html() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="testnet",
    )
    address = "0x1234567890abcdef1234567890abcdef12345678"
    sol_address = "So11111111111111111111111111111111111111112"
    wallet_home = texts.wallet_home(
        settings,
        total_usd=Decimal("3.25"),
        lines=[],
        evm_address=address,
        sol_address=sol_address,
    )
    balances = texts.balances_text(settings, Decimal("3.25"), [])
    messages = [
        texts.onboarding_welcome(settings),
        wallet_home,
        balances,
        texts.addresses_text(
            settings,
            [("ethereum", "Ethereum Sepolia", address)],
        ),
        texts.settings_text(settings, hide_balance=False, hide_zero=True),
        texts.help_text(settings),
        texts.more_text(settings),
        texts.history_empty(settings),
        texts.pick_asset_prompt(settings, action="withdraw"),
        texts.send_confirm_text(
            settings,
            dest=address,
            amount="1.00",
            symbol="USDT",
            network_key="ethereum",
            network_name="Ethereum Sepolia",
            fee_native="0.001",
            fee_symbol="ETH",
            platform_fee="0.02",
            platform_fee_usd="0.02",
        ),
        texts.send_success_text(
            settings,
            dest=address,
            amount="1.00",
            symbol="USDT",
            tx_hash="0x" + "a" * 64,
        ),
        texts.send_incoming_text(
            settings,
            amount="1.00",
            symbol="USDT",
            from_label="<b>untrusted</b>",
        ),
        texts.invite_text(settings, "nori_wallet"),
        texts.invoice_created(
            settings,
            amount=Decimal("1.00"),
            symbol="USDT",
            network_name="Ethereum Sepolia",
            code="ABCD1234",
            link="https://t.me/nori_wallet?start=inv_" + "a" * 48,
        ),
    ]

    for text in messages:
        code_parts = _validate_telegram_html(text)
        if address in text:
            assert address in code_parts
    assert "зачислено в NORI" in wallet_home
    assert sol_address in _validate_telegram_html(wallet_home)
    assert "Активы on-chain" in balances
    assert any("&lt;b&gt;untrusted&lt;/b&gt;" in text for text in messages)


async def test_shasta_receive_card_does_not_show_mainnet_usdt_balance(
    monkeypatch,
) -> None:
    class EmptyTransactionRepository:
        def __init__(self, session) -> None:
            pass

        async def list_deposits_for_wallet(self, user_id, wallet_id, *, limit):
            return []

    monkeypatch.setattr(menu, "TransactionRepository", EmptyTransactionRepository)
    message = SimpleNamespace(answer_photo=AsyncMock())
    wallet = SimpleNamespace(id=12, user_id=34, label="Shasta TRX")
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="testnet",
    )

    await menu._show_shasta_wallet_card(
        message,
        None,
        settings,
        wallet,
        "T" + "A" * 33,
    )

    caption = message.answer_photo.await_args.kwargs["caption"]
    _validate_telegram_html(caption)
    assert "TRX" in caption
    assert "USDT" not in caption
    assert "Shasta" in caption
