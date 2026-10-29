from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.database.enums import TxDirection, TxStatus
from app.database.models import Transaction
from app.services.transaction_service import TransactionService


@pytest.mark.asyncio
async def test_duplicate_idempotency_returns_existing() -> None:
    existing = Transaction(
        id=7,
        user_id=1,
        wallet_id=1,
        network_id=1,
        token_id=1,
        direction=TxDirection.WITHDRAWAL,
        status=TxStatus.CONFIRMING,
        amount=Decimal("1"),
        asset_symbol="ETH",
        confirmations=0,
        idempotency_key="abc",
        tx_hash="0xhash",
    )
    session = MagicMock()
    settings = MagicMock(custodial_enabled=True)
    adapters = MagicMock()
    prices = MagicMock()
    service = TransactionService(session, settings, adapters, prices)
    service.txs.get_by_idempotency = AsyncMock(return_value=existing)  # type: ignore[method-assign]

    wallet = MagicMock(mode=MagicMock(value="custodial"))
    # WalletMode enum compare — set properly
    from app.database.enums import WalletMode

    wallet.mode = WalletMode.CUSTODIAL

    result = await service.create_and_broadcast(
        user_id=1,
        wallet=wallet,
        network_key="ethereum",
        symbol="ETH",
        to_address="0x9858EfFD232B4033E47d90003D41EC34EcaEda94",
        amount=Decimal("1"),
        idempotency_key="abc",
    )
    assert result is existing
    assert result.tx_hash == "0xhash"
