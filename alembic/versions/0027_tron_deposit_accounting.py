"""Persist TRON deposit observations and bind exact-once journal credits.

Revision ID: 0027_tron_deposit_accounting
Revises: 0026_tron_mainnet_identity
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0027_tron_deposit_accounting"
down_revision = "0026_tron_mainnet_identity"
branch_labels = None
depends_on = None

_DEPOSIT_STATE_GUARD = """
CREATE FUNCTION guard_tron_deposit_observation() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    valid_transition boolean;
    journal_status text;
    original_journal_status text;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'TRON deposit observations are append-only';
    END IF;
    IF TG_OP = 'INSERT' THEN
        IF NEW.state <> 'OBSERVED' THEN
            RAISE EXCEPTION 'TRON deposit observations must start as OBSERVED';
        END IF;
        IF NOT EXISTS (
            SELECT 1
            FROM supported_networks AS network
            JOIN supported_tokens AS token
              ON token.network_id = network.id
            JOIN wallet_addresses AS wallet_address
              ON wallet_address.network_id = network.id
            WHERE network.id = NEW.network_id
              AND network.key = 'tron_mainnet'
              AND network.network_family = 'tron'
              AND network.chain_id IS NULL
              AND NOT network.is_testnet
              AND NOT network.is_active
              AND token.id = NEW.token_id
              AND token.symbol = 'USDT'
              AND token.kind = 'trc20'
              AND token.contract_address = 'TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t'
              AND token.decimals = 6
              AND NOT token.is_active
              AND wallet_address.id = NEW.wallet_address_id
              AND wallet_address.address = NEW.recipient_address
        ) THEN
            RAISE EXCEPTION 'TRON deposit identity does not match inactive Mainnet USDT';
        END IF;
        RETURN NEW;
    END IF;
    IF ROW(
        NEW.id, NEW.network_id, NEW.token_id, NEW.wallet_address_id,
        NEW.transaction_hash, NEW.event_index, NEW.token_contract_address,
        NEW.event_topic, NEW.block_number, NEW.block_id, NEW.sender_address,
        NEW.recipient_address, NEW.amount_base_units, NEW.token_decimals,
        NEW.created_at
    ) IS DISTINCT FROM ROW(
        OLD.id, OLD.network_id, OLD.token_id, OLD.wallet_address_id,
        OLD.transaction_hash, OLD.event_index, OLD.token_contract_address,
        OLD.event_topic, OLD.block_number, OLD.block_id, OLD.sender_address,
        OLD.recipient_address, OLD.amount_base_units, OLD.token_decimals,
        OLD.created_at
    ) THEN
        RAISE EXCEPTION 'TRON deposit event identity is immutable';
    END IF;
    IF NEW.confirmations < OLD.confirmations
       AND NEW.state NOT IN ('REORG_DETECTED', 'REVERSED', 'MANUALLY_REVIEWED') THEN
        RAISE EXCEPTION 'TRON deposit confirmations cannot decrease without reorg review';
    END IF;

    valid_transition :=
        (OLD.state = 'OBSERVED' AND NEW.state IN ('OBSERVED', 'PENDING_CONFIRMATIONS',
            'REORG_DETECTED'))
        OR (OLD.state = 'PENDING_CONFIRMATIONS' AND NEW.state IN (
            'PENDING_CONFIRMATIONS', 'CONFIRMED', 'REORG_DETECTED'))
        OR (OLD.state = 'CONFIRMED' AND NEW.state IN ('CONFIRMED', 'CREDITED',
            'REORG_DETECTED'))
        OR (OLD.state = 'CREDITED' AND NEW.state IN ('CREDITED', 'REORG_DETECTED'))
        OR (OLD.state = 'REORG_DETECTED' AND NEW.state IN (
            'REORG_DETECTED', 'REVERSED', 'MANUALLY_REVIEWED'))
        OR (OLD.state = 'MANUALLY_REVIEWED' AND NEW.state IN (
            'MANUALLY_REVIEWED', 'REVERSED'))
        OR (OLD.state = 'REVERSED' AND NEW.state = 'REVERSED');
    IF NOT valid_transition THEN
        RAISE EXCEPTION 'Invalid TRON deposit state transition: % -> %',
            OLD.state, NEW.state;
    END IF;

    IF NEW.state = 'CONFIRMED'
       AND (NEW.solidified_block_number < NEW.block_number
            OR NOT NEW.provider_agreement
            OR NEW.evidence_hash IS NULL
            OR NEW.confirmed_at IS NULL) THEN
        RAISE EXCEPTION 'Confirmation requires matching solidified provider evidence';
    END IF;
    IF NEW.state = 'CREDITED' THEN
        SELECT status INTO journal_status
        FROM financial_journals
        WHERE deposit_observation_id = NEW.id
          AND journal_type = 'deposit';
        IF journal_status IS DISTINCT FROM 'posted' OR NEW.credited_at IS NULL THEN
            RAISE EXCEPTION 'CREDITED requires a committed posted deposit journal';
        END IF;
    END IF;
    IF NEW.state = 'REVERSED' THEN
        SELECT status INTO original_journal_status
        FROM financial_journals
        WHERE deposit_observation_id = NEW.id
          AND journal_type = 'deposit';
        SELECT status INTO journal_status
        FROM financial_journals
        WHERE deposit_observation_id = NEW.id
          AND journal_type = 'deposit_reversal';
        IF NEW.reversed_at IS NULL
           OR (original_journal_status = 'posted' AND journal_status IS DISTINCT FROM 'posted')
           OR (original_journal_status IS DISTINCT FROM 'posted'
               AND journal_status IS NOT NULL) THEN
            RAISE EXCEPTION 'REVERSED requires a compensating journal when a deposit was credited';
        END IF;
    END IF;
    IF NEW.state = 'REORG_DETECTED' AND NEW.reorg_detected_at IS NULL THEN
        RAISE EXCEPTION 'Reorg detection timestamp is required';
    END IF;
    IF NEW.state = 'MANUALLY_REVIEWED' AND NEW.reviewed_at IS NULL THEN
        RAISE EXCEPTION 'Manual review timestamp is required';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_tron_deposit_observation_guard
