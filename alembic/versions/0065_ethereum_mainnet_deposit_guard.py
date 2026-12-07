"""Allow validated Ethereum Mainnet deposits through the journal guard."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0065_ethereum_mainnet_deposit_guard"
down_revision = "0064_ethereum_withdrawal_recovery"
branch_labels = None
depends_on = None

_PREVIOUS_NETWORK_CHECK = "OR NOT network_row.is_testnet"
_ETHEREUM_MAINNET_NETWORK_CHECK = """OR NOT (
           network_row.is_testnet
           OR (
               network_row.key = 'ethereum_mainnet'
               AND network_row.network_family = 'evm'
               AND network_row.chain_id = 1
               AND NOT network_row.is_testnet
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
    _replace_network_check(
        _PREVIOUS_NETWORK_CHECK,
        _ETHEREUM_MAINNET_NETWORK_CHECK,
    )


def downgrade() -> None:
    has_mainnet_deposit_journals = op.get_bind().execute(
        sa.text(
            "SELECT EXISTS ("
            "SELECT 1 FROM financial_journals AS journals "
            "JOIN deposits ON deposits.id = journals.deposit_id "
            "JOIN transactions ON transactions.id = deposits.transaction_id "
            "JOIN supported_networks "
            "ON supported_networks.id = transactions.network_id "
            "WHERE journals.status = 'posted' "
            "AND journals.journal_type IN ('deposit', 'deposit_reversal') "
            "AND supported_networks.key = 'ethereum_mainnet' "
            "AND supported_networks.chain_id = 1 "
            "AND NOT supported_networks.is_testnet"
            ")"
        )
    ).scalar_one()
    if has_mainnet_deposit_journals:
        raise RuntimeError(
            "Cannot restore the testnet-only deposit guard while Mainnet deposit journals exist"
        )
    _replace_network_check(
        _ETHEREUM_MAINNET_NETWORK_CHECK,
        _PREVIOUS_NETWORK_CHECK,
    )
