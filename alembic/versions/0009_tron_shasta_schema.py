"""Prepare network and token identity for TRON Shasta.

Revision ID: 0009_tron_shasta_schema
Revises: 0008_miniapp_operation_identity
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0009_tron_shasta_schema"
down_revision = "0008_miniapp_operation_identity"
branch_labels = None
depends_on = None

_NETWORK_FAMILY_BY_KEY = {
    "ethereum": "evm",
    "bsc": "evm",
    "polygon": "evm",
    "arbitrum": "evm",
    "base": "evm",
    "solana": "solana",
    "tron_shasta": "tron",
}


def upgrade() -> None:
    bind = op.get_bind()
    duplicate_contract = bind.execute(
        sa.text(
            "SELECT network_id, contract_address FROM supported_tokens "
            "WHERE contract_address IS NOT NULL "
            "GROUP BY network_id, contract_address HAVING count(*) > 1 LIMIT 1"
        )
    ).first()
    if duplicate_contract:
        raise RuntimeError(
            "Cannot add network-scoped token contract uniqueness while duplicate contracts exist"
        )

    network_keys = set(
        bind.execute(sa.text("SELECT DISTINCT key FROM supported_networks")).scalars()
    )
    unknown_keys = sorted(network_keys - _NETWORK_FAMILY_BY_KEY.keys())
    if unknown_keys:
        raise RuntimeError(
            "Cannot assign network families to unsupported network keys: "
            + ", ".join(unknown_keys)
        )

    op.add_column(
        "supported_networks",
        sa.Column("network_family", sa.String(length=16), nullable=True),
    )
    for key, family in _NETWORK_FAMILY_BY_KEY.items():
        bind.execute(
            sa.text(
                "UPDATE supported_networks SET network_family = :family WHERE key = :key"
            ),
            {"family": family, "key": key},
        )
    op.alter_column(
        "supported_networks",
        "network_family",
        existing_type=sa.String(length=16),
        nullable=False,
    )
    op.alter_column(
        "supported_networks",
        "chain_id",
        existing_type=sa.Integer(),
        nullable=True,
    )
    op.create_check_constraint(
        "ck_supported_network_family",
        "supported_networks",
        "network_family IN ('evm', 'solana', 'tron')",
    )
    op.create_check_constraint(
        "ck_supported_network_identity",
        "supported_networks",
        "(network_family = 'tron' AND key = 'tron_shasta' AND chain_id IS NULL "
        "AND is_testnet AND NOT is_active) OR "
        "(network_family IN ('evm', 'solana') AND key <> 'tron_shasta' "
        "AND chain_id IS NOT NULL)",
    )
    op.create_check_constraint(
        "ck_trc20_contract_required",
        "supported_tokens",
        "CAST(kind AS VARCHAR) <> 'trc20' OR "
        "(contract_address IS NOT NULL AND length(trim(contract_address)) > 0)",
    )
    op.create_index(
        "uq_token_network_contract_address",
        "supported_tokens",
        ["network_id", "contract_address"],
        unique=True,
        postgresql_where=sa.text("contract_address IS NOT NULL"),
    )
    op.execute("ALTER TYPE asset_kind ADD VALUE 'trc20'")


def downgrade() -> None:
    bind = op.get_bind()
    has_tron_network = bind.execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM supported_networks "
            "WHERE network_family = 'tron')"
        )
    ).scalar()
    has_trc20_token = bind.execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM supported_tokens WHERE kind::text = 'trc20')"
        )
    ).scalar()
    if has_tron_network or has_trc20_token:
        raise RuntimeError(
            "Cannot downgrade TRON schema while TRON network or token configuration exists"
        )

    op.drop_index("uq_token_network_contract_address", table_name="supported_tokens")
    op.drop_constraint(
        "ck_trc20_contract_required",
        "supported_tokens",
        type_="check",
    )
    op.drop_constraint(
        "ck_supported_network_identity",
        "supported_networks",
        type_="check",
    )
    op.drop_constraint(
        "ck_supported_network_family",
        "supported_networks",
        type_="check",
    )
    op.alter_column(
        "supported_networks",
        "chain_id",
        existing_type=sa.Integer(),
        nullable=False,
    )
    op.drop_column("supported_networks", "network_family")
    op.execute("ALTER TYPE asset_kind RENAME TO asset_kind_with_trc20")
    op.execute("CREATE TYPE asset_kind AS ENUM ('native', 'erc20')")
    op.execute(
        "ALTER TABLE supported_tokens ALTER COLUMN kind TYPE asset_kind "
        "USING kind::text::asset_kind"
    )
    op.execute("DROP TYPE asset_kind_with_trc20")