BEFORE INSERT OR UPDATE OR DELETE ON tron_deposit_observations
FOR EACH ROW EXECUTE FUNCTION guard_tron_deposit_observation();
"""

_AUDIT_GUARD = """
CREATE FUNCTION guard_tron_deposit_audit_event() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'TRON deposit audit events are append-only';
END;
$$;
CREATE TRIGGER trg_tron_deposit_audit_event_guard
BEFORE UPDATE OR DELETE ON tron_deposit_audit_events
FOR EACH ROW EXECUTE FUNCTION guard_tron_deposit_audit_event();
"""

_JOURNAL_GUARD = """
CREATE FUNCTION guard_tron_deposit_journal() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    observation tron_deposit_observations%ROWTYPE;
    original financial_journals%ROWTYPE;
    posting_count integer;
    clearing_count integer;
    wallet_count integer;
    clearing_amount numeric;
    wallet_amount numeric;
    mismatch boolean;
BEGIN
    IF OLD.status <> 'draft' OR NEW.status <> 'posted'
       OR NEW.journal_type NOT IN ('deposit', 'deposit_reversal') THEN
        RETURN NEW;
    END IF;
    IF NEW.operation_id IS NOT NULL
       OR NEW.settlement_id IS NOT NULL
       OR NEW.deposit_observation_id IS NULL THEN
        RAISE EXCEPTION 'Deposit journal source identity is invalid';
    END IF;
    SELECT * INTO observation
    FROM tron_deposit_observations
    WHERE id = NEW.deposit_observation_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Deposit journal observation is missing';
    END IF;
    IF NEW.journal_type = 'deposit' THEN
        IF observation.state <> 'CONFIRMED' OR NEW.reversal_of_id IS NOT NULL THEN
            RAISE EXCEPTION 'Deposit journal requires a confirmed event';
        END IF;
        SELECT count(*),
            count(*) FILTER (
                WHERE postings.side = 'debit'
                  AND accounts.account_type = 'deposit_clearing'
                  AND accounts.wallet_id IS NULL
                  AND accounts.network_id = observation.network_id
                  AND accounts.asset_token_id = observation.token_id
            ),
            count(*) FILTER (
                WHERE postings.side = 'credit'
                  AND accounts.account_type = 'customer_wallet'
                  AND accounts.wallet_id = wallet_address.wallet_id
                  AND accounts.network_id = observation.network_id
                  AND accounts.asset_token_id = observation.token_id
            ),
            coalesce(sum(postings.amount) FILTER (
                WHERE postings.side = 'debit'
                  AND accounts.account_type = 'deposit_clearing'
            ), 0),
            coalesce(sum(postings.amount) FILTER (
                WHERE postings.side = 'credit'
                  AND accounts.account_type = 'customer_wallet'
            ), 0)
        INTO posting_count, clearing_count, wallet_count, clearing_amount, wallet_amount
        FROM financial_postings AS postings
        JOIN financial_accounts AS accounts ON accounts.id = postings.account_id
        CROSS JOIN wallet_addresses AS wallet_address
        WHERE postings.journal_id = NEW.id
          AND wallet_address.id = observation.wallet_address_id;
        IF posting_count <> 2
           OR clearing_count <> 1
           OR wallet_count <> 1
           OR clearing_amount <> wallet_amount
           OR wallet_amount <> observation.amount_base_units / power(10, observation.token_decimals)
           OR EXISTS (
               SELECT 1
               FROM financial_postings AS postings
               JOIN financial_accounts AS accounts ON accounts.id = postings.account_id
               WHERE postings.journal_id = NEW.id
                 AND (accounts.network_id <> observation.network_id
                      OR accounts.asset_token_id <> observation.token_id)
           ) THEN
            RAISE EXCEPTION 'Deposit journal postings do not exactly match the observation';
        END IF;
        RETURN NEW;
    END IF;

    IF observation.state <> 'MANUALLY_REVIEWED' OR NEW.reversal_of_id IS NULL THEN
        RAISE EXCEPTION 'Deposit reversal requires an explicit manual review';
    END IF;
    SELECT * INTO original
    FROM financial_journals
    WHERE id = NEW.reversal_of_id
      AND journal_type = 'deposit'
      AND deposit_observation_id = NEW.deposit_observation_id
      AND status = 'posted'
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Deposit reversal must reference its posted original journal';
    END IF;
    WITH expected AS (
        SELECT account_id,
               CASE side WHEN 'debit' THEN 'credit' ELSE 'debit' END AS side,
               sum(amount) AS amount
        FROM financial_postings
        WHERE journal_id = original.id
        GROUP BY account_id, CASE side WHEN 'debit' THEN 'credit' ELSE 'debit' END
    ),
    actual AS (
        SELECT account_id, side, sum(amount) AS amount
        FROM financial_postings
        WHERE journal_id = NEW.id
        GROUP BY account_id, side
    )
    SELECT EXISTS (
        SELECT 1
        FROM expected
        FULL OUTER JOIN actual USING (account_id, side)
        WHERE expected.amount IS DISTINCT FROM actual.amount
    ) INTO mismatch;
    IF mismatch THEN
        RAISE EXCEPTION 'Deposit reversal must exactly compensate its original journal';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_financial_journal_deposit_integrity
