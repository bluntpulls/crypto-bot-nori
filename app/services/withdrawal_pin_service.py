from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import User
from app.services.check_password import (
    hash_check_password,
    verify_check_password,
)


class WithdrawalPinError(ValueError):
    pass


class WithdrawalPinLocked(WithdrawalPinError):
    pass


class WithdrawalPinService:
    MAX_FAILED_ATTEMPTS = 5
    LOCKOUT = timedelta(minutes=15)
    PIN_PATTERN = re.compile(r"[0-9]{4}")

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    @staticmethod
    def validate_pin(pin: str) -> str:
        if not isinstance(pin, str) or WithdrawalPinService.PIN_PATTERN.fullmatch(pin) is None:
            raise WithdrawalPinError("PIN must contain exactly 4 digits")
        return pin

    async def set_pin(self, user: User, pin: str) -> None:
        clean = self.validate_pin(pin)
        locked_user = await self._lock_user(user)
        locked_user.withdrawal_pin_hash = hash_check_password(clean)
        locked_user.withdrawal_pin_failed_attempts = 0
        locked_user.withdrawal_pin_locked_until = None
        locked_user.withdrawal_pin_updated_at = datetime.now(UTC)
        await self.session.commit()

    async def reset_pin(self, user: User, current_pin: str, new_pin: str) -> None:
        if not await self.verify_pin(user, current_pin):
            raise WithdrawalPinError("Current PIN is incorrect")
        await self.set_pin(user, new_pin)

    async def verify_pin(self, user: User, pin: str) -> bool:
        clean = self.validate_pin(pin)
        now = datetime.now(UTC)
        locked_user = await self._lock_user(user)

        if locked_user.withdrawal_pin_locked_until is not None:
            locked_until = locked_user.withdrawal_pin_locked_until
            if locked_until.tzinfo is None:
                locked_until = locked_until.replace(tzinfo=UTC)
            if locked_until > now:
                raise WithdrawalPinLocked("PIN temporarily locked")
            locked_user.withdrawal_pin_locked_until = None
            locked_user.withdrawal_pin_failed_attempts = 0

        if not locked_user.withdrawal_pin_hash:
            raise WithdrawalPinError("Withdrawal PIN is not configured")
        if not verify_check_password(clean, locked_user.withdrawal_pin_hash):
            locked_user.withdrawal_pin_failed_attempts = (
                locked_user.withdrawal_pin_failed_attempts or 0
            ) + 1
            if locked_user.withdrawal_pin_failed_attempts >= self.MAX_FAILED_ATTEMPTS:
                locked_user.withdrawal_pin_locked_until = now + self.LOCKOUT
            await self.session.commit()
            return False

        locked_user.withdrawal_pin_failed_attempts = 0
        locked_user.withdrawal_pin_locked_until = None
        await self.session.commit()
        return True

    async def _lock_user(self, user: User) -> User:
        locked_user = await self.session.scalar(
            select(User)
            .where(User.id == user.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked_user is None:
            raise WithdrawalPinError("User no longer exists")
        return locked_user
