"""Allow validated Solana testnet deposits through the journal guard."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0058_solana_deposit_guard"
down_revision = "0057_testnet_deposit_guard"
branch_labels = None
depends_on = None

_PREVIOUS_FAMILY_CHECK = "network_family NOT IN ('evm', 'tron')"
_SOLANA_FAMILY_CHECK = "network_family NOT IN ('evm', 'tron', 'solana')"


def _replace_family_check(old: str, new: str) -> None:
    definition = op.get_bind().execute(
        sa.text(
            "SELECT pg_get_functiondef("
            "'public.guard_testnet_deposit_journal()'::regprocedure)"
        )
    ).scalar_one()
    if definition.count(old) != 1:
        raise RuntimeError(
            "The installed testnet deposit guard does not match the expected definition"
        )
    op.execute(definition.replace(old, new, 1))


def upgrade() -> None:
    _replace_family_check(_PREVIOUS_FAMILY_CHECK, _SOLANA_FAMILY_CHECK)


def downgrade() -> None:
    has_solana_deposits = op.get_bind().execute(
        sa.text(
            "SELECT EXISTS ("
            "SELECT 1 FROM deposits "
            "JOIN transactions ON transactions.id = deposits.transaction_id "
            "JOIN supported_networks "
            "ON supported_networks.id = transactions.network_id "
            "WHERE supported_networks.network_family = 'solana' "
            "AND supported_networks.is_testnet"
            ")"
        )
    ).scalar_one()
    if has_solana_deposits:
        raise RuntimeError("Cannot remove the Solana testnet deposit guard while deposits exist")
    _replace_family_check(_SOLANA_FAMILY_CHECK, _PREVIOUS_FAMILY_CHECK)
