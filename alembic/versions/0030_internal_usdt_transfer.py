"""Add durable internal-transfer journal identity.

Revision ID: 0030_internal_usdt_transfer
Revises: 0029_tron_deposit_credit
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0030_internal_usdt_transfer"
down_revision = "0029_tron_deposit_credit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "financial_operations",
        sa.Column("recipient_user_id", sa.Integer(), nullable=True),
    )
    op.add_column(
        "financial_operations",
        sa.Column("recipient_wallet_id", sa.Integer(), nullable=True),
    )
    op.create_foreign_key(
        "fk_financial_operation_recipient_wallet_owner",
        "financial_operations",
        "wallets",
        ["recipient_wallet_id", "recipient_user_id"],
        ["id", "user_id"],
        ondelete="RESTRICT",
    )
    op.create_check_constraint(
        "ck_financial_operation_recipient_wallet_pair",
        "financial_operations",
        "(recipient_user_id IS NULL AND recipient_wallet_id IS NULL) OR "
        "(recipient_user_id IS NOT NULL AND recipient_wallet_id IS NOT NULL)",
    )
    op.drop_constraint(
        "ck_financial_journal_type",
        "financial_journals",
        type_="check",
    )
    op.create_check_constraint(
        "ck_financial_journal_type",
        "financial_journals",
        "journal_type IN ('reservation', 'accrual', 'release', 'reversal', "
        "'settlement', 'deposit', 'deposit_reversal', 'internal_transfer')",
    )
    op.create_index(
        "uq_financial_journal_internal_transfer",
        "financial_journals",
        ["operation_id"],
        unique=True,
        postgresql_where=sa.text("journal_type = 'internal_transfer'"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    has_internal_transfers = bind.scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM financial_journals "
            "WHERE journal_type = 'internal_transfer') "
            "OR EXISTS (SELECT 1 FROM financial_operations "
            "WHERE recipient_user_id IS NOT NULL OR recipient_wallet_id IS NOT NULL)"
        )
    )
    if has_internal_transfers:
        raise RuntimeError(
            "Cannot downgrade internal USDT transfers while transfer accounting exists"
        )

    op.drop_index(
        "uq_financial_journal_internal_transfer",
        table_name="financial_journals",
    )
    op.drop_constraint(
        "ck_financial_journal_type",
        "financial_journals",
        type_="check",
    )
    op.create_check_constraint(
        "ck_financial_journal_type",
        "financial_journals",
        "journal_type IN ('reservation', 'accrual', 'release', 'reversal', "
        "'settlement', 'deposit', 'deposit_reversal')",
    )
    op.drop_constraint(
        "ck_financial_operation_recipient_wallet_pair",
        "financial_operations",
        type_="check",
    )
    op.drop_constraint(
        "fk_financial_operation_recipient_wallet_owner",
        "financial_operations",
        type_="foreignkey",
    )
    op.drop_column("financial_operations", "recipient_wallet_id")
    op.drop_column("financial_operations", "recipient_user_id")
