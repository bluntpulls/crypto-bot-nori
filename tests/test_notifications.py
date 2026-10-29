from decimal import Decimal

from app.core.config import get_settings
from app.services.notification_service import deposit_notification_text, format_amount, open_wallet_kb


def test_format_amount() -> None:
    assert format_amount(Decimal("120")) == "120"
    assert format_amount(Decimal("120.5000")) == "120.5"


def test_deposit_copy_looks_like_cryptobot() -> None:
    settings = get_settings()
    text = deposit_notification_text(
        settings,
        amount=Decimal("120"),
        symbol="USDT",
        network_name="BNB Smart Chain",
        tx_hash="0xabc",
        explorer_url="https://bscscan.com/tx/0xabc",
        fiat_usd=Decimal("120.00"),
        fiat_uah=Decimal("5372.36"),
    )
    assert "Успешное" in text
    assert "пополнение" in text
    assert "120 USDT" in text
    assert "UAH" in text
    kb = open_wallet_kb(settings)
    assert kb.inline_keyboard[0][0].text == "Открыть кошелёк"
