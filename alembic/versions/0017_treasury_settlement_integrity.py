"""Bind treasury settlement records to their journal and evidence.

Revision ID: 0017_treasury_settlement
Revises: 0016_journal_serialization
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0017_treasury_settlement"
down_revision = "0016_journal_serialization"
branch_labels = None
depends_on = None


_SETTLEMENT_VALIDATION = """
CREATE FUNCTION assert_treasury_settlement_consistency(
    settlement_id_value uuid,
    journal_id_value uuid,
    allow_draft_journal boolean
) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    settlement treasury_settlements%ROWTYPE;
    treasury_financial_account_id uuid;
    journal_settlement_id uuid;
    journal_network_id integer;
    journal_asset_token_id integer;
    journal_status text;
    item_count integer;
    item_amount numeric;
    item_usd_amount numeric;
    journal_debit numeric;
    journal_credit numeric;
    treasury_credit numeric;
    posting_count integer;
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'treasury settlement writes require READ COMMITTED isolation';
    END IF;

    SELECT * INTO settlement
    FROM treasury_settlements
    WHERE id = settlement_id_value
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'treasury settlement does not exist';
    END IF;

    SELECT financial_account_id INTO treasury_financial_account_id
    FROM treasury_accounts
    WHERE id = settlement.treasury_account_id
      AND network_id = settlement.network_id
      AND asset_token_id = settlement.asset_token_id;
    IF treasury_financial_account_id IS NULL THEN
        RAISE EXCEPTION 'settlement Treasury account identity does not match';
    END IF;

    SELECT count(*), coalesce(sum(items.amount), 0),
           coalesce(sum(fees.fee_usd_amount), 0)
    INTO item_count, item_amount, item_usd_amount
    FROM treasury_settlement_items AS items
    JOIN fee_assessments AS fees ON fees.id = items.fee_assessment_id
    WHERE items.settlement_id = settlement.id;
    IF item_count = 0
       OR item_amount <> settlement.expected_amount
       OR item_usd_amount <> settlement.expected_usd_amount THEN
        RAISE EXCEPTION 'settlement items do not match expected amounts';
    END IF;
    IF EXISTS (
        SELECT 1
        FROM treasury_settlement_items AS items
        JOIN fee_assessments AS fees ON fees.id = items.fee_assessment_id
        WHERE items.settlement_id = settlement.id
          AND (
              fees.network_id <> settlement.network_id
              OR fees.fee_token_id <> settlement.asset_token_id
              OR fees.fee_amount <> items.amount
              OR fees.status NOT IN ('accrued', 'reconciled')
          )
    ) THEN
        RAISE EXCEPTION 'settlement items contain a mismatched fee assessment';
    END IF;

    SELECT settlement_id, settlement_network_id, settlement_asset_token_id, status
    INTO journal_settlement_id, journal_network_id, journal_asset_token_id, journal_status
    FROM financial_journals
    WHERE id = journal_id_value;
    IF NOT FOUND
       OR journal_settlement_id <> settlement.id
       OR journal_network_id <> settlement.network_id
       OR journal_asset_token_id <> settlement.asset_token_id
       OR (NOT allow_draft_journal AND journal_status <> 'posted')
       OR (allow_draft_journal AND journal_status NOT IN ('draft', 'posted')) THEN
        RAISE EXCEPTION 'settlement journal identity or status does not match';
    END IF;

    SELECT count(*) INTO posting_count
    FROM financial_postings
    WHERE journal_id = journal_id_value;
    IF posting_count < 2 THEN
        RAISE EXCEPTION 'settlement journal requires at least two postings';
    END IF;
    IF EXISTS (
        SELECT 1
        FROM financial_postings AS postings
        JOIN financial_accounts AS accounts ON accounts.id = postings.account_id
        WHERE postings.journal_id = journal_id_value
          AND (
              accounts.network_id <> settlement.network_id
              OR accounts.asset_token_id <> settlement.asset_token_id
              OR (
                  accounts.account_type = 'treasury'
                  AND accounts.id <> treasury_financial_account_id
              )
          )
    ) THEN
        RAISE EXCEPTION 'settlement journal uses an incorrect network, asset, or Treasury account';
    END IF;
    SELECT coalesce(sum(CASE WHEN side = 'debit' THEN amount ELSE 0 END), 0),
           coalesce(sum(CASE WHEN side = 'credit' THEN amount ELSE 0 END), 0)
    INTO journal_debit, journal_credit
    FROM financial_postings
    WHERE journal_id = journal_id_value;
    IF journal_debit <> settlement.expected_amount
       OR journal_credit <> settlement.expected_amount THEN
        RAISE EXCEPTION 'settlement journal totals do not match expected amount';
    END IF;
    IF EXISTS (
        SELECT 1 FROM financial_postings
        WHERE journal_id = journal_id_value
          AND account_id = treasury_financial_account_id
          AND side <> 'credit'
    ) THEN
        RAISE EXCEPTION 'settlement Treasury posting must be a credit';
    END IF;
    SELECT coalesce(sum(amount), 0) INTO treasury_credit
    FROM financial_postings
    WHERE journal_id = journal_id_value
      AND account_id = treasury_financial_account_id
      AND side = 'credit';
    IF treasury_credit <> settlement.expected_amount THEN
        RAISE EXCEPTION 'settlement Treasury posting does not match expected amount';
    END IF;
