"""Persist TRON transaction expiration for uncertain-broadcast reconciliation."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0012_tron_transaction_expiration"
down_revision = "0011_activate_tron_shasta"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "transactions",
        sa.Column("tx_expiration_ms", sa.BigInteger(), nullable=True),
    )


def downgrade() -> None:
    connection = op.get_bind()
    unresolved = connection.execute(
        sa.text(
            """
            SELECT EXISTS (
                SELECT 1
                FROM transactions AS tx
                JOIN supported_networks AS network ON network.id = tx.network_id
                WHERE network.network_family = 'tron'
                  AND tx.tx_expiration_ms IS NOT NULL
                  AND tx.status IN ('pending', 'confirming')
            )
            """
        )
    ).scalar()
    if unresolved:
        raise RuntimeError(
            "Cannot drop TRON transaction expiration while withdrawals are unresolved"
        )
    op.drop_column("transactions", "tx_expiration_ms")
