"""Track safe deposit scan bootstrap state for wallet addresses."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0059_wallet_scan_bootstrap"
down_revision = "0058_solana_deposit_guard"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "wallet_addresses",
        sa.Column(
            "deposit_scan_state",
            sa.String(length=24),
            server_default="legacy",
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "ck_wallet_address_deposit_scan_state",
        "wallet_addresses",
        "deposit_scan_state IN "
        "('legacy', 'pending_bootstrap', 'bootstrapping', 'active', 'backfill_required')",
    )


def downgrade() -> None:
    has_initialized_addresses = op.get_bind().execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM wallet_addresses "
            "WHERE deposit_scan_state <> 'legacy')"
        )
    ).scalar_one()
    if has_initialized_addresses:
        raise RuntimeError(
            "Cannot remove wallet address scan state while it is in use"
        )
    op.drop_constraint(
        "ck_wallet_address_deposit_scan_state",
        "wallet_addresses",
        type_="check",
    )
    op.drop_column("wallet_addresses", "deposit_scan_state")
