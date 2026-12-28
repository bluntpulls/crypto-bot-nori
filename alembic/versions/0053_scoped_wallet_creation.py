"""Scope newly created wallets to one supported asset and network."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0053_scoped_wallet_creation"
down_revision = "0052_fee_payout_policy_alignment"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "wallets",
        sa.Column("network_id", sa.Integer(), nullable=True),
    )
    op.add_column(
        "wallets",
        sa.Column("asset_token_id", sa.Integer(), nullable=True),
    )
    op.create_check_constraint(
        "ck_wallet_asset_network_pair",
        "wallets",
        "(network_id IS NULL AND asset_token_id IS NULL) OR "
        "(network_id IS NOT NULL AND asset_token_id IS NOT NULL)",
    )
    op.create_foreign_key(
        "fk_wallet_asset_network",
        "wallets",
        "supported_tokens",
        ["asset_token_id", "network_id"],
        ["id", "network_id"],
        ondelete="RESTRICT",
    )
    op.create_index(
        "ix_wallets_user_network_asset",
        "wallets",
        ["user_id", "network_id", "asset_token_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_wallets_user_network_asset", table_name="wallets")
    op.drop_constraint("fk_wallet_asset_network", "wallets", type_="foreignkey")
    op.drop_constraint("ck_wallet_asset_network_pair", "wallets", type_="check")
    op.drop_column("wallets", "asset_token_id")
    op.drop_column("wallets", "network_id")
