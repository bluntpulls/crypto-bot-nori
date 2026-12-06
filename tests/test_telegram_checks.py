from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.bot.handlers import checks
from app.core.config import Settings
from app.services import check_service as check_service_module
from app.services.check_service import CheckService


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", ["Infinity", "NaN"])
async def test_check_amount_prompt_rejects_non_finite_amounts(amount: str) -> None:
    message = MagicMock(text=amount)
    message.answer = AsyncMock()
    state = MagicMock()
    state.get_data = AsyncMock()

    await checks.check_amount(
        message,
        state,
        Settings(_env_file=None, TELEGRAM_BOT_TOKEN="123456789:test"),
    )

    message.answer.assert_awaited_once_with("Сумма должна быть числом больше нуля.")
    state.get_data.assert_not_awaited()


@pytest.mark.asyncio
async def test_check_creation_service_rejects_non_finite_amount_before_lookups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        check_service_module.financial_execution,
        "assert_financial_execution_allowed",
        lambda _operation: None,
    )
    service = CheckService(
        MagicMock(),
        Settings(_env_file=None, TELEGRAM_BOT_TOKEN="123456789:test"),
        MagicMock(),
        MagicMock(),
        MagicMock(),
    )
    service.networks = SimpleNamespace(get_by_key=AsyncMock())

    with pytest.raises(ValueError, match="Сумма должна быть больше нуля"):
        await service.create(
            user=SimpleNamespace(id=1),
            wallet=SimpleNamespace(id=1),
            network_key="ethereum",
            symbol="ETH",
            amount=Decimal("Infinity"),
        )

    service.networks.get_by_key.assert_not_awaited()
