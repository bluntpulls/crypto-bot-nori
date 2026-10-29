from __future__ import annotations

from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.dependencies.auth import require_api_auth, settings_dep
from app.blockchain.services.registry import AdapterRegistry
from app.core.config import Settings
from app.core.redis import get_redis
from app.database.models import Transaction, Wallet
from app.database.session import get_session
from app.services.balance_service import BalanceService
from app.services.price_service import PriceService
from app.services.transaction_service import TransactionService

router = APIRouter(dependencies=[Depends(require_api_auth)])


class WithdrawalIn(BaseModel):
    wallet_id: int
    network_key: str
    symbol: str
    to_address: str
    amount: Decimal = Field(gt=0)
    idempotency_key: str


@router.get("/wallets")
async def list_wallets(session: AsyncSession = Depends(get_session)) -> list[dict]:
    rows = list(await session.scalars(select(Wallet).options(selectinload(Wallet.addresses))))
    return [
        {
            "id": w.id,
            "user_id": w.user_id,
            "mode": w.mode.value,
            "addresses": [{"network_id": a.network_id, "address": a.address} for a in w.addresses],
        }
        for w in rows
    ]


@router.get("/wallets/{wallet_id}")
async def get_wallet(wallet_id: int, session: AsyncSession = Depends(get_session)) -> dict:
    wallet = await session.scalar(
        select(Wallet).where(Wallet.id == wallet_id).options(selectinload(Wallet.addresses))
    )
    if wallet is None:
        raise HTTPException(404, "Wallet not found")
    return {
        "id": wallet.id,
        "user_id": wallet.user_id,
        "mode": wallet.mode.value,
        "addresses": [{"network_id": a.network_id, "address": a.address} for a in wallet.addresses],
    }


@router.get("/wallets/{wallet_id}/balance")
async def wallet_balance(
    wallet_id: int,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
) -> dict:
    wallet = await session.scalar(
        select(Wallet).where(Wallet.id == wallet_id).options(selectinload(Wallet.addresses))
    )
    if wallet is None:
        raise HTTPException(404, "Wallet not found")
    redis = await get_redis()
    adapters = AdapterRegistry(settings)
    prices = PriceService(settings, redis)
    service = BalanceService(session, settings, adapters, prices, redis)
    lines = await service.get_wallet_balances(wallet)
    return {
        "wallet_id": wallet_id,
        "balances": [
            {
                "network": line.network_key,
                "symbol": line.symbol,
                "amount": str(line.amount),
                "usd": str(line.usd) if line.usd is not None else None,
            }
            for line in lines
        ],
    }


@router.get("/transactions")
async def list_transactions(session: AsyncSession = Depends(get_session), limit: int = 50) -> list[dict]:
    rows = list(
        await session.scalars(select(Transaction).order_by(Transaction.id.desc()).limit(min(limit, 200)))
    )
    return [
        {
            "id": tx.id,
            "user_id": tx.user_id,
            "direction": tx.direction.value,
            "status": tx.status.value,
            "amount": str(tx.amount),
            "asset": tx.asset_symbol,
            "tx_hash": tx.tx_hash,
        }
        for tx in rows
    ]


@router.get("/transactions/{tx_id}")
async def get_transaction(tx_id: int, session: AsyncSession = Depends(get_session)) -> dict:
    tx = await session.get(Transaction, tx_id)
    if tx is None:
        raise HTTPException(404, "Not found")
    return {
        "id": tx.id,
        "status": tx.status.value,
        "direction": tx.direction.value,
        "amount": str(tx.amount),
        "asset": tx.asset_symbol,
        "tx_hash": tx.tx_hash,
        "error": tx.error_message,
    }


@router.post("/withdrawals")
async def create_withdrawal(
    body: WithdrawalIn,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
) -> dict:
    wallet = await session.scalar(
        select(Wallet).where(Wallet.id == body.wallet_id).options(selectinload(Wallet.addresses))
    )
    if wallet is None:
        raise HTTPException(404, "Wallet not found")
    redis = await get_redis()
    adapters = AdapterRegistry(settings)
    prices = PriceService(settings, redis)
    service = TransactionService(session, settings, adapters, prices)
    try:
        tx = await service.create_and_broadcast(
            user_id=wallet.user_id,
            wallet=wallet,
            network_key=body.network_key,
            symbol=body.symbol,
            to_address=body.to_address,
            amount=body.amount,
            idempotency_key=body.idempotency_key,
        )
    except Exception as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"transaction_id": tx.id, "tx_hash": tx.tx_hash, "status": tx.status.value}


@router.get("/withdrawals/{tx_id}")
async def get_withdrawal(tx_id: int, session: AsyncSession = Depends(get_session)) -> dict:
    tx = await session.get(Transaction, tx_id)
    if tx is None:
        raise HTTPException(404, "Not found")
    return {"id": tx.id, "status": tx.status.value, "tx_hash": tx.tx_hash}


@router.post("/webhooks/{network}")
async def webhook_placeholder(network: str) -> dict:
    """Optional ingress for provider webhooks. Authenticate at reverse-proxy level."""
    return {"accepted": True, "network": network}
