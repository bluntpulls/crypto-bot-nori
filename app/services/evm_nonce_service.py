"""Atomic EVM nonce reservation for concurrent testnet sends."""

from __future__ import annotations

import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.redis import get_redis
from app.database.models import EvmNonceReservation


class EvmNonceService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def reserve(
        self,
        *,
        network_id: int,
        sender_address: str,
        rpc_pending_nonce: int,
    ) -> int:
        if rpc_pending_nonce < 0:
            raise ValueError("RPC pending nonce is invalid")
        sender = sender_address.strip()
        lock_key = f"evm-nonce:{network_id}:{sender.lower()}"
        redis = None
        try:
            redis = await get_redis()
            acquired = False
            for _ in range(20):
                acquired = bool(await redis.set(lock_key, "1", nx=True, ex=10))
                if acquired:
                    break
                await asyncio.sleep(0.05)
            if not acquired:
                raise RuntimeError("Another send is already reserving this wallet nonce")
        except RuntimeError as exc:
            if "already reserving" in str(exc):
                raise
            redis = None
        except Exception:
            redis = None

        try:
            row = await self.session.scalar(
                select(EvmNonceReservation)
                .where(
                    EvmNonceReservation.network_id == network_id,
                    EvmNonceReservation.sender_address == sender,
                )
                .with_for_update()
            )
            if row is None:
                reserved = rpc_pending_nonce
                self.session.add(
                    EvmNonceReservation(
                        network_id=network_id,
                        sender_address=sender,
                        next_nonce=reserved + 1,
                    )
                )
            else:
                reserved = max(row.next_nonce, rpc_pending_nonce)
                row.next_nonce = reserved + 1
            await self.session.flush()
            return reserved
        finally:
            if redis is not None:
                try:
                    await redis.delete(lock_key)
                except Exception:
                    pass
