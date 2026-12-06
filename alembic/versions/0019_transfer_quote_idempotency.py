"""Bind quote creation retries to the original user request.

Revision ID: 0019_transfer_quote_idempotency
Revises: 0018_fee_accrual
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0019_transfer_quote_idempotency"
down_revision = "0018_fee_accrual"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "transfer_quotes",
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
    )
    op.create_index(
        "uq_transfer_quote_user_idempotency",
        "transfer_quotes",
        ["user_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    has_idempotency_keys = bind.execute(
        sa.text(
            """
            SELECT EXISTS (
                SELECT 1 FROM transfer_quotes
                WHERE idempotency_key IS NOT NULL
            )
            """
        )
    ).scalar()
    if has_idempotency_keys:
        raise RuntimeError(
            "Cannot downgrade transfer quote idempotency while retry keys exist"
        )

    op.drop_index(
        "uq_transfer_quote_user_idempotency",
        table_name="transfer_quotes",
    )
    op.drop_column("transfer_quotes", "idempotency_key")
