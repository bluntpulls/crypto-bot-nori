"""Withdrawal risk controls."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.database.enums import TxDirection, TxStatus
from app.database.models import Transaction
from app.database.repositories import DenylistRepository


class LimitsService:
    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self.session = session
        self.settings = settings
        self.denylist = DenylistRepository(session)

    async def assert_can_withdraw(
        self,
        *,
        user_id: int,
        to_address: str,
        amount: Decimal,
        amount_usd: Decimal,
    ) -> None:
        if amount <= 0:
            raise ValueError("Amount must be positive")

        if await self.denylist.is_blocked(to_address.lower()):
            raise ValueError("This address is blocked")

        if amount_usd > Decimal(str(self.settings.withdrawal_per_tx_limit)):
            raise ValueError("Amount exceeds per-transaction limit")

        since = datetime.now(timezone.utc) - timedelta(days=1)
        prior_usd = await self.session.scalar(
            select(func.coalesce(func.sum(Transaction.amount_usd), 0))
            .select_from(Transaction)
            .where(
                Transaction.user_id == user_id,
                Transaction.direction == TxDirection.WITHDRAWAL,
                Transaction.status.in_(
                    [
                        TxStatus.CREATED,
                        TxStatus.PENDING,
                        TxStatus.SIGNED,
                        TxStatus.BROADCASTED,
                        TxStatus.CONFIRMING,
                        TxStatus.CONFIRMED,
                    ]
                ),
                Transaction.created_at >= since,
            )
        )
        total_usd = Decimal(str(prior_usd or 0)) + amount_usd
        if total_usd > Decimal(str(self.settings.withdrawal_daily_limit)):
            raise ValueError("Amount exceeds cumulative daily limit")
        count = await self.session.scalar(
            select(func.count())
            .select_from(Transaction)
            .where(
                Transaction.user_id == user_id,
                Transaction.direction == TxDirection.WITHDRAWAL,
                Transaction.status.in_(
                    [
                        TxStatus.CREATED,
                        TxStatus.PENDING,
                        TxStatus.SIGNED,
                        TxStatus.BROADCASTED,
                        TxStatus.CONFIRMING,
                        TxStatus.CONFIRMED,
                    ]
                ),
                Transaction.created_at >= since,
            )
        )
        if count and int(count) >= 50:
            raise ValueError("Daily withdrawal count limit reached")

        prior = await self.session.scalar(
            select(func.count())
            .select_from(Transaction)
            .where(
                Transaction.user_id == user_id,
                Transaction.direction == TxDirection.WITHDRAWAL,
                Transaction.to_address == to_address,
                Transaction.status.in_(
                    [
                        TxStatus.CREATED,
                        TxStatus.PENDING,
                        TxStatus.SIGNED,
                        TxStatus.BROADCASTED,
                        TxStatus.CONFIRMING,
                        TxStatus.CONFIRMED,
                    ]
                ),
            )
        )
        if not prior:
            recent_new = await self.session.scalar(
                select(Transaction)
                .where(
                    Transaction.user_id == user_id,
                    Transaction.direction == TxDirection.WITHDRAWAL,
                    Transaction.created_at
                    >= datetime.now(timezone.utc)
                    - timedelta(seconds=self.settings.new_address_cooldown_seconds),
                )
                .limit(1)
            )
            if recent_new is not None:
                raise ValueError(
                    f"New address cooldown: wait {self.settings.new_address_cooldown_seconds}s"
                )
