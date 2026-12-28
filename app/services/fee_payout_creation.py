from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import exists, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import FeeAssessment, FeePayout
from app.services.financial_ledger_service import (
    FeePayoutDestinationUnavailable,
    FinancialLedgerService,
)


@dataclass(frozen=True)
class FeePayoutCreationBatch:
    inspected: int
    queued: int
    deferred: int


class FeePayoutCreationWorker:
    """Create missing payout intents from durable accrued fee assessments."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def run_once(self, *, limit: int = 100) -> FeePayoutCreationBatch:
        if isinstance(limit, bool) or not 1 <= limit <= 500:
            raise ValueError("Fee payout creation limit must be from 1 through 500")
        if not self.session.in_transaction():
            raise RuntimeError(
                "Fee payout creation requires a caller-owned database transaction"
            )
        isolation = await self.session.scalar(text("SHOW transaction_isolation"))
        if isolation != "read committed":
            raise RuntimeError(
                "Fee payout creation requires READ COMMITTED isolation"
            )

        pending_ids = tuple(
            (
                await self.session.scalars(
                    select(FeeAssessment.id)
                    .where(
                        FeeAssessment.status == "accrued",
                        ~exists(
                            select(FeePayout.id).where(
                                FeePayout.fee_assessment_id == FeeAssessment.id
                            )
                        ),
                    )
                    .order_by(FeeAssessment.created_at, FeeAssessment.id)
                    .limit(limit)
                )
            ).all()
        )
        queued = 0
        deferred = 0
        service = FinancialLedgerService(self.session)
        for assessment_id in pending_ids:
            try:
                await service.queue_fee_payout(assessment_id)
            except FeePayoutDestinationUnavailable:
                deferred += 1
            else:
                queued += 1
        return FeePayoutCreationBatch(
            inspected=len(pending_ids),
            queued=queued,
            deferred=deferred,
        )
