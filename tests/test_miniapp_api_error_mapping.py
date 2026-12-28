from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api.routes import miniapp
from app.core.financial_execution import FinancialExecutionDisabledError
from app.database.repositories import TransactionRepository
from app.services import check_service, transaction_service


@pytest.fixture
def miniapp_check_route_dependencies(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    user = SimpleNamespace(id=7, telegram_id=77, status="active")
    wallet = SimpleNamespace(id=12)
    check = SimpleNamespace(code="TESTCHECK", creator_user_id=user.id)
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=check),
        scalars=AsyncMock(),
        execute=AsyncMock(),
    )
    settings = SimpleNamespace(bot_username="nori", miniapp_url="")

    @asynccontextmanager
    async def session_context():
        yield session

    class Wallets:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def get_wallet(self, *_args, **_kwargs):
            return wallet

    class ServiceStub:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

    async def get_redis():
        return object()

    async def require_user(*_args, **_kwargs):
        return user

    monkeypatch.setattr(miniapp, "SessionLocal", lambda: session_context())
    monkeypatch.setattr(miniapp, "get_settings", lambda: settings)
    monkeypatch.setattr(miniapp, "_require_approved_user", require_user)
    monkeypatch.setattr(miniapp, "AdapterRegistry", ServiceStub)
    monkeypatch.setattr(miniapp, "WalletService", Wallets)
    monkeypatch.setattr(miniapp, "PriceService", ServiceStub)
    monkeypatch.setattr(miniapp, "BalanceService", ServiceStub)
    monkeypatch.setattr(miniapp, "get_redis", get_redis)
    monkeypatch.setattr(transaction_service, "TransactionService", ServiceStub)
    return SimpleNamespace(user=user, wallet=wallet, check=check, session=session)


@pytest.mark.asyncio
async def test_miniapp_check_creation_reports_disabled_execution_as_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    miniapp_check_route_dependencies: SimpleNamespace,
) -> None:
    del miniapp_check_route_dependencies

    class CheckServiceStub:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def create(self, **_kwargs):
            raise FinancialExecutionDisabledError("Financial execution is disabled")

    monkeypatch.setattr(check_service, "CheckService", CheckServiceStub)

    with pytest.raises(HTTPException) as error:
        await miniapp.miniapp_create_check(
            {"wallet_id": 12, "amount": "10", "symbol": "USDT", "network_key": "solana"}
        )

    assert error.value.status_code == 503
    assert error.value.detail == "Financial execution is disabled"


@pytest.mark.asyncio
async def test_miniapp_check_creation_does_not_convert_unexpected_errors_to_400(
    monkeypatch: pytest.MonkeyPatch,
    miniapp_check_route_dependencies: SimpleNamespace,
) -> None:
    del miniapp_check_route_dependencies

    class CheckServiceStub:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def create(self, **_kwargs):
            raise RuntimeError("database connection detail")

    monkeypatch.setattr(check_service, "CheckService", CheckServiceStub)

    with pytest.raises(RuntimeError, match="database connection detail"):
        await miniapp.miniapp_create_check(
            {"wallet_id": 12, "amount": "10", "symbol": "USDT", "network_key": "solana"}
        )


@pytest.mark.asyncio
async def test_miniapp_check_cancellation_preserves_expected_client_validation(
    monkeypatch: pytest.MonkeyPatch,
    miniapp_check_route_dependencies: SimpleNamespace,
) -> None:
    del miniapp_check_route_dependencies

    class CheckServiceStub:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def cancel(self, *_args, **_kwargs):
            raise ValueError("Check cannot be cancelled")

    monkeypatch.setattr(check_service, "CheckService", CheckServiceStub)

    with pytest.raises(HTTPException) as error:
        await miniapp.miniapp_cancel_check("TESTCHECK")

    assert error.value.status_code == 400
    assert error.value.detail == "Check cannot be cancelled"


