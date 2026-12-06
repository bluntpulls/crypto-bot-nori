"""Database integrity constraints for multi-wallet selection and ledger idempotency.

Revision ID: 0006_wallet_integrity
Revises: 0005_multi_wallet_core
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006_wallet_integrity"
down_revision = "0005_multi_wallet_core"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_check_constraint(
        "ck_wallet_status",
        "wallets",
        "status IN ('active', 'archived')",
    )
    op.create_check_constraint(
        "ck_wallet_type",
        "wallets",
        "wallet_type IN ('custodial', 'watch_only')",
    )
    op.create_check_constraint(
        "ck_wallet_selected_active",
        "wallets",
        "NOT (is_selected AND (NOT is_active OR status != 'active'))",
    )

    op.execute("DROP INDEX IF EXISTS uq_one_selected_wallet_per_user")
    op.execute(
        """
        CREATE UNIQUE INDEX uq_one_selected_active_wallet_per_user
        ON wallets (user_id)
        WHERE is_selected = TRUE
          AND is_active = TRUE
          AND status = 'active'
        """
    )

    op.create_unique_constraint(
        "uq_ledger_entry_operation",
        "ledger_entries",
        ["user_id", "ref", "kind"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_ledger_entry_operation",
        "ledger_entries",
        type_="unique",
    )
    op.execute("DROP INDEX IF EXISTS uq_one_selected_active_wallet_per_user")
    op.create_index(
        "uq_one_selected_wallet_per_user",
        "wallets",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("is_selected = TRUE"),
    )
    op.drop_constraint("ck_wallet_selected_active", "wallets", type_="check")
    op.drop_constraint("ck_wallet_type", "wallets", type_="check")
    op.drop_constraint("ck_wallet_status", "wallets", type_="check")
