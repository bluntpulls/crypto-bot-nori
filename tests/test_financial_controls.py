from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.database.enums import TxDirection, TxStatus, WalletMode
from app.database.models import Transaction
from app.services.financial_ledger_service import (
    FinancialLedgerConflict,
    FinancialLedgerService,
)
from app.services.limits_service import LimitsService
from app.services.transaction_service import TransactionService

ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.usefixtures("allow_financial_execution")


def test_withdrawal_usd_migration_is_additive() -> None:
    migration = (ROOT / "alembic" / "versions" / "0004_withdrawal_usd.py").read_text(
        encoding="utf-8"
    )
    upgrade = migration.split("def downgrade()", 1)[0]
    assert '"transactions"' in upgrade
    assert '"withdrawal_requests"' in upgrade
    assert 'sa.Column("amount_usd"' in upgrade
    assert "drop_column" not in upgrade


def test_limits_use_database_row_lock_and_reservation_statuses() -> None:
    transaction_source = ROOT.joinpath(
        "app",
        "services",
        "transaction_service.py",
    ).read_text(encoding="utf-8")
    limits_source = ROOT.joinpath(
        "app",
        "services",
        "limits_service.py",
    ).read_text(encoding="utf-8")
    assert "with_for_update()" in transaction_source
    assert "TxStatus.PENDING" in limits_source
    assert "TxStatus.CONFIRMING" in limits_source
    assert "TxStatus.CONFIRMED" in limits_source
    assert "TxStatus.FAILED" not in limits_source
    assert "TxStatus.CANCELLED" not in limits_source


@pytest.mark.asyncio
async def test_direct_non_usdt_withdrawal_requires_reviewed_quote_before_signing() -> None:
    session = MagicMock()
    settings = MagicMock(
        custodial_enabled=True,
        withdrawal_per_tx_limit=500,
        withdrawal_daily_limit=1000,
    )
    adapters = MagicMock()
    prices = MagicMock()
    prices.get_verified_usd_price = AsyncMock(return_value=None)
    service = TransactionService(session, settings, adapters, prices)

    service.estimate_withdrawal = AsyncMock()
    service.txs.get_by_idempotency = AsyncMock(return_value=None)
    service.wallets.unlock_private_key = MagicMock()

    wallet = MagicMock(
        mode=WalletMode.CUSTODIAL,
        user_id=42,
        is_active=True,
        status="active",
    )
    with pytest.raises(ValueError, match="requires a reviewed quote"):
        await service.create_and_broadcast(
            user_id=42,
            wallet=wallet,
            network_key="ethereum",
            symbol="ETH",
            to_address="0xto",
            amount=Decimal("1"),
            idempotency_key="unpriced-withdrawal",
        )

    service.estimate_withdrawal.assert_not_awaited()
    prices.get_verified_usd_price.assert_not_awaited()
    service.wallets.unlock_private_key.assert_not_called()
    adapters.get.assert_not_called()


@pytest.mark.asyncio
async def test_direct_usdt_withdrawal_requires_reviewed_ledger_reservation() -> None:
    session = MagicMock()
    settings = MagicMock(
        custodial_enabled=True,
        withdrawal_per_tx_limit=500,
        withdrawal_daily_limit=1000,
    )
    adapters = MagicMock()
    prices = MagicMock()
    service = TransactionService(session, settings, adapters, prices)
    service.estimate_withdrawal = AsyncMock()
    service.get_existing_withdrawal = AsyncMock(return_value=None)
    service.wallets.validate_financial_wallet = MagicMock()
    service.wallets.unlock_private_key = MagicMock()
    wallet = MagicMock(
        mode=WalletMode.CUSTODIAL,
        user_id=42,
        is_active=True,
        status="active",
    )

    with pytest.raises(ValueError, match="reviewed quote and ledger reservation"):
        await service.create_and_broadcast(
            user_id=42,
            wallet=wallet,
            network_key="ethereum",
            symbol="USDT",
            to_address="0xrecipient",
            amount=Decimal("50"),
            idempotency_key="unreviewed-usdt-withdrawal",
        )

    service.estimate_withdrawal.assert_not_awaited()
    service.wallets.unlock_private_key.assert_not_called()
    adapters.get.assert_not_called()


