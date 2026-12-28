"""Additive multi-wallet metadata and selection support.

Revision ID: 0005_multi_wallet_core
Revises: 0004_withdrawal_usd
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005_multi_wallet_core"
down_revision = "0004_withdrawal_usd"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "wallets",
        sa.Column("status", sa.String(length=16), nullable=False, server_default="active"),
    )
    op.add_column(
        "wallets",
        sa.Column("wallet_type", sa.String(length=16), nullable=False, server_default="custodial"),
    )
    op.add_column(
        "wallets",
        sa.Column("is_selected", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "wallets",
        sa.Column("creation_idempotency_key", sa.String(length=128), nullable=True),
    )

    op.execute(
        """
        UPDATE wallets
        SET is_selected = CASE
            WHEN id = (
                SELECT first.id
                FROM wallets AS first
                WHERE first.user_id = wallets.user_id
                  AND first.is_active = TRUE
                  AND first.status = 'active'
                ORDER BY first.id ASC
                LIMIT 1
            ) THEN TRUE
            ELSE FALSE
        END
        """
    )
    op.execute(
        """
        UPDATE wallets
        SET wallet_type = CASE
            WHEN mode = 'custodial' THEN 'custodial'
            ELSE 'watch_only'
        END
        """
    )
    op.create_unique_constraint(
        "uq_wallet_creation_idempotency",
        "wallets",
        ["creation_idempotency_key"],
    )
    op.create_index(
        "ix_wallets_user_status",
        "wallets",
        ["user_id", "status", "is_active"],
    )
    op.execute(
        """
        CREATE UNIQUE INDEX uq_one_selected_wallet_per_user
        ON wallets (user_id)
        WHERE is_selected = TRUE
        """
    )

    op.alter_column("wallets", "status", server_default=None)
    op.alter_column("wallets", "wallet_type", server_default=None)
    op.alter_column("wallets", "is_selected", server_default=None)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_one_selected_wallet_per_user")
    op.drop_index("ix_wallets_user_status", table_name="wallets")
    op.drop_constraint(
        "uq_wallet_creation_idempotency",
        "wallets",
        type_="unique",
    )
    op.drop_column("wallets", "creation_idempotency_key")
    op.drop_column("wallets", "is_selected")
    op.drop_column("wallets", "wallet_type")
    op.drop_column("wallets", "status")
