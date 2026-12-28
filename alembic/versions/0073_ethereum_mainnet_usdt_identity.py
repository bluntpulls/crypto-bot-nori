"""Seed the verified, inactive Ethereum Mainnet USDT identity."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0073_ethereum_mainnet_usdt_identity"
down_revision = "0072_testnet_trc20_deposit_guard"
branch_labels = None
depends_on = None

_ETHEREUM_MAINNET_USDT_CONTRACT = "0xdac17f958d2ee523a2206206994597c13d831ec7"


def upgrade() -> None:
    bind = op.get_bind()
    row = bind.execute(
        sa.text(
            """
            SELECT n.is_active AS network_active, n.network_family, n.chain_id,
                   n.is_testnet, t.is_active AS token_active, t.kind,
                   t.contract_address, t.decimals
            FROM supported_networks AS n
            JOIN supported_tokens AS t ON t.network_id = n.id
            WHERE n.key = 'ethereum_mainnet' AND t.symbol = 'USDT'
            """
        )
    ).mappings().one_or_none()
    if row is None:
        raise RuntimeError("Ethereum Mainnet USDT identity is missing")
    if (
        row["network_family"] != "evm"
        or row["chain_id"] != 1
        or row["is_testnet"]
        or row["kind"] != "erc20"
        or row["decimals"] != 6
        or row["contract_address"] not in (None, _ETHEREUM_MAINNET_USDT_CONTRACT)
    ):
        raise RuntimeError(
            "Ethereum Mainnet USDT identity is unexpected or active; refusing to overwrite"
        )
    if row["contract_address"] == _ETHEREUM_MAINNET_USDT_CONTRACT:
        return
    if row["network_active"] or row["token_active"]:
        raise RuntimeError(
            "Cannot seed Ethereum Mainnet USDT identity on an active route"
        )
    bind.execute(
        sa.text(
            """
            UPDATE supported_tokens
            SET contract_address = :contract_address, updated_at = now()
            WHERE network_id = (
                SELECT id FROM supported_networks WHERE key = 'ethereum_mainnet'
            ) AND symbol = 'USDT'
            """
        ),
        {"contract_address": _ETHEREUM_MAINNET_USDT_CONTRACT},
    )


def downgrade() -> None:
    bind = op.get_bind()
    row = bind.execute(
        sa.text(
            """
            SELECT n.is_active AS network_active, t.is_active AS token_active,
                   t.contract_address
            FROM supported_networks AS n
            JOIN supported_tokens AS t ON t.network_id = n.id
            WHERE n.key = 'ethereum_mainnet' AND t.symbol = 'USDT'
            """
        )
    ).mappings().one_or_none()
    if row is None:
        return
    if row["contract_address"] is None:
        return
    if (
        row["network_active"]
        or row["token_active"]
        or row["contract_address"] != _ETHEREUM_MAINNET_USDT_CONTRACT
    ):
        raise RuntimeError(
            "Cannot remove Ethereum Mainnet USDT identity after activation or modification"
        )
    bind.execute(
        sa.text(
            """
            UPDATE supported_tokens
            SET contract_address = NULL, updated_at = now()
            WHERE network_id = (
                SELECT id FROM supported_networks WHERE key = 'ethereum_mainnet'
            ) AND symbol = 'USDT'
            """
        )
    )
