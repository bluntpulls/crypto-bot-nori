"""Add Arbitrum One and Base Mainnet identities and deposit guards."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0081_mainnet_wallet_networks"
down_revision = "0080_ledger_status_nonce_lock"
branch_labels = None
depends_on = None

_OLD = (
    "                   OR (network_row.key = 'polygon_mainnet' "
    "AND network_row.chain_id = 137)"
)
_NEW = """                   OR (network_row.key = 'polygon_mainnet' AND network_row.chain_id = 137)
                   OR (network_row.key = 'arbitrum_mainnet' AND network_row.chain_id = 42161)
                   OR (network_row.key = 'base_mainnet' AND network_row.chain_id = 8453)"""


def upgrade() -> None:
    bind = op.get_bind()
    definition = bind.execute(
        sa.text(
            "SELECT pg_get_functiondef('public.guard_testnet_deposit_journal()'::regprocedure)"
        )
    ).scalar_one()
    if definition.count(_OLD) < 1:
        raise RuntimeError("Deposit journal guard is missing the expected Mainnet network list")
    op.execute(definition.replace(_OLD, _NEW))

    op.drop_constraint(
        "ck_ethereum_withdrawal_execution_chain",
        "ethereum_withdrawal_executions",
        type_="check",
    )
    op.create_check_constraint(
        "ck_ethereum_withdrawal_execution_chain",
        "ethereum_withdrawal_executions",
        "chain_id IN (1, 56, 137, 42161, 8453)",
    )

    existing = bind.execute(
        sa.text(
            "SELECT key FROM supported_networks "
            "WHERE key IN ('arbitrum_mainnet', 'base_mainnet')"
        )
    ).scalars().all()
    if existing:
        raise RuntimeError("Arbitrum or Base Mainnet identity already exists")

    rows = bind.execute(
        sa.text(
            """
            INSERT INTO supported_networks (
                key, name, network_family, chain_id, is_testnet, native_symbol,
                explorer_url, is_active, confirmations, created_at, updated_at
            )
            VALUES
                ('arbitrum_mainnet', 'Arbitrum One', 'evm', 42161, FALSE, 'ETH',
                 'https://arbiscan.io', FALSE, 0, now(), now()),
                ('base_mainnet', 'Base', 'evm', 8453, FALSE, 'ETH',
                 'https://basescan.org', FALSE, 0, now(), now())
            RETURNING id, key
            """
        )
    ).all()
    ids = {row.key: row.id for row in rows}
    bind.execute(
        sa.text(
            """
            INSERT INTO supported_tokens (
                network_id, symbol, name, kind, contract_address, decimals,
                coingecko_id, is_active, created_at, updated_at
            )
            VALUES
                (:arbitrum_id, 'ETH', 'Ethereum', 'native', NULL, 18,
                 'ethereum', FALSE, now(), now()),
                (:arbitrum_id, 'USDT', 'Tether USD', 'erc20',
                 '0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9', 6,
                 'tether', FALSE, now(), now()),
                (:arbitrum_id, 'USDC', 'USD Coin', 'erc20',
                 '0xaf88d065e77c8cC2239327C5EDb3A432268e5831', 6,
                 'usd-coin', FALSE, now(), now()),
                (:base_id, 'ETH', 'Ethereum', 'native', NULL, 18,
                 'ethereum', FALSE, now(), now()),
                (:base_id, 'USDC', 'USD Coin', 'erc20',
                 '0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913', 6,
                 'usd-coin', FALSE, now(), now())
            """
        ),
        {"arbitrum_id": ids["arbitrum_mainnet"], "base_id": ids["base_mainnet"]},
    )


def downgrade() -> None:
    bind = op.get_bind()
    definition = bind.execute(
        sa.text(
            "SELECT pg_get_functiondef('public.guard_testnet_deposit_journal()'::regprocedure)"
        )
    ).scalar_one()
    op.execute(definition.replace(_NEW, _OLD))
    op.drop_constraint(
        "ck_ethereum_withdrawal_execution_chain",
        "ethereum_withdrawal_executions",
        type_="check",
    )
    op.create_check_constraint(
        "ck_ethereum_withdrawal_execution_chain",
        "ethereum_withdrawal_executions",
        "chain_id IN (1, 56, 137)",
    )
    bind.execute(
        sa.text(
            "DELETE FROM supported_tokens WHERE network_id IN ("
            "SELECT id FROM supported_networks "
            "WHERE key IN ('arbitrum_mainnet', 'base_mainnet'))"
        )
    )
    bind.execute(
        sa.text(
            "DELETE FROM supported_networks "
            "WHERE key IN ('arbitrum_mainnet', 'base_mainnet')"
        )
    )
