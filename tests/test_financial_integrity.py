from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.config import get_settings
from app.database.enums import (
    AssetKind,
    CheckStatus,
    InvoiceStatus,
    LedgerKind,
    TxDirection,
    TxStatus,
    UserStatus,
    WalletMode,
)
from app.database.models.entities import (
    LedgerEntry,
    PaymentCheck,
    PaymentCheckClaim,
    PaymentInvoice,
    SupportedToken,
    Transaction,
    User,
    Wallet,
    WithdrawalRequest,
)
from app.services.transaction_service import TransactionService
from app.services.check_service import payment_check_claim_status
from app.bot.ui.texts import check_claim_status

ROOT = Path(__file__).resolve().parents[1]


def test_telegram_quote_review_is_user_bound_and_non_executable() -> None:
    source = (ROOT / "app" / "bot" / "handlers" / "send.py").read_text(
        encoding="utf-8"
    )
    keyboard_source = (
        ROOT / "app" / "bot" / "keyboards" / "menus.py"
    ).read_text(encoding="utf-8")
    assert "wallet_id=wallet.id" in source
    assert "quote_id=quote_id" in source
    assert "idempotency_key=idempotency_key" in source
    assert "user_id=user.id" in source
    assert 'callback_data=f"quote:review:{quote_id}"' in keyboard_source
    assert 'callback_data="send:confirm"' not in keyboard_source
    assert "create_and_broadcast" not in source
    internal_transfer_guard = 'quote.operation_type != "ledger_transfer"'
    assert internal_transfer_guard in source
    assert source.index(internal_transfer_guard) < source.index(
        "execute_internal_transfer"
    )


def test_archived_wallet_service_guard_exists_in_financial_paths() -> None:
    transaction_source = (
        ROOT / "app" / "services" / "transaction_service.py"
    ).read_text(encoding="utf-8")
    wallet_source = (
        ROOT / "app" / "services" / "wallet_service.py"
    ).read_text(encoding="utf-8")
    api_source = (
        ROOT / "app" / "api" / "routes" / "wallets.py"
    ).read_text(encoding="utf-8")
    check_source = (
        ROOT / "app" / "services" / "check_service.py"
    ).read_text(encoding="utf-8")
    assert "validate_financial_wallet" in transaction_source
    assert "Archived wallets cannot execute financial operations" in wallet_source
    assert "validate_financial_wallet" in api_source
    assert "validate_financial_wallet" in check_source


def test_database_integrity_migration_contains_constraints() -> None:
    migration = (
        ROOT / "alembic" / "versions" / "0006_wallet_integrity.py"
    ).read_text(encoding="utf-8")
    assert "ck_wallet_status" in migration
    assert "ck_wallet_type" in migration
    assert "ck_wallet_selected_active" in migration
    assert "uq_one_selected_active_wallet_per_user" in migration
    assert "uq_ledger_entry_operation" in migration


def test_withdrawal_review_migration_backfills_all_evm_and_solana_assets() -> None:
    migration = (
        ROOT / "alembic" / "versions" / "0060_admin_withdrawal_review.py"
    ).read_text(encoding="utf-8")
    upgrade = migration.split("def downgrade()", 1)[0]

    assert upgrade.count("sn.network_family IN ('evm', 'solana')") == 2
    assert "review_status = 'legacy_confirmed'" in upgrade
    assert "review_status = 'pending_review'" in upgrade
    assert "upper(st.symbol)" not in upgrade


def test_review_status_migration_preserves_operation_identity_guard() -> None:
    initial_migration = (
        ROOT / "alembic" / "versions" / "0060_admin_withdrawal_review.py"
    ).read_text(encoding="utf-8")
    migration = (
        ROOT / "alembic" / "versions" / "0061_review_status_transition_guard.py"
    ).read_text(encoding="utf-8")
    normalized_migration = " ".join(initial_migration.split())
    disable_guard_at = normalized_migration.index(
        "DISABLE TRIGGER trg_financial_operation_guard"
    )
    guard_at = normalized_migration.index(
        "CREATE OR REPLACE FUNCTION guard_financial_operation"
    )
    backfill_at = normalized_migration.index("UPDATE financial_operations")
    final_backfill_at = normalized_migration.rindex("UPDATE financial_operations")
    enable_guard_at = normalized_migration.index(
        "ENABLE TRIGGER trg_financial_operation_guard"
    )
    assert disable_guard_at < guard_at < backfill_at
    assert final_backfill_at < enable_guard_at
    assert "'status' - 'updated_at' - 'review_status'" in initial_migration
    assert "'status' - 'updated_at' - 'review_status'" in migration
    assert "OLD.review_status <> 'pending_review'" in migration
    assert "NEW.review_status NOT IN ('approved', 'rejected')" in migration
    assert "invalid financial operation status transition" in migration
    assert "Cannot restore the immutable review guard while review state is in use" in migration


def test_payment_check_migration_does_not_create_enum_twice() -> None:
    migration = (
        ROOT / "alembic" / "versions" / "0002_checks.py"
    ).read_text(encoding="utf-8")
    assert "postgresql.ENUM(" in migration
    assert 'name="check_status",' in migration
    assert "create_type=False" in migration


