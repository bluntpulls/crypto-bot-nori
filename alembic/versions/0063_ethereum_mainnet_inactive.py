"""Seed inactive Ethereum Mainnet network and asset identities."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0063_ethereum_mainnet"
down_revision = "0062_check_reviewed_claims"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    existing = bind.execute(
        sa.text(
            "SELECT id FROM supported_networks WHERE key = 'ethereum_mainnet'"
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise RuntimeError(
            "Ethereum Mainnet network already exists; refusing to overwrite its identity"
        )
    network_id = bind.execute(
        sa.text(
            """
            INSERT INTO supported_networks (
                key, name, network_family, chain_id, is_testnet, native_symbol,
                explorer_url, is_active, confirmations, created_at, updated_at
            )
            VALUES (
                'ethereum_mainnet', 'Ethereum Mainnet', 'evm', 1, FALSE, 'ETH',
                'https://etherscan.io', FALSE, 0, now(), now()
            )
            RETURNING id
            """
        )
    ).scalar_one()
    bind.execute(
        sa.text(
            """
            INSERT INTO supported_tokens (
                network_id, symbol, name, kind, contract_address, decimals,
                coingecko_id, is_active, created_at, updated_at
            )
            VALUES
                (:network_id, 'ETH', 'Ethereum', 'native', NULL, 18,
                 'ethereum', FALSE, now(), now()),
                (:network_id, 'USDT', 'Tether USD', 'erc20', NULL, 6,
                 'tether', FALSE, now(), now()),
                (:network_id, 'USDC', 'USD Coin', 'erc20', NULL, 6,
                 'usd-coin', FALSE, now(), now())
            """
        ),
        {"network_id": network_id},
    )


def downgrade() -> None:
    bind = op.get_bind()
    network_id = bind.execute(
        sa.text(
            "SELECT id FROM supported_networks WHERE key = 'ethereum_mainnet'"
        )
    ).scalar_one_or_none()
    if network_id is None:
        return
    has_wallet_addresses = bind.execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM wallet_addresses WHERE network_id = :id)"
        ),
        {"id": network_id},
    ).scalar_one()
    has_transactions = bind.execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM transactions WHERE network_id = :id)"
        ),
        {"id": network_id},
    ).scalar_one()
    if has_wallet_addresses or has_transactions:
        raise RuntimeError(
            "Cannot remove Ethereum Mainnet while wallet or transaction history exists"
        )
    bind.execute(
        sa.text("DELETE FROM supported_tokens WHERE network_id = :id"),
        {"id": network_id},
    )
    bind.execute(
        sa.text("DELETE FROM supported_networks WHERE id = :id"),
        {"id": network_id},
    )
