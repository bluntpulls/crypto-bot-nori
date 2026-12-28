from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.api.routes.admin import list_transaction_status
from app.database.enums import TxDirection, TxStatus


def _empty_query_parameters() -> dict[str, object]:
    return {
        "limit": 50,
        "offset": 0,
        "user_id": None,
        "network": None,
        "asset": None,
        "status": None,
        "created_after": None,
        "created_before": None,
    }


@pytest.mark.asyncio
async def test_transaction_status_returns_persisted_deposit_and_journals() -> None:
    created_at = datetime(2026, 1, 2, tzinfo=UTC)
    tx = SimpleNamespace(
        id=17,
        user_id=23,
        asset_symbol="USDT",
        direction=TxDirection.DEPOSIT,
        amount=Decimal("12.50"),
        status=TxStatus.CONFIRMED,
        tx_hash="0xabc",
        created_at=created_at,
    )
    deposit = SimpleNamespace(id=9, ledger_state="credited")
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[1, 0]),
        scalars=AsyncMock(return_value=[]),
        execute=AsyncMock(
            side_effect=[
                [(tx, "ethereum", "ETH", None, None, deposit, 4, "primary", None)],
                [],
                [
                    (
                        None,
                        deposit.id,
                        "deposit",
                        "posted",
                        created_at,
                    )
                ],
            ]
        ),
    )

    response = await list_transaction_status(
        **_empty_query_parameters(),
        session=session,
    )

    assert response["total"] == 1
    item = response["items"][0]
    assert item["transaction_status"] == "confirmed"
    assert item["deposit_ledger_state"] == "credited"
    assert item["display_status"] == "completed"
    assert item["wallet_id"] == 4
    assert item["wallet_label"] == "primary"
    assert item["fees"] == []
    assert item["ledger_journals"] == [
        {
            "type": "deposit",
            "status": "posted",
            "posted_at": created_at.isoformat(),
        }
    ]
    assert item["tx_hash"] == "0xabc"


@pytest.mark.asyncio
async def test_transaction_status_includes_operation_only_uncertain_state() -> None:
    created_at = datetime(2026, 1, 3, tzinfo=UTC)
    operation_id = uuid4()
    quote_id = uuid4()
    operation = SimpleNamespace(
        id=operation_id,
        operation_type="withdrawal",
        status="uncertain",
        review_status="approved",
        created_at=created_at,
    )
    quote = SimpleNamespace(
        id=quote_id,
        user_id=24,
        amount=Decimal("5"),
        platform_fee_amount=Decimal("0.2"),
        platform_fee_usd=Decimal("0.2"),
        estimated_network_fee=Decimal("0.001"),
        estimated_network_fee_usd=Decimal("2"),
    )
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[0, 1]),
        execute=AsyncMock(
            side_effect=[
                [],
                [(operation, quote, "solana", "SOL", 8, "Treasury")],
                [
                    (
                        operation_id,
                        None,
                        "withdrawal_reservation",
                        "posted",
                        created_at,
                    )
                ],
            ]
        ),
    )

    response = await list_transaction_status(
        **_empty_query_parameters(),
        session=session,
    )

    assert response["total"] == 1
    item = response["items"][0]
    assert item["record_type"] == "financial_operation"
    assert item["transaction_id"] is None
    assert item["operation_status"] == "uncertain"
    assert item["review_status"] == "approved"
    assert item["display_status"] == "uncertain"
    assert item["wallet_id"] == 8
    assert item["wallet_label"] == "Treasury"
    assert item["fees"] == [
        {
            "type": "service",
            "amount_usd": "0.2",
        },
        {
            "type": "network_estimate",
            "amount_usd": "2",
        },
    ]
    assert item["ledger_journals"][0]["type"] == "withdrawal_reservation"


