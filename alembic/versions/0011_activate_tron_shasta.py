"""Activate native TRX withdrawals on Shasta without enabling deposits."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0011_activate_tron_shasta"
down_revision = "0010_tron_wallet_key"
branch_labels = None
depends_on = None

_ACTIVE_IDENTITY = (
    "(network_family = 'tron' AND key = 'tron_shasta' AND chain_id IS NULL "
    "AND is_testnet) OR "
    "(network_family IN ('evm', 'solana') AND key <> 'tron_shasta' "
    "AND chain_id IS NOT NULL)"
)
_INACTIVE_IDENTITY = (
    "(network_family = 'tron' AND key = 'tron_shasta' AND chain_id IS NULL "
    "AND is_testnet AND NOT is_active) OR "
    "(network_family IN ('evm', 'solana') AND key <> 'tron_shasta' "
    "AND chain_id IS NOT NULL)"
)


def upgrade() -> None:
    op.drop_constraint(
        "ck_supported_network_identity",
        "supported_networks",
        type_="check",
    )
    op.create_check_constraint(
        "ck_supported_network_identity",
        "supported_networks",
        _ACTIVE_IDENTITY,
    )
    op.execute(
        sa.text(
            "UPDATE supported_networks SET is_active = TRUE "
            "WHERE key = 'tron_shasta' AND network_family = 'tron' AND is_testnet"
        )
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            "UPDATE supported_networks SET is_active = FALSE "
            "WHERE key = 'tron_shasta' AND network_family = 'tron'"
        )
    )
    op.drop_constraint(
        "ck_supported_network_identity",
        "supported_networks",
        type_="check",
    )
    op.create_check_constraint(
        "ck_supported_network_identity",
        "supported_networks",
        _INACTIVE_IDENTITY,
    )
