"""Seed inactive BNB Chain and Polygon Mainnet identities."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0066_bsc_polygon_mainnet"
down_revision = "0065_ethereum_mainnet_deposit_guard"
branch_labels = None
depends_on = None

_ETHEREUM_MAINNET_NETWORK_CHECK = """OR NOT (
           network_row.is_testnet
           OR (
               network_row.key = 'ethereum_mainnet'
               AND network_row.network_family = 'evm'
               AND network_row.chain_id = 1
               AND NOT network_row.is_testnet
           )
       )"""

_EVM_MAINNET_NETWORK_CHECK = """OR NOT (
           network_row.is_testnet
           OR (
               network_row.network_family = 'evm'
               AND NOT network_row.is_testnet
               AND (
                   (network_row.key = 'ethereum_mainnet' AND network_row.chain_id = 1)
                   OR (network_row.key = 'bsc_mainnet' AND network_row.chain_id = 56)
                   OR (network_row.key = 'polygon_mainnet' AND network_row.chain_id = 137)
               )
           )
       )"""


def _replace_network_check(old: str, new: str) -> None:
    definition = op.get_bind().execute(
        sa.text(
            "SELECT pg_get_functiondef("
            "'public.guard_testnet_deposit_journal()'::regprocedure)"
        )
    ).scalar_one()
    if definition.count(old) != 1:
        raise RuntimeError(
            "The installed deposit journal guard does not match the expected definition"
        )
    op.execute(definition.replace(old, new, 1))


def upgrade() -> None:
    bind = op.get_bind()
    existing = bind.execute(
        sa.text(
            "SELECT key FROM supported_networks "
            "WHERE key IN ('bsc_mainnet', 'polygon_mainnet')"
        )
    ).scalars().all()
    if existing:
        raise RuntimeError(
            "A BNB Chain or Polygon Mainnet identity already exists; refusing to overwrite it"
        )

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

    network_rows = bind.execute(
        sa.text(
            """
            INSERT INTO supported_networks (
                key, name, network_family, chain_id, is_testnet, native_symbol,
                explorer_url, is_active, confirmations, created_at, updated_at
            )
            VALUES
                ('bsc_mainnet', 'BNB Chain Mainnet', 'evm', 56, FALSE, 'BNB',
                 'https://bscscan.com', FALSE, 0, now(), now()),
                ('polygon_mainnet', 'Polygon Mainnet', 'evm', 137, FALSE, 'POL',
                 'https://polygonscan.com', FALSE, 0, now(), now())
            RETURNING id, key
            """
        )
    ).all()
    network_ids = {row.key: row.id for row in network_rows}
    if set(network_ids) != {"bsc_mainnet", "polygon_mainnet"}:
        raise RuntimeError("Could not provision both EVM Mainnet identities")

    bind.execute(
        sa.text(
            """
            INSERT INTO supported_tokens (
                network_id, symbol, name, kind, contract_address, decimals,
                coingecko_id, is_active, created_at, updated_at
            )
            VALUES
                (:bsc_id, 'BNB', 'BNB', 'native', NULL, 18,
                 'binancecoin', FALSE, now(), now()),
                (:bsc_id, 'USDT', 'Tether USD', 'erc20', NULL, 18,
                 'tether', FALSE, now(), now()),
                (:bsc_id, 'USDC', 'USD Coin', 'erc20', NULL, 18,
                 'usd-coin', FALSE, now(), now()),
                (:polygon_id, 'POL', 'POL', 'native', NULL, 18,
                 'polygon-ecosystem-token', FALSE, now(), now()),
                (:polygon_id, 'USDT', 'Tether USD', 'erc20', NULL, 6,
                 'tether', FALSE, now(), now()),
                (:polygon_id, 'USDC', 'USD Coin', 'erc20', NULL, 6,
                 'usd-coin', FALSE, now(), now())
            """
        ),
        {
            "bsc_id": network_ids["bsc_mainnet"],
            "polygon_id": network_ids["polygon_mainnet"],
        },
    )
    _replace_network_check(
        _ETHEREUM_MAINNET_NETWORK_CHECK,
        _EVM_MAINNET_NETWORK_CHECK,
    )


def downgrade() -> None:
    bind = op.get_bind()
    network_ids = bind.execute(
        sa.text(
            "SELECT id FROM supported_networks "
            "WHERE key IN ('bsc_mainnet', 'polygon_mainnet')"
        )
    ).scalars().all()
    if network_ids:
        references_exist = bind.execute(
            sa.text(
                """
                SELECT EXISTS (
                    SELECT 1 FROM wallet_addresses
                    WHERE network_id IN (
                        SELECT id FROM supported_networks
                        WHERE key IN ('bsc_mainnet', 'polygon_mainnet')
                    )
                    UNION ALL
                    SELECT 1 FROM transactions
                    WHERE network_id IN (
                        SELECT id FROM supported_networks
                        WHERE key IN ('bsc_mainnet', 'polygon_mainnet')
                    )
                    UNION ALL
                    SELECT 1 FROM transfer_quotes
                    WHERE network_id IN (
                        SELECT id FROM supported_networks
                        WHERE key IN ('bsc_mainnet', 'polygon_mainnet')
                    )
                    UNION ALL
                    SELECT 1 FROM financial_accounts
                    WHERE network_id IN (
                        SELECT id FROM supported_networks
                        WHERE key IN ('bsc_mainnet', 'polygon_mainnet')
                    )
                )
                """
            )
        ).scalar_one()
        if references_exist:
            raise RuntimeError(
                "Cannot remove BNB Chain or Polygon Mainnet with financial history"
            )

    _replace_network_check(
        _EVM_MAINNET_NETWORK_CHECK,
        _ETHEREUM_MAINNET_NETWORK_CHECK,
    )
    op.drop_constraint(
        "ck_ethereum_withdrawal_execution_chain",
        "ethereum_withdrawal_executions",
        type_="check",
    )
    op.create_check_constraint(
        "ck_ethereum_withdrawal_execution_chain",
        "ethereum_withdrawal_executions",
        "chain_id = 1",
    )
    if network_ids:
        bind.execute(
            sa.text(
                "DELETE FROM supported_tokens WHERE network_id IN "
                "(SELECT id FROM supported_networks "
                "WHERE key IN ('bsc_mainnet', 'polygon_mainnet'))"
            )
        )
        bind.execute(
            sa.text(
                "DELETE FROM supported_networks "
                "WHERE key IN ('bsc_mainnet', 'polygon_mainnet')"
            )
        )
