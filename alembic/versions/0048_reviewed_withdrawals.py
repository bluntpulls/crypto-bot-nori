"""Persist reviewed withdrawal quote and fee snapshots on transactions."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0048_reviewed_withdrawals"
down_revision = "0047_admin_fee_rules"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "transactions",
        sa.Column("network_fee_usd", sa.Numeric(36, 18), nullable=True),
    )
    op.add_column(
        "transactions",
        sa.Column(
            "network_fee_is_actual",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "transactions",
        sa.Column("transfer_quote_id", sa.Uuid(), nullable=True),
    )
    op.add_column(
        "transactions",
        sa.Column("service_fee_token_id", sa.Integer(), nullable=True),
    )
    op.add_column(
        "transactions",
        sa.Column(
            "service_fee_amount",
            sa.Numeric(36, 18),
            nullable=False,
            server_default="0",
        ),
    )
    op.add_column(
        "transactions",
        sa.Column(
            "service_fee_usd",
            sa.Numeric(36, 18),
            nullable=False,
            server_default="0",
        ),
    )
    op.create_foreign_key(
        "fk_transactions_transfer_quote",
        "transactions",
        "transfer_quotes",
        ["transfer_quote_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_transactions_service_fee_token",
        "transactions",
        "supported_tokens",
        ["service_fee_token_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_unique_constraint(
        "uq_transaction_transfer_quote",
        "transactions",
        ["transfer_quote_id"],
    )
    op.create_check_constraint(
        "ck_transactions_nonnegative_service_fee",
        "transactions",
        "service_fee_amount >= 0 AND service_fee_usd >= 0",
    )
    op.create_check_constraint(
        "ck_transactions_service_fee_amount_pair",
        "transactions",
        "(service_fee_amount = 0 AND service_fee_usd = 0) OR "
        "(service_fee_amount > 0 AND service_fee_usd > 0)",
    )
    op.create_check_constraint(
        "ck_transactions_reviewed_quote_fee_identity",
        "transactions",
        "(transfer_quote_id IS NULL AND service_fee_token_id IS NULL "
        "AND service_fee_amount = 0 AND service_fee_usd = 0) OR "
        "(transfer_quote_id IS NOT NULL AND service_fee_token_id IS NOT NULL)",
    )
    op.create_check_constraint(
        "ck_transactions_actual_fee_present",
        "transactions",
        "NOT network_fee_is_actual OR fee_amount IS NOT NULL",
    )


def downgrade() -> None:
    has_reviewed_transactions = op.get_bind().execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM transactions WHERE transfer_quote_id IS NOT NULL)"
        )
    ).scalar()
    if has_reviewed_transactions:
        raise RuntimeError(
            "Cannot remove reviewed withdrawal data while transactions reference quotes"
        )

    op.drop_constraint(
        "ck_transactions_actual_fee_present",
        "transactions",
        type_="check",
    )
    op.drop_constraint(
        "ck_transactions_reviewed_quote_fee_identity",
        "transactions",
        type_="check",
    )
    op.drop_constraint(
        "ck_transactions_service_fee_amount_pair",
        "transactions",
        type_="check",
    )
    op.drop_constraint(
        "ck_transactions_nonnegative_service_fee",
        "transactions",
        type_="check",
    )
    op.drop_constraint(
        "uq_transaction_transfer_quote",
        "transactions",
        type_="unique",
    )
    op.drop_constraint(
        "fk_transactions_service_fee_token",
        "transactions",
        type_="foreignkey",
    )
    op.drop_constraint(
        "fk_transactions_transfer_quote",
        "transactions",
        type_="foreignkey",
    )
    op.drop_column("transactions", "service_fee_usd")
    op.drop_column("transactions", "service_fee_amount")
    op.drop_column("transactions", "service_fee_token_id")
    op.drop_column("transactions", "transfer_quote_id")
    op.drop_column("transactions", "network_fee_is_actual")
    op.drop_column("transactions", "network_fee_usd")