END;
$$;

CREATE FUNCTION validate_treasury_settlement_journal() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.journal_type = 'settlement'
       AND OLD.status = 'draft'
       AND NEW.status = 'posted' THEN
        PERFORM assert_treasury_settlement_consistency(
            NEW.settlement_id,
            NEW.id,
            TRUE
        );
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_treasury_settlement_journal_integrity
BEFORE UPDATE ON financial_journals
FOR EACH ROW EXECUTE FUNCTION validate_treasury_settlement_journal();

CREATE OR REPLACE FUNCTION validate_treasury_settlement_item() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    settlement_token_id integer;
    settlement_network_id integer;
    settlement_status text;
    assessment_token_id integer;
    assessment_network_id integer;
    assessment_amount numeric;
    assessment_status text;
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'treasury settlement writes require READ COMMITTED isolation';
    END IF;
    SELECT asset_token_id, network_id, status
    INTO settlement_token_id, settlement_network_id, settlement_status
    FROM treasury_settlements
    WHERE id = NEW.settlement_id
    FOR UPDATE;
    IF settlement_status IS DISTINCT FROM 'queued'
       OR EXISTS (
           SELECT 1 FROM financial_journals
           WHERE settlement_id = NEW.settlement_id AND status = 'posted'
       ) THEN
        RAISE EXCEPTION 'settlement items may only be added before journal posting';
    END IF;

    SELECT fees.fee_token_id, fees.network_id, fees.fee_amount, fees.status
    INTO assessment_token_id, assessment_network_id, assessment_amount, assessment_status
    FROM fee_assessments AS fees
    WHERE fees.id = NEW.fee_assessment_id;

    IF settlement_token_id IS NULL
       OR assessment_token_id IS NULL
       OR assessment_status NOT IN ('accrued', 'reconciled')
       OR settlement_token_id <> assessment_token_id
       OR settlement_network_id <> assessment_network_id
       OR NEW.amount <> assessment_amount THEN
        RAISE EXCEPTION 'settlement item does not match an accrued fee assessment';
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION guard_treasury_settlement() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'treasury settlement records cannot be deleted';
    END IF;
    IF (to_jsonb(NEW) - 'status' - 'external_tx_hash'
        - 'reconciled_amount' - 'reconciled_at'
        - 'evidence_network_id' - 'evidence_asset_token_id' - 'evidence_amount')
       IS DISTINCT FROM
       (to_jsonb(OLD) - 'status' - 'external_tx_hash'
        - 'reconciled_amount' - 'reconciled_at'
        - 'evidence_network_id' - 'evidence_asset_token_id' - 'evidence_amount') THEN
        RAISE EXCEPTION 'treasury settlement identity is immutable';
    END IF;
    IF OLD.status <> NEW.status AND NOT (
        (OLD.status = 'queued' AND NEW.status IN ('reconciled', 'exception', 'cancelled'))
        OR (
            OLD.status = 'exception'
            AND NEW.status IN ('queued', 'reconciled', 'cancelled')
        )
    ) THEN
        RAISE EXCEPTION 'invalid treasury settlement status transition';
    END IF;
    IF NEW.status = OLD.status
       AND (NEW.external_tx_hash IS DISTINCT FROM OLD.external_tx_hash
            OR NEW.reconciled_amount IS DISTINCT FROM OLD.reconciled_amount
            OR NEW.reconciled_at IS DISTINCT FROM OLD.reconciled_at
            OR NEW.evidence_network_id IS DISTINCT FROM OLD.evidence_network_id
            OR NEW.evidence_asset_token_id IS DISTINCT FROM OLD.evidence_asset_token_id
            OR NEW.evidence_amount IS DISTINCT FROM OLD.evidence_amount) THEN
        RAISE EXCEPTION 'reconciliation details require a status transition';
    END IF;
    IF NEW.status = 'reconciled' AND OLD.status <> 'reconciled' THEN
        IF current_setting('transaction_isolation') <> 'read committed' THEN
            RAISE EXCEPTION 'treasury settlement writes require READ COMMITTED isolation';
        END IF;
        IF NEW.external_tx_hash IS NULL
           OR length(trim(NEW.external_tx_hash)) = 0
           OR NEW.reconciled_amount IS DISTINCT FROM NEW.expected_amount
           OR NEW.evidence_network_id IS DISTINCT FROM NEW.network_id
           OR NEW.evidence_asset_token_id IS DISTINCT FROM NEW.asset_token_id
           OR NEW.evidence_amount IS DISTINCT FROM NEW.expected_amount
           OR NEW.reconciled_at IS NULL THEN
            RAISE EXCEPTION 'reconciliation evidence does not match settlement identity and amount';
        END IF;
        PERFORM assert_treasury_settlement_consistency(NEW.id, (
            SELECT id FROM financial_journals WHERE settlement_id = NEW.id
        ), FALSE);
    END IF;
    RETURN NEW;
