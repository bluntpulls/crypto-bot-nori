from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.config import Settings
from app.services.invoice_service import InvoiceService


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", [Decimal("Infinity"), Decimal("NaN")])
async def test_invoice_creation_rejects_non_finite_amounts(amount: Decimal) -> None:
    session = MagicMock()
    service = InvoiceService(
        session,
        MagicMock(),
        MagicMock(),
        settings=Settings(_env_file=None, TELEGRAM_BOT_TOKEN="123456789:test"),
    )
    service.networks = SimpleNamespace(
        get_by_key=AsyncMock(),
        get_token=AsyncMock(),
    )

    with pytest.raises(ValueError, match="Сумма должна быть больше нуля"):
        await service.create(
            user=SimpleNamespace(id=1),
            network_key="ethereum",
            symbol="USDT",
            amount=amount,
        )

    service.networks.get_by_key.assert_not_awaited()
    session.add.assert_not_called()
    session.commit.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "network",
    [
        SimpleNamespace(id=7, is_active=False, is_testnet=True),
        SimpleNamespace(id=7, is_active=True, is_testnet=False),
    ],
)
async def test_invoice_creation_rejects_inactive_or_wrong_environment_networks(
    network: SimpleNamespace,
) -> None:
    session = MagicMock()
    service = InvoiceService(
        session,
        MagicMock(),
        MagicMock(),
        settings=Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
    )
    service.networks = SimpleNamespace(
        get_by_key=AsyncMock(return_value=network),
        get_token=AsyncMock(),
    )

    with pytest.raises(ValueError, match="Сеть недоступна"):
        await service.create(
            user=SimpleNamespace(id=1),
            network_key="inactive",
            symbol="USDT",
            amount=Decimal("1"),
        )

    service.networks.get_token.assert_not_awaited()
    session.add.assert_not_called()
    session.commit.assert_not_called()


@pytest.mark.asyncio
async def test_invoice_creation_rejects_inactive_asset() -> None:
    session = MagicMock()
    service = InvoiceService(
        session,
        MagicMock(),
        MagicMock(),
        settings=Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
    )
    service.networks = SimpleNamespace(
        get_by_key=AsyncMock(
            return_value=SimpleNamespace(id=7, is_active=True, is_testnet=True)
        ),
        get_token=AsyncMock(return_value=SimpleNamespace(is_active=False)),
    )

    with pytest.raises(ValueError, match="Актив недоступен"):
        await service.create(
            user=SimpleNamespace(id=1),
            network_key="testnet",
            symbol="USDT",
            amount=Decimal("1"),
        )

    session.add.assert_not_called()
    session.commit.assert_not_called()
