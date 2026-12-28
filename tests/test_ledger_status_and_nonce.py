from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.database.enums import TxStatus
from app.services.evm_nonce_service import EvmNonceService
from app.services.ledger_status import canonical_ledger_status


def test_canonical_ledger_status_maps_legacy_and_new_values() -> None:
    assert canonical_ledger_status(TxStatus.CREATED) == "CREATED"
    assert canonical_ledger_status(TxStatus.PENDING) == "PENDING"
    assert canonical_ledger_status(TxStatus.SIGNED) == "SIGNED"
    assert canonical_ledger_status(TxStatus.BROADCASTED) == "BROADCASTED"
    assert canonical_ledger_status(TxStatus.CONFIRMING) == "BROADCASTED"
    assert canonical_ledger_status("confirming") == "BROADCASTED"
    assert canonical_ledger_status(TxStatus.CONFIRMED) == "CONFIRMED"
    assert canonical_ledger_status(TxStatus.FAILED) == "FAILED"
    assert canonical_ledger_status(TxStatus.CANCELLED) == "CANCELLED"


@pytest.mark.asyncio
async def test_nonce_reservation_advances_under_row_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    session = MagicMock()
    session.flush = AsyncMock()
    session.add = MagicMock()
    session.scalar = AsyncMock(return_value=None)
    monkeypatch.setattr(
        "app.services.evm_nonce_service.get_redis",
        AsyncMock(side_effect=RuntimeError("redis unavailable")),
    )
    service = EvmNonceService(session)

    first = await service.reserve(
        network_id=1,
        sender_address="0xabc",
        rpc_pending_nonce=7,
    )
    assert first == 7
    session.add.assert_called_once()

    reserved = SimpleNamespace(next_nonce=8)
    session.scalar = AsyncMock(return_value=reserved)
    second = await service.reserve(
        network_id=1,
        sender_address="0xabc",
        rpc_pending_nonce=7,
    )
    assert second == 8
    assert reserved.next_nonce == 9