END;
$$;
"""

_SETTLEMENT_VALIDATION_DOWN = """
CREATE OR REPLACE FUNCTION validate_treasury_settlement_item() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    settlement_token_id integer;
    settlement_network_id integer;
    assessment_token_id integer;
    assessment_network_id integer;
    assessment_amount numeric;
    assessment_status text;
BEGIN
    SELECT treasury.asset_token_id, treasury.network_id
    INTO settlement_token_id, settlement_network_id
    FROM treasury_settlements AS settlement
    JOIN treasury_accounts AS treasury ON treasury.id = settlement.treasury_account_id
    WHERE settlement.id = NEW.settlement_id;

    SELECT fees.fee_token_id, fees.network_id, fees.fee_amount, fees.status
    INTO assessment_token_id, assessment_network_id, assessment_amount, assessment_status
    FROM fee_assessments AS fees
    WHERE fees.id = NEW.fee_assessment_id;

    IF settlement_token_id IS NULL
       OR assessment_token_id IS NULL
       OR assessment_status NOT IN ('accrued', 'reconciled')
       OR settlement_token_id <> assessment_token_id
       OR settlement_network_id <> assessment_network_id
       OR NEW.amount <> assessment_amount THEN
        RAISE EXCEPTION 'settlement item does not match an accrued fee assessment';
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION guard_treasury_settlement() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'treasury settlement records cannot be deleted';
    END IF;
    IF (to_jsonb(NEW) - 'status' - 'external_tx_hash'
        - 'reconciled_amount' - 'reconciled_at')
       IS DISTINCT FROM
       (to_jsonb(OLD) - 'status' - 'external_tx_hash'
        - 'reconciled_amount' - 'reconciled_at') THEN
        RAISE EXCEPTION 'treasury settlement identity is immutable';
    END IF;
    IF OLD.status <> NEW.status AND NOT (
        (OLD.status = 'queued' AND NEW.status IN ('reconciled', 'exception', 'cancelled'))
        OR (
            OLD.status = 'exception'
            AND NEW.status IN ('queued', 'reconciled', 'cancelled')
        )
    ) THEN
        RAISE EXCEPTION 'invalid treasury settlement status transition';
    END IF;
    IF NEW.status = OLD.status
       AND (NEW.external_tx_hash IS DISTINCT FROM OLD.external_tx_hash
            OR NEW.reconciled_amount IS DISTINCT FROM OLD.reconciled_amount
            OR NEW.reconciled_at IS DISTINCT FROM OLD.reconciled_at) THEN
        RAISE EXCEPTION 'reconciliation details require a status transition';
    END IF;
    RETURN NEW;
