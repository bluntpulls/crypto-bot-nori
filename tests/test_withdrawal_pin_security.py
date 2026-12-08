from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.database.models import User
from app.services.withdrawal_pin_service import (
    WithdrawalPinLocked,
    WithdrawalPinService,
)


@pytest.mark.asyncio
async def test_withdrawal_pin_create_verify_reset_and_lockout() -> None:
    session = MagicMock()
    session.commit = AsyncMock()
    service = WithdrawalPinService(session)
    user = User(
        telegram_id=123,
        withdrawal_pin_failed_attempts=0,
        withdrawal_pin_locked_until=None,
    )

    await service.set_pin(user, "123456")
    assert user.withdrawal_pin_hash
    assert "$" in user.withdrawal_pin_hash
    assert await service.verify_pin(user, "123456")

    for _ in range(5):
        assert not await service.verify_pin(user, "000000")
    assert user.withdrawal_pin_failed_attempts == 5
    assert user.withdrawal_pin_locked_until is not None
    with pytest.raises(WithdrawalPinLocked):
        await service.verify_pin(user, "123456")

    user.withdrawal_pin_locked_until = datetime.now(UTC)
    user.withdrawal_pin_failed_attempts = 5
    assert await service.verify_pin(user, "123456")

    await service.reset_pin(user, "123456", "654321")
    assert await service.verify_pin(user, "654321")


def test_withdrawal_pin_rejects_non_numeric_or_wrong_length() -> None:
    with pytest.raises(ValueError, match="4 to 8 digits"):
        WithdrawalPinService.validate_pin("123")
    with pytest.raises(ValueError, match="4 to 8 digits"):
        WithdrawalPinService.validate_pin("12a4")
