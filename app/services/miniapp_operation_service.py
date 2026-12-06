from __future__ import annotations

import hashlib
import json
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import MiniAppOperation


class MiniAppOperationConflict(ValueError):
    pass


class MiniAppOperationService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    @staticmethod
    def fingerprint(**parameters: str | int) -> str:
        payload = json.dumps(parameters, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode()).hexdigest()

    async def reserve(
        self,
        *,
        idempotency_key: str,
        user_id: int,
        wallet_id: int,
        operation_type: str,
        request_fingerprint: str,
    ) -> tuple[MiniAppOperation, bool]:
        existing = await self.session.scalar(
            select(MiniAppOperation)
            .where(MiniAppOperation.idempotency_key == idempotency_key)
            .with_for_update()
        )
        if existing is not None:
            self._assert_same_operation(
                existing,
                user_id=user_id,
                wallet_id=wallet_id,
                operation_type=operation_type,
                request_fingerprint=request_fingerprint,
            )
            await self.session.commit()
            return existing, False
        operation = MiniAppOperation(
            idempotency_key=idempotency_key,
            user_id=user_id,
            wallet_id=wallet_id,
            operation_type=operation_type,
            request_fingerprint=request_fingerprint,
            status="pending",
        )
        try:
            async with self.session.begin_nested():
                self.session.add(operation)
                await self.session.flush()
            await self.session.commit()
            return operation, True
        except IntegrityError as exc:
            existing = await self.session.scalar(
                select(MiniAppOperation)
                .where(MiniAppOperation.idempotency_key == idempotency_key)
                .with_for_update()
            )
            if existing is None:
                raise exc
            self._assert_same_operation(
                existing,
                user_id=user_id,
                wallet_id=wallet_id,
                operation_type=operation_type,
                request_fingerprint=request_fingerprint,
            )
            await self.session.commit()
            return existing, False

    async def set_fee_quote(
        self,
        *,
        operation_id: int,
        fee_amount: Decimal,
        fee_usd: Decimal,
        fee_collector_user_id: int | None,
        ledger_ref: str | None,
    ) -> MiniAppOperation:
        operation = await self.session.scalar(
            select(MiniAppOperation)
            .where(MiniAppOperation.id == operation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if operation is None:
            raise RuntimeError("Mini App operation disappeared during fee reservation")
        if operation.platform_fee_amount is None:
            operation.platform_fee_amount = fee_amount
            operation.platform_fee_usd = fee_usd
            operation.fee_collector_user_id = fee_collector_user_id
            operation.ledger_ref = ledger_ref
        elif (
            operation.platform_fee_usd is None
            or operation.ledger_ref != ledger_ref
        ):
            raise RuntimeError("Persisted Mini App fee parameters are incomplete")
        await self.session.commit()
        return operation

    @staticmethod
    def _assert_same_operation(
        operation: MiniAppOperation,
        *,
        user_id: int,
        wallet_id: int,
        operation_type: str,
        request_fingerprint: str,
    ) -> None:
        if (
            operation.user_id != user_id
            or operation.wallet_id != wallet_id
            or operation.operation_type != operation_type
            or operation.request_fingerprint != request_fingerprint
        ):
            raise MiniAppOperationConflict(
                "Idempotency key is already bound to a different operation"
            )