@pytest.mark.asyncio
async def test_transaction_status_filters_and_paginates_combined_records() -> None:
    created_at = datetime(2026, 1, 4, tzinfo=UTC)
    operation_at = datetime(2026, 1, 5, tzinfo=UTC)
    operation_id = uuid4()
    quote_id = uuid4()
    txs = [
        (
            SimpleNamespace(
                id=17,
                user_id=42,
                asset_symbol="USDT",
                direction=TxDirection.WITHDRAWAL,
                amount=Decimal("3"),
                status=TxStatus.PENDING,
                tx_hash=None,
                created_at=created_at,
                service_fee_amount=Decimal("0.3"),
                service_fee_usd=Decimal("0.3"),
                fee_amount=Decimal("0.001"),
                network_fee_usd=Decimal("0.5"),
                network_fee_is_actual=True,
            ),
            "ethereum",
            "ETH",
            SimpleNamespace(
                id=quote_id,
                platform_fee_amount=Decimal("0"),
                platform_fee_usd=Decimal("0"),
                estimated_network_fee=Decimal("0"),
                estimated_network_fee_usd=Decimal("0"),
            ),
            None,
            None,
            3,
            "primary",
            "USDT",
        ),
        (
            SimpleNamespace(
                id=18,
                user_id=42,
                asset_symbol="USDT",
                direction=TxDirection.WITHDRAWAL,
                amount=Decimal("4"),
                status=TxStatus.PENDING,
                tx_hash=None,
                created_at=datetime(2026, 1, 3, tzinfo=UTC),
            ),
            "ethereum",
            "ETH",
            None,
            None,
            None,
            3,
            "primary",
            None,
        ),
    ]
    operation = SimpleNamespace(
        id=operation_id,
        operation_type="withdrawal",
        status="reserved",
        review_status="pending_review",
        created_at=operation_at,
    )
    quote = SimpleNamespace(
        id=quote_id,
        user_id=42,
        amount=Decimal("5"),
        platform_fee_amount=Decimal("0"),
        platform_fee_usd=Decimal("0"),
        estimated_network_fee=Decimal("0"),
        estimated_network_fee_usd=Decimal("0"),
    )
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[2, 1]),
        scalars=AsyncMock(return_value=[]),
        execute=AsyncMock(
            side_effect=[
                txs,
                [(operation, quote, "ethereum", "USDT", 3, "primary")],
                [],
            ]
        ),
    )
    created_after = datetime(2026, 1, 1, tzinfo=UTC)
    created_before = datetime(2026, 1, 6, tzinfo=UTC)

    response = await list_transaction_status(
        limit=1,
        offset=1,
        user_id=42,
        network=" ETHEREUM ",
        asset=" usdt ",
        status="pending_review",
        created_after=created_after,
        created_before=created_before,
        session=session,
    )

    assert response["total"] == 3
    assert response["limit"] == 1
    assert response["offset"] == 1
    assert response["items"][0]["transaction_id"] == 17
    assert response["items"][0]["operation_id"] is None
    assert response["items"][0]["display_status"] == "pending"
    assert response["items"][0]["wallet_label"] == "primary"
    assert response["items"][0]["fees"] == [
        {
            "type": "service",
            "amount": "0.3",
            "asset": "USDT",
            "amount_usd": "0.3",
        },
        {
            "type": "network_actual",
            "amount": "0.001",
            "asset": "ETH",
            "amount_usd": "0.5",
        },
    ]

    transaction_query = session.execute.await_args_list[0].args[0]
    operation_query = session.execute.await_args_list[1].args[0]
    for query in (transaction_query, operation_query):
        compiled = query.compile()
        assert 42 in compiled.params.values()
        assert "ethereum" in compiled.params.values()
        assert "USDT" in compiled.params.values()
        assert "pending_review" in compiled.params.values()
        assert created_after in compiled.params.values()
        assert created_before in compiled.params.values()
        assert 2 in compiled.params.values()


@pytest.mark.asyncio
async def test_transaction_status_rejects_non_persisted_status() -> None:
    session = SimpleNamespace(scalar=AsyncMock(), execute=AsyncMock())

    with pytest.raises(HTTPException) as exc_info:
        await list_transaction_status(
            **{
                **_empty_query_parameters(),
                "status": "settled_by_guess",
            },
            session=session,
        )

    assert exc_info.value.status_code == 422
    session.scalar.assert_not_awaited()