END;
$$;
"""


def upgrade() -> None:
    bind = op.get_bind()
    has_legacy_reconciliation = bind.execute(
        sa.text(
            """
            SELECT EXISTS (
                SELECT 1 FROM treasury_settlements
                WHERE status = 'reconciled'
                   OR external_tx_hash IS NOT NULL
                   OR reconciled_amount IS NOT NULL
                   OR reconciled_at IS NOT NULL
            )
            """
        )
    ).scalar()
    if has_legacy_reconciliation:
        raise RuntimeError(
            "Cannot enforce treasury settlement integrity while prior reconciliation "
            "records require manual evidence review"
        )

    op.add_column(
        "treasury_settlements",
        sa.Column("network_id", sa.Integer(), nullable=True),
    )
    op.add_column(
        "treasury_settlements",
        sa.Column("asset_token_id", sa.Integer(), nullable=True),
    )
    op.add_column(
        "treasury_settlements",
        sa.Column("evidence_network_id", sa.Integer(), nullable=True),
    )
    op.add_column(
        "treasury_settlements",
        sa.Column("evidence_asset_token_id", sa.Integer(), nullable=True),
    )
    op.add_column(
        "treasury_settlements",
        sa.Column("evidence_amount", sa.Numeric(36, 18), nullable=True),
    )
    op.execute(
        """
        UPDATE treasury_settlements AS settlements
        SET network_id = treasury.network_id,
            asset_token_id = treasury.asset_token_id
        FROM treasury_accounts AS treasury
        WHERE treasury.id = settlements.treasury_account_id
        """
    )
    op.alter_column("treasury_settlements", "network_id", nullable=False)
    op.alter_column("treasury_settlements", "asset_token_id", nullable=False)
    op.create_unique_constraint(
        "uq_treasury_account_id_network_asset",
        "treasury_accounts",
        ["id", "network_id", "asset_token_id"],
    )
    op.create_unique_constraint(
        "uq_treasury_settlement_id_network_asset",
        "treasury_settlements",
        ["id", "network_id", "asset_token_id"],
    )
    op.create_foreign_key(
        "fk_treasury_settlement_account_asset",
        "treasury_settlements",
        "treasury_accounts",
        ["treasury_account_id", "network_id", "asset_token_id"],
        ["id", "network_id", "asset_token_id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_treasury_settlement_network",
        "treasury_settlements",
        "supported_networks",
        ["network_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_treasury_settlement_asset_network",
        "treasury_settlements",
        "supported_tokens",
        ["asset_token_id", "network_id"],
        ["id", "network_id"],
        ondelete="RESTRICT",
    )

    op.add_column(
        "financial_journals",
        sa.Column("settlement_network_id", sa.Integer(), nullable=True),
    )
    op.add_column(
        "financial_journals",
        sa.Column("settlement_asset_token_id", sa.Integer(), nullable=True),
    )
    op.execute(
        """
        UPDATE financial_journals AS journals
        SET settlement_network_id = settlements.network_id,
            settlement_asset_token_id = settlements.asset_token_id
        FROM treasury_settlements AS settlements
        WHERE journals.settlement_id = settlements.id
          AND journals.journal_type = 'settlement'
        """
    )
    op.create_check_constraint(
        "ck_financial_journal_settlement_identity",
        "financial_journals",
        "(journal_type = 'settlement' AND settlement_id IS NOT NULL "
        "AND settlement_network_id IS NOT NULL AND settlement_asset_token_id IS NOT NULL) "
        "OR (journal_type <> 'settlement' AND settlement_network_id IS NULL "
        "AND settlement_asset_token_id IS NULL)",
    )
    op.create_foreign_key(
        "fk_financial_journal_settlement_asset",
        "financial_journals",
        "treasury_settlements",
        ["settlement_id", "settlement_network_id", "settlement_asset_token_id"],
        ["id", "network_id", "asset_token_id"],
        ondelete="RESTRICT",
    )
    op.create_check_constraint(
        "ck_treasury_settlement_evidence",
        "treasury_settlements",
        "(status = 'reconciled' AND external_tx_hash IS NOT NULL "
        "AND length(trim(external_tx_hash)) > 0 "
        "AND reconciled_amount IS NOT NULL AND reconciled_amount = expected_amount "
        "AND reconciled_at IS NOT NULL "
        "AND evidence_network_id IS NOT NULL AND evidence_network_id = network_id "
        "AND evidence_asset_token_id IS NOT NULL "
        "AND evidence_asset_token_id = asset_token_id "
        "AND evidence_amount IS NOT NULL AND evidence_amount = expected_amount) "
        "OR (status <> 'reconciled' AND external_tx_hash IS NULL "
        "AND reconciled_amount IS NULL AND reconciled_at IS NULL "
        "AND evidence_network_id IS NULL AND evidence_asset_token_id IS NULL "
        "AND evidence_amount IS NULL)",
    )
    op.drop_constraint(
        "ck_treasury_settlement_reconciliation",
        "treasury_settlements",
        type_="check",
    )
    op.create_index(
        "uq_treasury_settlement_network_tx_hash",
        "treasury_settlements",
        ["network_id", "external_tx_hash"],
        unique=True,
        postgresql_where=sa.text(
            "status = 'reconciled' AND external_tx_hash IS NOT NULL"
        ),
    )
    op.execute(_SETTLEMENT_VALIDATION)


def downgrade() -> None:
    bind = op.get_bind()
    has_settlements = bind.execute(
        sa.text("SELECT EXISTS (SELECT 1 FROM treasury_settlements)")
    ).scalar()
    if has_settlements:
        raise RuntimeError(
            "Cannot downgrade treasury settlement integrity while settlement records exist"
        )

    op.execute(
        "DROP TRIGGER trg_treasury_settlement_journal_integrity ON financial_journals"
    )
    op.execute("DROP FUNCTION validate_treasury_settlement_journal()")
    op.execute("DROP FUNCTION assert_treasury_settlement_consistency(uuid, uuid, boolean)")
    op.execute(_SETTLEMENT_VALIDATION_DOWN)
    op.drop_index(
        "uq_treasury_settlement_network_tx_hash",
        table_name="treasury_settlements",
    )
    op.drop_constraint(
        "ck_treasury_settlement_evidence",
        "treasury_settlements",
        type_="check",
    )
    op.drop_constraint(
        "fk_financial_journal_settlement_asset",
        "financial_journals",
        type_="foreignkey",
    )
    op.drop_constraint(
        "ck_financial_journal_settlement_identity",
        "financial_journals",
        type_="check",
    )
    op.drop_constraint(
        "fk_treasury_settlement_asset_network",
        "treasury_settlements",
        type_="foreignkey",
    )
    op.drop_constraint(
        "fk_treasury_settlement_network",
        "treasury_settlements",
        type_="foreignkey",
    )
    op.drop_constraint(
        "fk_treasury_settlement_account_asset",
        "treasury_settlements",
        type_="foreignkey",
    )
    op.drop_constraint(
        "uq_treasury_settlement_id_network_asset",
        "treasury_settlements",
        type_="unique",
    )
    op.drop_constraint(
        "uq_treasury_account_id_network_asset",
        "treasury_accounts",
        type_="unique",
    )
    op.drop_column("financial_journals", "settlement_asset_token_id")
    op.drop_column("financial_journals", "settlement_network_id")
    op.drop_column("treasury_settlements", "evidence_amount")
    op.drop_column("treasury_settlements", "evidence_asset_token_id")
    op.drop_column("treasury_settlements", "evidence_network_id")
    op.drop_column("treasury_settlements", "asset_token_id")
    op.drop_column("treasury_settlements", "network_id")
    op.create_check_constraint(
        "ck_treasury_settlement_reconciliation",
        "treasury_settlements",
        "(status = 'reconciled' AND external_tx_hash IS NOT NULL "
        "AND reconciled_amount IS NOT NULL AND reconciled_at IS NOT NULL) OR "
        "(status <> 'reconciled' AND reconciled_at IS NULL)",
    )
