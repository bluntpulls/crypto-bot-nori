from __future__ import annotations

from datetime import UTC, datetime, timedelta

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

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    @staticmethod
    def validate_pin(pin: str) -> str:
        clean = pin.strip()
        if not 4 <= len(clean) <= 8 or not clean.isdigit():
            raise WithdrawalPinError("PIN must contain 4 to 8 digits")
        return clean

    async def set_pin(self, user: User, pin: str) -> None:
        clean = self.validate_pin(pin)
        user.withdrawal_pin_hash = hash_check_password(clean)
        user.withdrawal_pin_failed_attempts = 0
        user.withdrawal_pin_locked_until = None
        user.withdrawal_pin_updated_at = datetime.now(UTC)
        await self.session.commit()

    async def reset_pin(self, user: User, current_pin: str, new_pin: str) -> None:
        if not await self.verify_pin(user, current_pin):
            raise WithdrawalPinError("Current PIN is incorrect")
        await self.set_pin(user, new_pin)

    async def verify_pin(self, user: User, pin: str) -> bool:
        clean = self.validate_pin(pin)
        now = datetime.now(UTC)

        if user.withdrawal_pin_locked_until is not None:
            locked_until = user.withdrawal_pin_locked_until
            if locked_until.tzinfo is None:
                locked_until = locked_until.replace(tzinfo=UTC)
            if locked_until > now:
                raise WithdrawalPinLocked("PIN temporarily locked")
            user.withdrawal_pin_locked_until = None
            user.withdrawal_pin_failed_attempts = 0

        if not user.withdrawal_pin_hash:
            raise WithdrawalPinError("Withdrawal PIN is not configured")
        if not verify_check_password(clean, user.withdrawal_pin_hash):
            user.withdrawal_pin_failed_attempts = (
                user.withdrawal_pin_failed_attempts or 0
            ) + 1
            if user.withdrawal_pin_failed_attempts >= self.MAX_FAILED_ATTEMPTS:
                user.withdrawal_pin_locked_until = now + self.LOCKOUT
            await self.session.commit()
            return False

        user.withdrawal_pin_failed_attempts = 0
        user.withdrawal_pin_locked_until = None
        await self.session.commit()
        return True
