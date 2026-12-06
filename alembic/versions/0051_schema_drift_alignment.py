"""Align legacy nullability and declared lookup indexes with the ORM."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0051_schema_drift_alignment"
down_revision = "0050_zero_fee_reviewed"
branch_labels = None
depends_on = None

_REQUIRED_COLUMNS = (
    ("deposits", "transaction_id", sa.Integer()),
    ("deposits", "detected_at", sa.DateTime(timezone=True)),
    ("supported_tokens", "network_id", sa.Integer()),
    ("transactions", "user_id", sa.Integer()),
    ("transactions", "wallet_id", sa.Integer()),
    ("transactions", "network_id", sa.Integer()),
    ("wallet_addresses", "wallet_id", sa.Integer()),
    ("wallet_addresses", "network_id", sa.Integer()),
    ("wallets", "user_id", sa.Integer()),
    ("withdrawal_requests", "user_id", sa.Integer()),
    ("withdrawal_requests", "wallet_id", sa.Integer()),
    ("withdrawal_requests", "network_id", sa.Integer()),
    ("withdrawals", "transaction_id", sa.Integer()),
)


def upgrade() -> None:
    bind = op.get_bind()
    nullable_columns = [
        (table, column)
        for table, column, column_type in _REQUIRED_COLUMNS
        if bind.execute(
            sa.text(
                f'SELECT EXISTS (SELECT 1 FROM "{table}" WHERE "{column}" IS NULL)'
            )
        ).scalar()
    ]
    if nullable_columns:
        details = ", ".join(f"{table}.{column}" for table, column in nullable_columns)
        raise RuntimeError(
            "Cannot align schema while NULL values exist in: " + details
        )

    for table, column, column_type in _REQUIRED_COLUMNS:
        op.alter_column(
            table,
            column,
            existing_type=column_type,
            nullable=False,
        )

    op.create_index("ix_audit_logs_user_id", "audit_logs", ["user_id"])
    op.create_index("ix_transactions_tx_hash", "transactions", ["tx_hash"])
    op.create_index("ix_transactions_user_id", "transactions", ["user_id"])
    op.create_index("ix_transactions_wallet_id", "transactions", ["wallet_id"])
    op.create_index(
        "ix_withdrawal_requests_user_id",
        "withdrawal_requests",
        ["user_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_withdrawal_requests_user_id",
        table_name="withdrawal_requests",
    )
    op.drop_index("ix_transactions_wallet_id", table_name="transactions")
    op.drop_index("ix_transactions_user_id", table_name="transactions")
    op.drop_index("ix_transactions_tx_hash", table_name="transactions")
    op.drop_index("ix_audit_logs_user_id", table_name="audit_logs")

    for table, column, column_type in reversed(_REQUIRED_COLUMNS):
        op.alter_column(
            table,
            column,
            existing_type=column_type,
            nullable=True,
        )