def test_payment_check_claim_migration_preserves_financial_history() -> None:
    migration = (
        ROOT
        / "alembic"
        / "versions"
        / "0062_payment_check_reviewed_claims.py"
    ).read_text(encoding="utf-8")
    upgrade = migration.split("def downgrade()", 1)[0]

    assert 'down_revision = "0061_review_guard"' in upgrade
    assert 'op.create_table(\n        "payment_check_claims"' in upgrade
    assert 'sa.ForeignKey(\n                "transfer_quotes.id"' in upgrade
    assert 'ondelete="RESTRICT"' in upgrade
    assert "uq_payment_check_claim_quote" in upgrade
    assert "uq_payment_check_claim_idempotency" in upgrade
    assert "CREATE TRIGGER payment_check_claim_history_guard" in upgrade
    assert "payment check claims cannot be deleted" in upgrade
    assert (
        "Cannot drop payment-check claims while payout or review history exists"
        in migration
    )
    assert "op.drop_table(\"payment_check_claims\")" in migration
    assert any(
        constraint.name == "uq_payment_check_claim_quote"
        for constraint in PaymentCheckClaim.__table__.constraints
    )


def test_payment_check_claim_status_and_user_message_do_not_claim_early_payment() -> None:
    pending = SimpleNamespace(status="reserved", review_status="pending_review")
    approved = SimpleNamespace(status="reserved", review_status="approved")
    succeeded = SimpleNamespace(status="succeeded", review_status="approved")
    assert payment_check_claim_status(pending, None) == "pending_review"
    assert payment_check_claim_status(approved, None) == "approved"
    assert (
        payment_check_claim_status(
            approved,
            SimpleNamespace(status=TxStatus.PENDING),
        )
        == "processing"
    )
    assert payment_check_claim_status(succeeded, None) == "completed"
    assert payment_check_claim_status(pending, None, "expired") == "expired"

    message = check_claim_status(
        get_settings(),
        amount=Decimal("2"),
        symbol="USDT",
        status="pending_review",
    )
    assert "Ожидает проверки администратора" in message
    assert "Уже на балансе NORI" not in message


def test_orm_enum_labels_match_migration_values() -> None:
    enum_columns = (
        (User.__table__.c.status.type, UserStatus),
        (Wallet.__table__.c.mode.type, WalletMode),
        (SupportedToken.__table__.c.kind.type, AssetKind),
        (Transaction.__table__.c.direction.type, TxDirection),
        (Transaction.__table__.c.status.type, TxStatus),
        (WithdrawalRequest.__table__.c.status.type, TxStatus),
        (PaymentCheck.__table__.c.status.type, CheckStatus),
        (LedgerEntry.__table__.c.kind.type, LedgerKind),
        (PaymentInvoice.__table__.c.status.type, InvoiceStatus),
    )
    for column_type, enum_class in enum_columns:
        assert column_type.enums == [member.value for member in enum_class]


def test_solana_key_column_has_additive_migration() -> None:
    migration = (
        ROOT / "alembic" / "versions" / "0007_wallet_solana_key.py"
    ).read_text(encoding="utf-8")
    assert 'down_revision = "0006_wallet_integrity"' in migration
    assert 'sa.Column("encrypted_solana_key", sa.Text(), nullable=True)' in migration
    assert "Cannot drop encrypted_solana_key while wallet ciphertext exists" in migration


@pytest.mark.asyncio
async def test_transaction_service_rejects_archived_wallet_before_signing(
    allow_financial_execution: None,
) -> None:
    session = MagicMock()
    settings = MagicMock(
        custodial_enabled=True,
        withdrawal_per_tx_limit=500,
        withdrawal_daily_limit=1000,
    )
    adapters = MagicMock()
    prices = MagicMock()
    service = TransactionService(session, settings, adapters, prices)
    service.txs.get_by_idempotency = AsyncMock(return_value=None)

    wallet = MagicMock(
        mode=WalletMode.CUSTODIAL,
        user_id=42,
        is_active=False,
        status="archived",
    )
    service.wallets.unlock_private_key = MagicMock()

    with pytest.raises(PermissionError, match="Archived"):
        await service.create_and_broadcast(
            user_id=42,
            wallet=wallet,
            network_key="ethereum",
            symbol="ETH",
            to_address="0xabc",
            amount=Decimal("1"),
            idempotency_key="archived-wallet-test",
        )

    service.wallets.unlock_private_key.assert_not_called()
    adapters.get.assert_not_called()


def test_invoice_payment_is_single_transaction_and_ledger_is_idempotent() -> None:
    invoice_source = (
        ROOT / "app" / "services" / "invoice_service.py"
    ).read_text(encoding="utf-8")
    ledger_source = (
        ROOT / "app" / "services" / "ledger_service.py"
    ).read_text(encoding="utf-8")
    assert "with_for_update()" in invoice_source
    assert "invoice.status = InvoiceStatus.PAID" in invoice_source
    assert "await self.session.commit()" in invoice_source
    assert "existing_debit" in ledger_source
    assert ".with_for_update()" in ledger_source
