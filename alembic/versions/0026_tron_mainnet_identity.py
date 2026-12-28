"""Register an inactive TRON Mainnet USDT identity.

Revision ID: 0026_tron_mainnet_identity
Revises: 0025_trusted_bingx_dest_approval
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0026_tron_mainnet_identity"
down_revision = "0025_trusted_bingx_dest_approval"
branch_labels = None
depends_on = None

_NETWORK_IDENTITY = (
    "(network_family = 'tron' AND key = 'tron_shasta' AND chain_id IS NULL "
    "AND is_testnet) OR "
    "(network_family = 'tron' AND key = 'tron_mainnet' AND chain_id IS NULL "
    "AND NOT is_testnet) OR "
    "(network_family IN ('evm', 'solana') "
    "AND key NOT IN ('tron_shasta', 'tron_mainnet') AND chain_id IS NOT NULL)"
)
_PREVIOUS_NETWORK_IDENTITY = (
    "(network_family = 'tron' AND key = 'tron_shasta' AND chain_id IS NULL "
    "AND is_testnet) OR "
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
        _NETWORK_IDENTITY,
    )
    op.execute(
        sa.text(
            """
            INSERT INTO supported_networks
                (key, name, network_family, chain_id, is_testnet, native_symbol,
                 explorer_url, is_active, confirmations)
            VALUES
                ('tron_mainnet', 'TRON Mainnet', 'tron', NULL, FALSE, 'TRX',
                 'https://tronscan.org', FALSE, 0)
            """
        )
    )
    op.execute(
        sa.text(
            """
            INSERT INTO supported_tokens
                (network_id, symbol, name, kind, contract_address, decimals, is_active)
            SELECT network.id, 'USDT', 'Tether USD', 'trc20',
                   'TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t', 6, FALSE
            FROM supported_networks AS network
            WHERE network.key = 'tron_mainnet'
            """
        )
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            """
            DELETE FROM supported_tokens
            WHERE network_id = (
                SELECT id FROM supported_networks WHERE key = 'tron_mainnet'
            )
            """
        )
    )
    op.execute(
        sa.text("DELETE FROM supported_networks WHERE key = 'tron_mainnet'")
    )
    op.drop_constraint(
        "ck_supported_network_identity",
        "supported_networks",
        type_="check",
    )
    op.create_check_constraint(
        "ck_supported_network_identity",
        "supported_networks",
        _PREVIOUS_NETWORK_IDENTITY,
    )
