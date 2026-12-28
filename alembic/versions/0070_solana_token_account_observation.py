"""Persist ownership-verified Solana token-account observations."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0070_solana_token_account_observation"
down_revision = "0069_solana_spl_assets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "deposits",
        sa.Column("token_account_address", sa.String(length=64), nullable=True),
    )
    op.create_table(
        "solana_token_account_observations",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("network_id", sa.Integer(), nullable=False),
        sa.Column("token_id", sa.Integer(), nullable=False),
        sa.Column("wallet_address_id", sa.Integer(), nullable=False),
        sa.Column("token_account_address", sa.String(length=64), nullable=False),
        sa.Column("owner_address", sa.String(length=64), nullable=False),
        sa.Column("mint_address", sa.String(length=64), nullable=False),
        sa.Column("token_program_id", sa.String(length=64), nullable=False),
        sa.Column("first_observed_slot", sa.BigInteger(), nullable=False),
        sa.Column("last_observed_slot", sa.BigInteger(), nullable=False),
        sa.Column("closed_slot", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "length(trim(token_account_address)) BETWEEN 1 AND 64",
            name="ck_solana_token_observation_account_address",
        ),
        sa.CheckConstraint(
            "length(trim(owner_address)) BETWEEN 1 AND 64",
            name="ck_solana_token_observation_owner_address",
        ),
        sa.CheckConstraint(
            "length(trim(mint_address)) BETWEEN 1 AND 64",
            name="ck_solana_token_observation_mint_address",
        ),
        sa.CheckConstraint(
            "length(trim(token_program_id)) BETWEEN 1 AND 64",
            name="ck_solana_token_observation_program_id",
        ),
        sa.CheckConstraint(
            "first_observed_slot >= 0 AND last_observed_slot >= first_observed_slot",
            name="ck_solana_token_observation_slots",
        ),
        sa.CheckConstraint(
            "closed_slot IS NULL OR closed_slot >= first_observed_slot",
            name="ck_solana_token_observation_closed_slot",
        ),
        sa.ForeignKeyConstraint(
            ["token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_solana_token_observation_asset_network",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["wallet_address_id", "network_id"],
            ["wallet_addresses.id", "wallet_addresses.network_id"],
            name="fk_solana_token_observation_wallet_network",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "network_id",
            "token_account_address",
            name="uq_solana_token_observation_network_account",
        ),
    )
    op.create_index(
        "ix_solana_token_observation_wallet_asset",
        "solana_token_account_observations",
        ["wallet_address_id", "token_id", "closed_slot"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_solana_token_observation_wallet_asset",
        table_name="solana_token_account_observations",
    )
    op.drop_table("solana_token_account_observations")
    op.drop_column("deposits", "token_account_address")