BEFORE UPDATE ON financial_journals
FOR EACH ROW EXECUTE FUNCTION guard_tron_deposit_journal();
"""


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_wallet_address_id_network",
        "wallet_addresses",
        ["id", "network_id"],
    )
    op.create_table(
        "tron_deposit_observations",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("network_id", sa.Integer(), nullable=False),
        sa.Column("token_id", sa.Integer(), nullable=False),
        sa.Column("wallet_address_id", sa.Integer(), nullable=False),
        sa.Column("transaction_hash", sa.String(length=64), nullable=False),
        sa.Column("event_index", sa.Integer(), nullable=False),
        sa.Column("token_contract_address", sa.String(length=64), nullable=False),
        sa.Column("event_topic", sa.String(length=64), nullable=False),
        sa.Column("block_number", sa.BigInteger(), nullable=False),
        sa.Column("block_id", sa.String(length=64), nullable=False),
        sa.Column("sender_address", sa.String(length=64), nullable=False),
        sa.Column("recipient_address", sa.String(length=64), nullable=False),
        sa.Column("amount_base_units", sa.Numeric(78, 0), nullable=False),
        sa.Column("token_decimals", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(length=24), server_default="OBSERVED", nullable=False),
        sa.Column("confirmations", sa.Integer(), server_default="0", nullable=False),
        sa.Column("solidified_block_number", sa.BigInteger(), nullable=True),
        sa.Column("provider_agreement", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("evidence_hash", sa.String(length=64), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("credited_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reorg_detected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reversed_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.ForeignKeyConstraint(
            ["network_id"],
            ["supported_networks.id"],
            name="fk_tron_deposit_network",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_tron_deposit_asset_network",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["wallet_address_id", "network_id"],
            ["wallet_addresses.id", "wallet_addresses.network_id"],
            name="fk_tron_deposit_wallet_address_network",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "network_id",
            "transaction_hash",
            "event_index",
            "token_contract_address",
            name="uq_tron_deposit_event_identity",
        ),
        sa.UniqueConstraint(
            "id",
            "network_id",
            "token_id",
            name="uq_tron_deposit_asset_identity",
        ),
        sa.CheckConstraint(
            "transaction_hash ~ '^[0-9a-f]{64}$'",
            name="ck_tron_deposit_tx_hash",
        ),
        sa.CheckConstraint("block_id ~ '^[0-9a-f]{64}$'", name="ck_tron_deposit_block_id"),
        sa.CheckConstraint(
            "event_topic = "
            "'ddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'",
            name="ck_tron_deposit_transfer_topic",
        ),
        sa.CheckConstraint("event_index >= 0", name="ck_tron_deposit_event_index"),
        sa.CheckConstraint("block_number >= 0", name="ck_tron_deposit_block_number"),
        sa.CheckConstraint("amount_base_units > 0", name="ck_tron_deposit_amount"),
        sa.CheckConstraint("token_decimals = 6", name="ck_tron_deposit_decimals"),
        sa.CheckConstraint("confirmations >= 0", name="ck_tron_deposit_confirmations"),
        sa.CheckConstraint(
            "evidence_hash IS NULL OR evidence_hash ~ '^[0-9a-f]{64}$'",
            name="ck_tron_deposit_evidence_hash",
        ),
        sa.CheckConstraint(
            "state IN ('OBSERVED', 'PENDING_CONFIRMATIONS', 'CONFIRMED', 'CREDITED', "
            "'REORG_DETECTED', 'REVERSED', 'MANUALLY_REVIEWED')",
            name="ck_tron_deposit_state",
        ),
    )
    op.create_index(
        "ix_tron_deposit_pending",
        "tron_deposit_observations",
        ["state", "block_number"],
        postgresql_where=sa.text(
            "state IN ('OBSERVED', 'PENDING_CONFIRMATIONS', 'CONFIRMED')"
        ),
    )
    op.create_table(
        "tron_deposit_scan_cursors",
        sa.Column("wallet_address_id", sa.Integer(), primary_key=True),
        sa.Column("next_block_number", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("last_block_id", sa.String(length=64), nullable=True),
        sa.Column("requires_review", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["wallet_address_id"],
            ["wallet_addresses.id"],
            name="fk_tron_deposit_cursor_wallet_address",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("next_block_number >= 0", name="ck_tron_deposit_cursor_block"),
        sa.CheckConstraint(
            "last_block_id IS NULL OR last_block_id ~ '^[0-9a-f]{64}$'",
            name="ck_tron_deposit_cursor_block_id",
        ),
    )
    op.create_table(
        "tron_deposit_audit_events",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("observation_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("from_state", sa.String(length=24), nullable=True),
        sa.Column("to_state", sa.String(length=24), nullable=False),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column("evidence_hash", sa.String(length=64), nullable=False),
        sa.Column("primary_provider_id", sa.String(length=64), nullable=False),
        sa.Column("secondary_provider_id", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["observation_id"],
            ["tron_deposit_observations.id"],
            name="fk_tron_deposit_audit_observation",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "from_state IS NULL OR from_state IN ('OBSERVED', 'PENDING_CONFIRMATIONS', "
            "'CONFIRMED', 'CREDITED', 'REORG_DETECTED', 'REVERSED', 'MANUALLY_REVIEWED')",
            name="ck_tron_deposit_audit_from_state",
        ),
        sa.CheckConstraint(
            "to_state IN ('OBSERVED', 'PENDING_CONFIRMATIONS', 'CONFIRMED', 'CREDITED', "
            "'REORG_DETECTED', 'REVERSED', 'MANUALLY_REVIEWED')",
            name="ck_tron_deposit_audit_to_state",
        ),
        sa.CheckConstraint(
            "evidence_hash ~ '^[0-9a-f]{64}$'",
            name="ck_tron_deposit_audit_evidence_hash",
        ),
    )
    op.create_index(
        "ix_tron_deposit_audit_observation",
        "tron_deposit_audit_events",
        ["observation_id", "created_at"],
    )

    op.drop_constraint("ck_financial_account_type", "financial_accounts", type_="check")
    op.create_check_constraint(
        "ck_financial_account_type",
        "financial_accounts",
        "account_type IN ('customer_wallet', 'customer_reserved', 'platform_fee_payable', "
        "'platform_revenue', 'treasury', 'deposit_clearing')",
    )
    op.add_column(
        "financial_journals",
        sa.Column("deposit_observation_id", sa.Uuid(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_financial_journal_deposit_observation",
        "financial_journals",
        "tron_deposit_observations",
        ["deposit_observation_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.drop_constraint("ck_financial_journal_type", "financial_journals", type_="check")
    op.create_check_constraint(
        "ck_financial_journal_type",
        "financial_journals",
        "journal_type IN ('reservation', 'accrual', 'release', 'reversal', "
        "'settlement', 'deposit', 'deposit_reversal')",
    )
    op.drop_constraint("ck_financial_journal_reference", "financial_journals", type_="check")
    op.create_check_constraint(
        "ck_financial_journal_reference",
        "financial_journals",
        "(journal_type = 'settlement' AND operation_id IS NULL "
        "AND settlement_id IS NOT NULL AND deposit_observation_id IS NULL) OR "
        "(journal_type IN ('deposit', 'deposit_reversal') AND operation_id IS NULL "
        "AND settlement_id IS NULL AND deposit_observation_id IS NOT NULL) OR "
        "(journal_type NOT IN ('settlement', 'deposit', 'deposit_reversal') "
        "AND operation_id IS NOT NULL AND settlement_id IS NULL "
        "AND deposit_observation_id IS NULL)",
    )
    op.drop_constraint(
        "ck_financial_journal_reversal_reference",
        "financial_journals",
        type_="check",
    )
    op.create_check_constraint(
        "ck_financial_journal_reversal_reference",
        "financial_journals",
        "(journal_type IN ('reversal', 'deposit_reversal') "
        "AND reversal_of_id IS NOT NULL) OR "
        "(journal_type NOT IN ('reversal', 'deposit_reversal') "
        "AND reversal_of_id IS NULL)",
    )
    op.create_index(
        "uq_financial_journal_deposit_source_type",
        "financial_journals",
        ["deposit_observation_id", "journal_type"],
        unique=True,
        postgresql_where=sa.text("deposit_observation_id IS NOT NULL"),
    )
    op.execute(_DEPOSIT_STATE_GUARD)
    op.execute(_AUDIT_GUARD)
    op.execute(_JOURNAL_GUARD)


def downgrade() -> None:
    has_observations = op.get_bind().execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM tron_deposit_observations) "
            "OR EXISTS (SELECT 1 FROM financial_accounts "
            "WHERE account_type = 'deposit_clearing') "
            "OR EXISTS (SELECT 1 FROM financial_journals "
            "WHERE journal_type IN ('deposit', 'deposit_reversal'))"
        )
    ).scalar()
    if has_observations:
        raise RuntimeError(
            "Cannot downgrade TRON deposit accounting while deposit records exist"
        )
    op.execute("DROP TRIGGER trg_financial_journal_deposit_integrity ON financial_journals")
    op.execute("DROP FUNCTION guard_tron_deposit_journal()")
    op.execute("DROP TRIGGER trg_tron_deposit_audit_event_guard ON tron_deposit_audit_events")
    op.execute("DROP FUNCTION guard_tron_deposit_audit_event()")
    op.execute(
        "DROP TRIGGER trg_tron_deposit_observation_guard ON tron_deposit_observations"
    )
    op.execute("DROP FUNCTION guard_tron_deposit_observation()")
    op.drop_index("uq_financial_journal_deposit_source_type", table_name="financial_journals")
    op.drop_constraint(
        "ck_financial_journal_reversal_reference",
        "financial_journals",
        type_="check",
    )
    op.create_check_constraint(
        "ck_financial_journal_reversal_reference",
        "financial_journals",
        "(journal_type = 'reversal' AND reversal_of_id IS NOT NULL) OR "
        "(journal_type <> 'reversal' AND reversal_of_id IS NULL)",
    )
    op.drop_constraint("ck_financial_journal_reference", "financial_journals", type_="check")
    op.create_check_constraint(
        "ck_financial_journal_reference",
        "financial_journals",
        "(journal_type = 'settlement' AND operation_id IS NULL AND settlement_id IS NOT NULL) "
        "OR (journal_type <> 'settlement' AND operation_id IS NOT NULL "
        "AND settlement_id IS NULL)",
    )
    op.drop_constraint("ck_financial_journal_type", "financial_journals", type_="check")
    op.create_check_constraint(
        "ck_financial_journal_type",
        "financial_journals",
        "journal_type IN ('reservation', 'accrual', 'release', 'reversal', 'settlement')",
    )
    op.drop_constraint(
        "fk_financial_journal_deposit_observation",
        "financial_journals",
        type_="foreignkey",
    )
    op.drop_column("financial_journals", "deposit_observation_id")
    op.drop_constraint("ck_financial_account_type", "financial_accounts", type_="check")
    op.create_check_constraint(
        "ck_financial_account_type",
        "financial_accounts",
        "account_type IN ('customer_wallet', 'customer_reserved', 'platform_fee_payable', "
        "'platform_revenue', 'treasury')",
    )
    op.drop_table("tron_deposit_audit_events")
    op.drop_table("tron_deposit_scan_cursors")
    op.drop_index("ix_tron_deposit_pending", table_name="tron_deposit_observations")
    op.drop_table("tron_deposit_observations")
    op.drop_constraint(
        "uq_wallet_address_id_network",
        "wallet_addresses",
        type_="unique",
    )