@pytest.mark.asyncio
async def test_pending_idempotency_retry_never_resigns() -> None:
    quote_id = uuid4()
    operation_id = uuid4()
    existing = Transaction(
        id=7,
        user_id=42,
        wallet_id=1,
        network_id=1,
        token_id=1,
        direction=TxDirection.WITHDRAWAL,
        status=TxStatus.PENDING,
        amount=Decimal("1"),
        asset_symbol="ETH",
        confirmations=0,
        to_address="0xabc",
        idempotency_key="old-recovery-key",
        tx_hash=None,
        transfer_quote_id=quote_id,
    )
    session = MagicMock()
    settings = MagicMock(custodial_enabled=True)
    adapters = MagicMock()
    prices = MagicMock()
    service = TransactionService(session, settings, adapters, prices)
    service.wallets.validate_financial_wallet = MagicMock()
    service._validate_reviewed_quote = AsyncMock(  # type: ignore[method-assign]
        return_value=(
            SimpleNamespace(
                id=quote_id,
                network_id=1,
                asset_token_id=1,
                recipient_address="0xabc",
            ),
            SimpleNamespace(id=operation_id, status="reserved"),
        )
    )
    service.get_existing_withdrawal = AsyncMock(return_value=None)  # type: ignore[method-assign]
    session.scalar = AsyncMock(return_value=existing)
    service.estimate_withdrawal = AsyncMock()
    service.wallets.unlock_private_key = MagicMock()
    wallet = MagicMock(
        mode=WalletMode.CUSTODIAL,
        id=1,
        user_id=42,
        is_active=True,
        status="active",
    )

    result = await service.create_and_broadcast(
        user_id=42,
        wallet=wallet,
        network_key="ethereum",
        symbol="ETH",
        to_address="0xabc",
        amount=Decimal("1"),
        idempotency_key=f"reviewed-withdrawal:{quote_id}",
        transfer_quote_id=quote_id,
        financial_operation_id=operation_id,
    )

    assert result is existing
    assert existing.idempotency_key == "old-recovery-key"
    service.estimate_withdrawal.assert_not_awaited()
    service.wallets.unlock_private_key.assert_not_called()
    adapters.get.assert_not_called()


def _approved_withdrawal_ledger(
    *,
    fee_amount: Decimal,
    review_status: str = "approved",
) -> tuple[FinancialLedgerService, SimpleNamespace, SimpleNamespace]:
    quote_id = uuid4()
    operation = SimpleNamespace(
        id=uuid4(),
        operation_type="withdrawal",
        status="reserved",
        review_status=review_status,
    )
    quote = SimpleNamespace(
        id=quote_id,
        operation_type="withdrawal",
        status="confirmed",
        network_id=1,
        asset_token_id=2,
        wallet_id=3,
        amount=Decimal("1"),
        platform_fee_amount=fee_amount,
        fee_token_id=4,
    )
    return FinancialLedgerService(MagicMock()), operation, quote


@pytest.mark.asyncio
async def test_reviewed_withdrawal_reservation_rejects_pending_review_operation() -> None:
    ledger, operation, quote = _approved_withdrawal_ledger(
        fee_amount=Decimal("0"),
        review_status="pending_review",
    )
    setattr(ledger, "_load_operation", AsyncMock(return_value=(operation, quote, None)))
    lock_token = AsyncMock()
    setattr(ledger, "_lock_token", lock_token)

    with pytest.raises(FinancialLedgerConflict, match="unresolved approved operation"):
        await ledger.assert_reviewed_withdrawal_reservation(
            operation_id=operation.id,
            quote_id=quote.id,
        )

    lock_token.assert_not_awaited()


@pytest.mark.asyncio
async def test_reviewed_withdrawal_reservation_rejects_missing_principal_journal() -> None:
    ledger, operation, quote = _approved_withdrawal_ledger(fee_amount=Decimal("0"))
    setattr(ledger, "_load_operation", AsyncMock(return_value=(operation, quote, None)))
    setattr(
        ledger,
        "_lock_token",
        AsyncMock(return_value=SimpleNamespace(id=quote.asset_token_id, decimals=6)),
    )
    setattr(
        ledger,
        "_get_account",
        AsyncMock(
            side_effect=[
                SimpleNamespace(id=10, is_active=True),
                SimpleNamespace(id=11, is_active=True),
            ]
        ),
    )
    setattr(ledger, "_get_journal", AsyncMock(return_value=None))

    with pytest.raises(FinancialLedgerConflict, match="principal reservation is missing"):
        await ledger.assert_reviewed_withdrawal_reservation(
            operation_id=operation.id,
            quote_id=quote.id,
        )