@pytest.mark.asyncio
async def test_miniapp_check_cancellation_does_not_convert_unexpected_errors_to_400(
    monkeypatch: pytest.MonkeyPatch,
    miniapp_check_route_dependencies: SimpleNamespace,
) -> None:
    del miniapp_check_route_dependencies

    class CheckServiceStub:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def cancel(self, *_args, **_kwargs):
            raise RuntimeError("database connection detail")

    monkeypatch.setattr(check_service, "CheckService", CheckServiceStub)

    with pytest.raises(RuntimeError, match="database connection detail"):
        await miniapp.miniapp_cancel_check("TESTCHECK")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("review_status", "operation_status", "tron_status", "expected_status"),
    [
        ("pending_review", "reserved", None, "pending_review"),
        ("rejected", "failed", None, "rejected"),
        ("approved", "uncertain", None, "uncertain"),
        ("approved", "reserved", None, "approved"),
        ("approved", "reserved", "UNCERTAIN", "uncertain"),
        ("approved", "reserved", "SIGNED", "signed"),
    ],
)
async def test_miniapp_history_includes_reviewed_withdrawal_state(
    monkeypatch: pytest.MonkeyPatch,
    miniapp_check_route_dependencies: SimpleNamespace,
    review_status: str,
    operation_status: str,
    tron_status: str | None,
    expected_status: str,
) -> None:
    dependencies = miniapp_check_route_dependencies
    created_at = datetime.now(timezone.utc)
    operation = SimpleNamespace(
        id="operation-123",
        review_status=review_status,
        status=operation_status,
        created_at=created_at,
    )
    quote = SimpleNamespace(
        user_id=dependencies.user.id,
        operation_type="withdrawal",
        status="confirmed",
        id="quote-123",
        amount="40",
    )
    network = SimpleNamespace(name="Sepolia")
    token = SimpleNamespace(symbol="USDT")
    wallet = SimpleNamespace(id=7, label="Primary")
    tron_intent = (
        SimpleNamespace(status=tron_status, transaction_id=None)
        if tron_status is not None
        else None
    )

    async def no_transactions(*_args, **_kwargs):
        return []

    monkeypatch.setattr(TransactionRepository, "list_for_user", no_transactions)
    dependencies.session.scalars.side_effect = [[], [], []]
    dependencies.session.execute.side_effect = [
        [(operation, quote, network, token, None, wallet, tron_intent)],
        [],
        [],
        [],
    ]

    result = await miniapp.miniapp_history()

    expected_item = {
        "kind": "reviewed_withdrawal",
        "direction": "withdrawal",
        "amount": "40",
        "symbol": "USDT",
        "network": "Sepolia",
        "status": expected_status,
        "ref": "quote-123",
        "transaction_id": None,
        "operation_id": "operation-123",
        "quote_id": "quote-123",
        "wallet": "Primary #7",
        "fees": [],
        "at": created_at.isoformat(),
    }
    if tron_status is not None:
        expected_item["withdrawal_status"] = tron_status
    assert result["items"] == [expected_item]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("recovery_status", "transaction_status", "expected_status"),
    [
        ("broadcast_uncertain", "pending", "uncertain"),
        ("signing", "pending", "signing"),
        ("pending", "pending", "broadcast"),
        ("pending", "confirming", "confirming"),
    ],
)
async def test_miniapp_history_projects_withdrawal_execution_status(
    monkeypatch: pytest.MonkeyPatch,
    miniapp_check_route_dependencies: SimpleNamespace,
    recovery_status: str,
    transaction_status: str,
    expected_status: str,
) -> None:
    dependencies = miniapp_check_route_dependencies
    created_at = datetime.now(timezone.utc)
    operation = SimpleNamespace(
        review_status="approved",
        status="reserved",
        created_at=created_at,
    )
    quote = SimpleNamespace(
        user_id=dependencies.user.id,
        operation_type="withdrawal",
        status="confirmed",
        id="quote-uncertain",
        amount="40",
    )
    network = SimpleNamespace(name="Sepolia")
    token = SimpleNamespace(symbol="USDT")
    wallet = SimpleNamespace(id=7, label="Primary")
    transaction = SimpleNamespace(
        id=99,
        transfer_quote_id=quote.id,
        direction=SimpleNamespace(value="withdrawal"),
        amount="40",
        asset_symbol="USDT",
        status=SimpleNamespace(value=transaction_status),
        tx_hash="0xuncertain",
        created_at=created_at,
        fee_amount=None,
        service_fee_usd=Decimal("0"),
        network_fee_is_actual=False,
        network_fee_usd=None,
        wallet=wallet,
    )

    async def list_transactions(*_args, **_kwargs):
        return [transaction]

    monkeypatch.setattr(
        TransactionRepository,
        "list_for_user",
        list_transactions,
    )
    execution = SimpleNamespace(
        transaction_id=transaction.id,
        recovery_status=recovery_status,
    )
    dependencies.session.scalars.side_effect = [[], [execution], [], []]
    dependencies.session.execute.side_effect = [
        [(operation, quote, network, token, transaction, wallet, None)],
        [],
        [],
        [],
    ]

    result = await miniapp.miniapp_history()

    assert result["items"] == [
        {
            "kind": "chain",
            "direction": "withdrawal",
            "amount": "40",
            "symbol": "USDT",
            "status": expected_status,
            "ref": "0xuncertain",
            "transaction_id": 99,
            "quote_id": "quote-uncertain",
            "wallet": "Primary #7",
            "fees": [],
            "deposit_ledger_state": None,
            "at": created_at.isoformat(),
        }
    ]


@pytest.mark.asyncio
async def test_miniapp_history_shows_deposit_ledger_credit_state(
    monkeypatch: pytest.MonkeyPatch,
    miniapp_check_route_dependencies: SimpleNamespace,
) -> None:
    dependencies = miniapp_check_route_dependencies
    created_at = datetime.now(timezone.utc)
    transaction = SimpleNamespace(
        id=101,
        transfer_quote_id=None,
        direction=SimpleNamespace(value="deposit"),
        amount=Decimal("12.50"),
        asset_symbol="USDT",
        status=SimpleNamespace(value="confirmed"),
        tx_hash="0xdeposit",
        created_at=created_at,
        fee_amount=None,
        service_fee_usd=Decimal("0"),
        network_fee_is_actual=False,
        network_fee_usd=None,
        wallet=SimpleNamespace(id=12, label="Main"),
    )
    deposit = SimpleNamespace(
        id=3,
        transaction_id=transaction.id,
        ledger_state="pending",
    )

    async def list_transactions(*_args, **_kwargs):
        return [transaction]

    monkeypatch.setattr(
        TransactionRepository,
        "list_for_user",
        list_transactions,
    )
    dependencies.session.scalars.side_effect = [[deposit], [], [], []]
    dependencies.session.execute.side_effect = [[], [], [], []]

    result = await miniapp.miniapp_history()

    assert result["items"] == [
        {
            "kind": "chain",
            "direction": "deposit",
            "amount": "12.50",
            "symbol": "USDT",
            "status": "awaiting_credit",
            "ref": "0xdeposit",
            "transaction_id": 101,
            "quote_id": None,
            "wallet": "Main #12",
            "fees": [],
            "deposit_ledger_state": "pending",
            "at": created_at.isoformat(),
        }
    ]
