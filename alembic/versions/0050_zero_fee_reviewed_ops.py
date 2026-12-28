"""Permit reviewed withdrawals with an explicitly zero service fee."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0050_zero_fee_reviewed"
down_revision = "0049_quote_key_reuse"
branch_labels = None
depends_on = None


_ACCOUNTING_TRIGGER_UP = """
CREATE OR REPLACE FUNCTION validate_financial_operation_accounting() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    operation_id_value uuid;
    quote_id_value uuid;
    operation_status text;
    assessment_status text;
    quote_operation_type text;
    quote_fee_amount numeric;
    quote_fee_usd numeric;
    reversal_journal_id uuid;
BEGIN
    IF TG_TABLE_NAME = 'financial_operations' THEN
        operation_id_value := NEW.id;
    ELSE
        operation_id_value := NEW.operation_id;
    END IF;
    SELECT status, quote_id
      INTO operation_status, quote_id_value
    FROM financial_operations
    WHERE id = operation_id_value;
    IF operation_status IS NULL THEN
        RETURN NEW;
    END IF;
    SELECT status INTO assessment_status
    FROM fee_assessments
    WHERE operation_id = operation_id_value;
    SELECT operation_type, platform_fee_amount, platform_fee_usd
      INTO quote_operation_type, quote_fee_amount, quote_fee_usd
    FROM transfer_quotes
    WHERE id = quote_id_value;
    IF quote_operation_type = 'withdrawal'
       AND quote_fee_amount = 0
       AND quote_fee_usd = 0 THEN
        IF assessment_status IS NOT NULL THEN
            RAISE EXCEPTION 'zero-fee withdrawal cannot have a fee assessment';
        END IF;
        IF EXISTS (
            SELECT 1 FROM financial_journals
            WHERE operation_id = operation_id_value
              AND journal_type = 'reservation'
              AND status = 'posted'
        ) THEN
            RAISE EXCEPTION 'zero-fee withdrawal cannot have a fee reservation';
        END IF;
        RETURN NEW;
    END IF;
    IF operation_status IN ('reserved', 'uncertain')
       AND assessment_status IS DISTINCT FROM 'reserved' THEN
        RAISE EXCEPTION 'reserved or uncertain operation requires a reserved fee';
    END IF;
    IF operation_status = 'succeeded' AND assessment_status = 'reversed' THEN
        SELECT reversal.id INTO reversal_journal_id
        FROM financial_journals AS reversal
        JOIN financial_journals AS original
          ON original.id = reversal.reversal_of_id
        WHERE reversal.operation_id = operation_id_value
          AND reversal.journal_type = 'reversal'
          AND reversal.status = 'posted'
          AND original.journal_type = 'accrual'
          AND original.status = 'posted';
        IF reversal_journal_id IS NULL THEN
            RAISE EXCEPTION 'succeeded operation with reversed fee requires its full reversal';
        END IF;
        PERFORM assert_fee_reversal_integrity(reversal_journal_id, FALSE);
    ELSIF operation_status = 'succeeded'
       AND (assessment_status IS NULL
            OR assessment_status NOT IN ('accrued', 'reconciled')) THEN
        RAISE EXCEPTION 'successful operation requires an accrued or validly reversed fee';
    END IF;
    IF operation_status IN ('failed', 'cancelled')
       AND (assessment_status IS NULL
            OR assessment_status NOT IN ('released', 'reversed', 'reconciled')) THEN
        RAISE EXCEPTION 'failed operation requires a released or reversed fee';
    END IF;
    IF operation_status IN ('reserved', 'uncertain')
       AND NOT EXISTS (
           SELECT 1 FROM financial_journals
           WHERE operation_id = operation_id_value
             AND journal_type = 'reservation'
             AND status = 'posted'
       ) THEN
        RAISE EXCEPTION 'reserved operation requires a posted reservation journal';
    END IF;
    RETURN NEW;
END;
$$;
"""


_ACCOUNTING_TRIGGER_DOWN = """
CREATE OR REPLACE FUNCTION validate_financial_operation_accounting() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    operation_id_value uuid;
    operation_status text;
    assessment_status text;
    reversal_journal_id uuid;
BEGIN
    IF TG_TABLE_NAME = 'financial_operations' THEN
        operation_id_value := NEW.id;
    ELSE
        operation_id_value := NEW.operation_id;
    END IF;
    SELECT status INTO operation_status
    FROM financial_operations
    WHERE id = operation_id_value;
    IF operation_status IS NULL THEN
        RETURN NEW;
    END IF;
    SELECT status INTO assessment_status
    FROM fee_assessments
    WHERE operation_id = operation_id_value;
    IF operation_status IN ('reserved', 'uncertain')
       AND assessment_status IS DISTINCT FROM 'reserved' THEN
        RAISE EXCEPTION 'reserved or uncertain operation requires a reserved fee';
    END IF;
    IF operation_status = 'succeeded' AND assessment_status = 'reversed' THEN
        SELECT reversal.id INTO reversal_journal_id
        FROM financial_journals AS reversal
        JOIN financial_journals AS original
          ON original.id = reversal.reversal_of_id
        WHERE reversal.operation_id = operation_id_value
          AND reversal.journal_type = 'reversal'
          AND reversal.status = 'posted'
          AND original.journal_type = 'accrual'
          AND original.status = 'posted';
        IF reversal_journal_id IS NULL THEN
            RAISE EXCEPTION 'succeeded operation with reversed fee requires its full reversal';
        END IF;
        PERFORM assert_fee_reversal_integrity(reversal_journal_id, FALSE);
    ELSIF operation_status = 'succeeded'
       AND (assessment_status IS NULL
            OR assessment_status NOT IN ('accrued', 'reconciled')) THEN
        RAISE EXCEPTION 'successful operation requires an accrued or validly reversed fee';
    END IF;
    IF operation_status IN ('failed', 'cancelled')
       AND (assessment_status IS NULL
            OR assessment_status NOT IN ('released', 'reversed', 'reconciled')) THEN
        RAISE EXCEPTION 'failed operation requires a released or reversed fee';
    END IF;
    IF operation_status IN ('reserved', 'uncertain')
       AND NOT EXISTS (
           SELECT 1 FROM financial_journals
           WHERE operation_id = operation_id_value
             AND journal_type = 'reservation'
             AND status = 'posted'
       ) THEN
        RAISE EXCEPTION 'reserved operation requires a posted reservation journal';
    END IF;
    RETURN NEW;
END;
$$;
"""


def upgrade() -> None:
    op.execute(_ACCOUNTING_TRIGGER_UP)


def downgrade() -> None:
    has_zero_fee_operations = op.get_bind().execute(
        sa.text(
            """
            SELECT EXISTS (
                SELECT 1
                FROM financial_operations AS operation
                JOIN transfer_quotes AS quote ON quote.id = operation.quote_id
                WHERE quote.operation_type = 'withdrawal'
                  AND quote.platform_fee_amount = 0
                  AND quote.platform_fee_usd = 0
            )
            """
        )
    ).scalar()
    if has_zero_fee_operations:
        raise RuntimeError(
            "Cannot restore fee accounting while zero-fee withdrawal operations exist"
        )
    op.execute(_ACCOUNTING_TRIGGER_DOWN)
