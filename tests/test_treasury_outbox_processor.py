from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.blockchain.adapters.tron_mainnet_readonly import (
    TronMainnetProviderPair,
    TronMainnetReadOnlyProvider,
)
from app.services.treasury_outbox_worker import SharedCoreTreasuryPayoutProcessor


class SessionStub:
    def __init__(self, execution: SimpleNamespace) -> None:
        self.execution = execution

    async def __aenter__(self) -> SessionStub:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def scalar(self, _statement: object) -> SimpleNamespace:
        return self.execution

    async def commit(self) -> None:
        return None


class AdapterStub:
    def __init__(self) -> None:
        self.sign = AsyncMock()
        self.broadcast = AsyncMock()
        self.reconcile = AsyncMock()
        self.load_operation = AsyncMock(return_value=object())
        self.record_manual_review = AsyncMock()


def _providers() -> TronMainnetProviderPair:
    return TronMainnetProviderPair(
        TronMainnetReadOnlyProvider(
            provider_id="test-primary",
            endpoint="https://primary.example",
        ),
        TronMainnetReadOnlyProvider(
            provider_id="test-secondary",
            endpoint="https://secondary.example",
        ),
    )


@pytest.mark.asyncio
async def test_approved_outbox_payout_uses_adapter_sign_then_broadcast() -> None:
    payout_id = uuid4()
    session = SessionStub(SimpleNamespace(status="approved", id=uuid4(), transaction_id=None))
    adapter = AdapterStub()
    processor = SharedCoreTreasuryPayoutProcessor(
        lambda: session,  # type: ignore[arg-type]
        lambda _session: adapter,  # type: ignore[arg-type]
        _providers(),
    )

    await processor.process_approved_payout(payout_id)

    adapter.sign.assert_awaited_once_with(payout_id=payout_id)
    adapter.broadcast.assert_awaited_once_with(payout_id=payout_id)
    adapter.reconcile.assert_not_awaited()


@pytest.mark.asyncio
async def test_restarted_uncertain_payout_reconciles_without_rebroadcast() -> None:
    payout_id = uuid4()
    session = SessionStub(
        SimpleNamespace(status="uncertain", id=uuid4(), transaction_id="a" * 64)
    )
    adapter = AdapterStub()
    processor = SharedCoreTreasuryPayoutProcessor(
        lambda: session,  # type: ignore[arg-type]
        lambda _session: adapter,  # type: ignore[arg-type]
        _providers(),
    )

    await processor.process_approved_payout(payout_id)

    adapter.reconcile.assert_awaited_once_with(
        payout_id=payout_id,
        providers=processor.providers,
    )
    adapter.broadcast.assert_not_awaited()
    adapter.sign.assert_not_awaited()


@pytest.mark.asyncio
async def test_interrupted_signing_is_sent_to_manual_review_not_retried() -> None:
    payout_id = uuid4()
    session = SessionStub(
        SimpleNamespace(status="signing", id=uuid4(), transaction_id=None)
    )
    adapter = AdapterStub()
    processor = SharedCoreTreasuryPayoutProcessor(
        lambda: session,  # type: ignore[arg-type]
        lambda _session: adapter,  # type: ignore[arg-type]
        _providers(),
    )

    await processor.process_approved_payout(payout_id)

    adapter.load_operation.assert_awaited_once()
    adapter.record_manual_review.assert_awaited_once()
    adapter.sign.assert_not_awaited()
    adapter.broadcast.assert_not_awaited()
