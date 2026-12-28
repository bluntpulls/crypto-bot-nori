"""Add testnet deposit accounting identity and event indexing."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0056_testnet_deposit_ledger"
down_revision = "0055_bind_quote_wallet"
branch_labels = None
depends_on = None


_JOURNAL_REFERENCE_CHECK = (
    "(journal_type = 'settlement' AND operation_id IS NULL "
    "AND settlement_id IS NOT NULL AND deposit_observation_id IS NULL "
    "AND deposit_id IS NULL) OR "
    "(journal_type IN ('deposit', 'deposit_reversal') "
    "AND operation_id IS NULL AND settlement_id IS NULL "
    "AND ((deposit_observation_id IS NOT NULL AND deposit_id IS NULL) OR "
    "(deposit_observation_id IS NULL AND deposit_id IS NOT NULL))) OR "
    "(journal_type IN ('treasury_payout_source', 'treasury_payout_dest', "
    "'treasury_payout_asset', 'treasury_network_fee') "
    "AND operation_id IS NULL AND settlement_id IS NULL "
    "AND deposit_observation_id IS NULL AND deposit_id IS NULL "
    "AND treasury_payout_execution_id IS NOT NULL "
    "AND treasury_payout_leg IS NOT NULL "
    "AND treasury_payout_network_id IS NOT NULL "
    "AND treasury_payout_asset_token_id IS NOT NULL "
    "AND treasury_liquidity_event_id IS NULL "
    "AND ((journal_type = 'treasury_payout_source' "
    "AND treasury_payout_leg = 'source' "
    "AND treasury_payout_bridge_rate = 1) OR "
    "(journal_type = 'treasury_payout_dest' "
    "AND treasury_payout_leg = 'destination' "
    "AND treasury_payout_bridge_rate = 1) OR "
    "(journal_type = 'treasury_payout_asset' "
    "AND treasury_payout_leg = 'asset' "
    "AND treasury_payout_bridge_rate IS NULL) OR "
    "(journal_type = 'treasury_network_fee' "
    "AND treasury_payout_leg = 'network_fee' "
    "AND treasury_payout_bridge_rate IS NULL))) OR "
    "(journal_type = 'treasury_liquidity_funding' "
    "AND operation_id IS NULL AND settlement_id IS NULL "
    "AND deposit_observation_id IS NULL AND deposit_id IS NULL "
    "AND treasury_payout_execution_id IS NULL "
    "AND treasury_liquidity_event_id IS NOT NULL) OR "
    "(journal_type NOT IN ('settlement', 'deposit', 'deposit_reversal', "
    "'treasury_payout_source', 'treasury_payout_dest', 'treasury_payout_asset', "
    "'treasury_network_fee', 'treasury_liquidity_funding') "
    "AND journal_type NOT IN ('treasury_payout_source', "
    "'treasury_payout_dest', 'treasury_payout_asset', "
    "'treasury_network_fee') "
    "AND operation_id IS NOT NULL AND settlement_id IS NULL "
    "AND deposit_observation_id IS NULL AND deposit_id IS NULL "
    "AND treasury_payout_execution_id IS NULL "
    "AND treasury_payout_leg IS NULL AND treasury_payout_network_id IS NULL "
    "AND treasury_payout_asset_token_id IS NULL "
    "AND treasury_payout_bridge_rate IS NULL "
    "AND treasury_liquidity_event_id IS NULL)"
)

def upgrade() -> None:
    op.add_column(
        "transactions",
        sa.Column("block_hash", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "transactions",
        sa.Column(
            "event_index",
            sa.Integer(),
            server_default="-1",
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "ck_transactions_event_index",
        "transactions",
        "event_index >= -1",
    )
    op.create_check_constraint(
        "ck_transactions_block_hash",
        "transactions",
        "block_hash IS NULL OR block_hash ~ '^[0-9a-fA-F]{64}$'",
    )
    op.drop_constraint("uq_network_tx_hash", "transactions", type_="unique")
    op.create_unique_constraint(
        "uq_network_tx_hash",
        "transactions",
        ["network_id", "tx_hash", "event_index", "block_hash"],
    )

    op.add_column(
        "deposits",
        sa.Column("contract_address", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "deposits",
        sa.Column(
            "ledger_state",
            sa.String(length=24),
            server_default="pending",
            nullable=False,
        ),
    )
    op.add_column(
        "deposits",
        sa.Column("credited_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "deposits",
        sa.Column("reversed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "deposits",
        sa.Column("credit_error_code", sa.String(length=64), nullable=True),
    )
    op.create_check_constraint(
        "ck_deposits_ledger_state",
        "deposits",
        "ledger_state IN ('pending', 'credited', 'reversed', 'reorged', "
        "'review_required')",
    )
    op.create_index(
        "ix_deposits_pending_ledger",
        "deposits",
        ["ledger_state", "detected_at"],
        postgresql_where=sa.text("ledger_state = 'pending'"),
    )

    op.add_column(
        "financial_journals",
        sa.Column("deposit_id", sa.Integer(), nullable=True),
    )
    op.create_foreign_key(
        "fk_financial_journal_deposit",
        "financial_journals",
        "deposits",
        ["deposit_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index(
        "uq_financial_journal_deposit_id_type",
        "financial_journals",
        ["deposit_id", "journal_type"],
        unique=True,
        postgresql_where=sa.text("deposit_id IS NOT NULL"),
    )
    op.drop_constraint(
        "ck_financial_journal_reference",
        "financial_journals",
        type_="check",
    )
    op.create_check_constraint(
        "ck_financial_journal_reference",
        "financial_journals",
        _JOURNAL_REFERENCE_CHECK,
    )

def downgrade() -> None:
    bind = op.get_bind()
    has_new_data = bind.execute(
        sa.text(
            "SELECT "
            "EXISTS (SELECT 1 FROM transactions "
            "WHERE event_index <> -1 OR block_hash IS NOT NULL) "
            "OR EXISTS (SELECT 1 FROM deposits) "
            "OR EXISTS (SELECT 1 FROM financial_journals WHERE deposit_id IS NOT NULL)"
        )
    ).scalar_one()
    if has_new_data:
        raise RuntimeError("Cannot downgrade while testnet deposit evidence exists")

    op.drop_constraint(
        "ck_financial_journal_reference",
        "financial_journals",
        type_="check",
    )
    op.create_check_constraint(
        "ck_financial_journal_reference",
        "financial_journals",
        "(journal_type = 'settlement' AND operation_id IS NULL "
        "AND settlement_id IS NOT NULL AND deposit_observation_id IS NULL "
        "AND treasury_payout_execution_id IS NULL "
        "AND treasury_liquidity_event_id IS NULL) OR "
        "(journal_type IN ('deposit', 'deposit_reversal') "
        "AND operation_id IS NULL AND settlement_id IS NULL "
        "AND deposit_observation_id IS NOT NULL "
        "AND treasury_payout_execution_id IS NULL "
        "AND treasury_liquidity_event_id IS NULL) OR "
        "(journal_type IN ('treasury_payout_source', 'treasury_payout_dest', "
        "'treasury_payout_asset', 'treasury_network_fee') "
        "AND operation_id IS NULL AND settlement_id IS NULL "
        "AND deposit_observation_id IS NULL "
        "AND treasury_payout_execution_id IS NOT NULL "
        "AND treasury_liquidity_event_id IS NULL) OR "
        "(journal_type = 'treasury_liquidity_funding' "
        "AND operation_id IS NULL AND settlement_id IS NULL "
        "AND deposit_observation_id IS NULL "
        "AND treasury_payout_execution_id IS NULL "
        "AND treasury_liquidity_event_id IS NOT NULL) OR "
        "(journal_type NOT IN ('settlement', 'deposit', 'deposit_reversal', "
        "'treasury_payout_source', 'treasury_payout_dest', 'treasury_payout_asset', "
        "'treasury_network_fee', 'treasury_liquidity_funding') "
        "AND operation_id IS NOT NULL AND settlement_id IS NULL "
        "AND deposit_observation_id IS NULL "
        "AND treasury_payout_execution_id IS NULL "
        "AND treasury_payout_leg IS NULL AND treasury_payout_network_id IS NULL "
        "AND treasury_payout_asset_token_id IS NULL "
        "AND treasury_payout_bridge_rate IS NULL "
        "AND treasury_liquidity_event_id IS NULL)",
    )
    op.drop_index(
        "uq_financial_journal_deposit_id_type",
        table_name="financial_journals",
    )
    op.drop_constraint(
        "fk_financial_journal_deposit",
        "financial_journals",
        type_="foreignkey",
    )
    op.drop_column("financial_journals", "deposit_id")

    op.drop_index("ix_deposits_pending_ledger", table_name="deposits")
    op.drop_constraint("ck_deposits_ledger_state", "deposits", type_="check")
    op.drop_column("deposits", "credit_error_code")
    op.drop_column("deposits", "reversed_at")
    op.drop_column("deposits", "credited_at")
    op.drop_column("deposits", "ledger_state")
    op.drop_column("deposits", "contract_address")

    op.drop_constraint("uq_network_tx_hash", "transactions", type_="unique")
    op.create_unique_constraint(
        "uq_network_tx_hash",
        "transactions",
        ["network_id", "tx_hash"],
    )
    op.drop_constraint("ck_transactions_block_hash", "transactions", type_="check")
    op.drop_constraint("ck_transactions_event_index", "transactions", type_="check")
    op.drop_column("transactions", "event_index")
    op.drop_column("transactions", "block_hash")