@pytest.mark.asyncio
async def test_zero_fee_reviewed_withdrawal_needs_no_fee_journal() -> None:
    ledger, operation, quote = _approved_withdrawal_ledger(fee_amount=Decimal("0"))
    principal_journal = object()
    get_journal = AsyncMock(
        side_effect=[principal_journal, None, None, None]
    )
    setattr(ledger, "_load_operation", AsyncMock(return_value=(operation, quote, None)))
    setattr(
        ledger,
        "_lock_token",
        AsyncMock(return_value=SimpleNamespace(id=quote.asset_token_id, decimals=6)),
    )
    setattr(
        ledger,
        "_get_account",
        AsyncMock(
            side_effect=[
                SimpleNamespace(id=10, is_active=True),
                SimpleNamespace(id=11, is_active=True),
            ]
        ),
    )
    setattr(ledger, "_get_journal", get_journal)
    setattr(ledger, "_assert_journal", AsyncMock())
    setattr(ledger, "_account_balance", AsyncMock(return_value=Decimal("1")))
    setattr(ledger, "_get_assessment", AsyncMock(return_value=None))
    setattr(
        ledger.session,
        "get",
        AsyncMock(return_value=SimpleNamespace(id=quote.network_id, key="ethereum")),
    )

    await ledger.assert_reviewed_withdrawal_reservation(
        operation_id=operation.id,
        quote_id=quote.id,
    )

    assert [awaited.args[1] for awaited in get_journal.await_args_list] == [
        "withdrawal_reservation",
        "withdrawal_settlement",
        "withdrawal_release",
        "reservation",
    ]
    ledger.session.get.assert_awaited_once()
    assert ledger.session.get.await_args.args[1] == quote.network_id


@pytest.mark.asyncio
async def test_reviewed_withdrawal_reservation_rejects_missing_fee_journal() -> None:
    ledger, operation, quote = _approved_withdrawal_ledger(
        fee_amount=Decimal("0.1")
    )
    principal_journal = object()
    setattr(ledger, "_load_operation", AsyncMock(return_value=(operation, quote, None)))
    setattr(
        ledger,
        "_lock_token",
        AsyncMock(return_value=SimpleNamespace(id=quote.asset_token_id, decimals=6)),
    )
    setattr(
        ledger,
        "_get_account",
        AsyncMock(
            side_effect=[
                SimpleNamespace(id=10, is_active=True),
                SimpleNamespace(id=11, is_active=True),
                SimpleNamespace(id=12, is_active=True),
                SimpleNamespace(id=13, is_active=True),
            ]
        ),
    )
    setattr(
        ledger,
        "_get_journal",
        AsyncMock(side_effect=[principal_journal, None, None, None]),
    )
    setattr(ledger, "_assert_journal", AsyncMock())
    setattr(ledger, "_account_balance", AsyncMock(return_value=Decimal("1")))
    setattr(
        ledger,
        "_get_assessment",
        AsyncMock(return_value=SimpleNamespace(status="reserved")),
    )
    setattr(
        ledger.session,
        "get",
        AsyncMock(
            side_effect=[
                SimpleNamespace(id=quote.network_id, key="ethereum"),
                SimpleNamespace(id=quote.fee_token_id),
            ]
        ),
    )

    with pytest.raises(FinancialLedgerConflict, match="fee reservation is missing"):
        await ledger.assert_reviewed_withdrawal_reservation(
            operation_id=operation.id,
            quote_id=quote.id,
        )


@pytest.mark.asyncio
async def test_cumulative_daily_usd_limit() -> None:
    session = MagicMock()

    async def scalar(*_args, **_kwargs):
        return Decimal("600")

    session.scalar = scalar
    settings = MagicMock(
        withdrawal_per_tx_limit=500,
        withdrawal_daily_limit=1000,
        new_address_cooldown_seconds=300,
    )
    service = LimitsService(session, settings)

    async def not_blocked(_address: str) -> bool:
        return False

    service.denylist.is_blocked = not_blocked
    with pytest.raises(ValueError, match="cumulative daily"):
        await service.assert_can_withdraw(
            user_id=42,
            to_address="0xnew",
            amount=Decimal("1"),
            amount_usd=Decimal("500"),
        )
