from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies.auth import require_api_auth
from app.database.enums import TxDirection, TxStatus
from app.database.models import Transaction, User, Wallet
from app.database.session import get_session

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_api_auth)])


@router.get("/stats")
async def stats(session: AsyncSession = Depends(get_session)) -> dict:
    users = await session.scalar(select(func.count()).select_from(User))
    wallets = await session.scalar(select(func.count()).select_from(Wallet))
    deposits = await session.scalar(
        select(func.count()).select_from(Transaction).where(Transaction.direction == TxDirection.DEPOSIT)
    )
    withdrawals = await session.scalar(
        select(func.count()).select_from(Transaction).where(Transaction.direction == TxDirection.WITHDRAWAL)
    )
    pending = await session.scalar(
        select(func.count())
        .select_from(Transaction)
        .where(Transaction.status.in_([TxStatus.PENDING, TxStatus.CONFIRMING]))
    )
    failed = await session.scalar(
        select(func.count()).select_from(Transaction).where(Transaction.status == TxStatus.FAILED)
    )
    return {
        "users": users or 0,
        "wallets": wallets or 0,
        "deposits": deposits or 0,
        "withdrawals": withdrawals or 0,
        "pending_transactions": pending or 0,
        "failed_transactions": failed or 0,
        "note": "Balances are on-chain; admin cannot mutate user balances.",
    }
