"""Enforce one valid original accrual and full reversals.

Revision ID: 0018_fee_accrual
Revises: 0017_treasury_settlement
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0018_fee_accrual"
down_revision = "0017_treasury_settlement"
branch_labels = None
depends_on = None


_ACCRUAL_VALIDATION = """
CREATE FUNCTION assert_fee_accrual_integrity(
    operation_id_value uuid,
    journal_id_value uuid,
    allow_draft_journal boolean
) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    assessment fee_assessments%ROWTYPE;
    journal financial_journals%ROWTYPE;
    posting_count integer;
    debit_count integer;
    credit_count integer;
    debit_amount numeric;
    credit_amount numeric;
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'fee accrual writes require READ COMMITTED isolation';
    END IF;
    SELECT * INTO assessment
    FROM fee_assessments
    WHERE operation_id = operation_id_value
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'fee accrual requires an assessment';
    END IF;

    IF journal_id_value IS NULL THEN
        SELECT * INTO journal
        FROM financial_journals
        WHERE operation_id = operation_id_value
          AND journal_type = 'accrual';
    ELSE
        SELECT * INTO journal
        FROM financial_journals
        WHERE id = journal_id_value;
    END IF;
    IF NOT FOUND
       OR journal.operation_id IS DISTINCT FROM operation_id_value
       OR journal.journal_type <> 'accrual'
       OR (
           journal.status <> 'posted'
           AND NOT (allow_draft_journal AND journal.status = 'draft')
       ) THEN
        RAISE EXCEPTION 'fee assessment requires one posted original accrual journal';
    END IF;

    SELECT count(*),
           count(*) FILTER (
               WHERE postings.side = 'debit'
                 AND accounts.account_type = 'customer_reserved'
                 AND accounts.network_id = assessment.network_id
                 AND accounts.asset_token_id = assessment.fee_token_id
           ),
           count(*) FILTER (
               WHERE postings.side = 'credit'
                 AND accounts.account_type = 'platform_fee_payable'
                 AND accounts.network_id = assessment.network_id
                 AND accounts.asset_token_id = assessment.fee_token_id
           ),
           coalesce(sum(postings.amount) FILTER (
               WHERE postings.side = 'debit'
                 AND accounts.account_type = 'customer_reserved'
                 AND accounts.network_id = assessment.network_id
                 AND accounts.asset_token_id = assessment.fee_token_id
           ), 0),
           coalesce(sum(postings.amount) FILTER (
               WHERE postings.side = 'credit'
                 AND accounts.account_type = 'platform_fee_payable'
                 AND accounts.network_id = assessment.network_id
                 AND accounts.asset_token_id = assessment.fee_token_id
           ), 0)
    INTO posting_count, debit_count, credit_count, debit_amount, credit_amount
    FROM financial_postings AS postings
    JOIN financial_accounts AS accounts ON accounts.id = postings.account_id
    WHERE postings.journal_id = journal.id;

    IF posting_count <> 2
       OR debit_count <> 1
       OR credit_count <> 1
       OR debit_amount <> assessment.fee_amount
       OR credit_amount <> assessment.fee_amount THEN
        RAISE EXCEPTION 'original accrual must post the exact assessed fee';
    END IF;
END;
$$;

CREATE FUNCTION assert_fee_reversal_integrity(
    reversal_journal_id_value uuid,
    allow_draft_journal boolean
) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    reversal financial_journals%ROWTYPE;
    original financial_journals%ROWTYPE;
    assessment_status text;
    has_mismatch boolean;
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'fee reversal writes require READ COMMITTED isolation';
    END IF;
    SELECT * INTO reversal
    FROM financial_journals
    WHERE id = reversal_journal_id_value;
    IF NOT FOUND
       OR reversal.journal_type <> 'reversal'
       OR reversal.reversal_of_id IS NULL
       OR (
           reversal.status <> 'posted'
           AND NOT (allow_draft_journal AND reversal.status = 'draft')
       ) THEN
        RAISE EXCEPTION 'reversal journal identity or status is invalid';
    END IF;

    SELECT * INTO original
    FROM financial_journals
    WHERE id = reversal.reversal_of_id
    FOR UPDATE;
    IF NOT FOUND
       OR original.journal_type NOT IN ('reservation', 'accrual', 'release')
       OR original.status <> 'posted'
       OR original.operation_id IS DISTINCT FROM reversal.operation_id THEN
        RAISE EXCEPTION 'a reversal must reference a posted original journal';
    END IF;

    IF original.journal_type = 'accrual' THEN
        PERFORM assert_fee_accrual_integrity(
            original.operation_id,
            original.id,
            FALSE
        );
        IF EXISTS (
            SELECT 1
            FROM treasury_settlement_items AS items
            JOIN fee_assessments AS fees
              ON fees.id = items.fee_assessment_id
            WHERE fees.operation_id = original.operation_id
        ) THEN
            RAISE EXCEPTION
                'settled fee accruals require a separate compensating workflow';
        END IF;
        SELECT status INTO assessment_status
        FROM fee_assessments
        WHERE operation_id = original.operation_id
        FOR UPDATE;
        IF (allow_draft_journal AND assessment_status <> 'accrued')
           OR (
               NOT allow_draft_journal
               AND assessment_status NOT IN ('accrued', 'reversed', 'reconciled')
           ) THEN
            RAISE EXCEPTION 'only an accrued fee may be reversed';
        END IF;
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
        WHERE journal_id = reversal.id
        GROUP BY account_id, side
    )
    SELECT EXISTS (
        SELECT 1
        FROM expected
        FULL OUTER JOIN actual USING (account_id, side)
        WHERE expected.amount IS DISTINCT FROM actual.amount
    )
    INTO has_mismatch;

    IF has_mismatch THEN
        RAISE EXCEPTION 'reversal postings must exactly reverse the original accrual';
    END IF;
END;
$$;

CREATE FUNCTION validate_fee_journal_integrity() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.status = 'draft' AND NEW.status = 'posted' THEN
        IF NEW.journal_type = 'accrual' THEN
            PERFORM assert_fee_accrual_integrity(NEW.operation_id, NEW.id, TRUE);
        ELSIF NEW.journal_type = 'reversal' THEN
            PERFORM assert_fee_reversal_integrity(NEW.id, TRUE);
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_financial_journal_fee_integrity
BEFORE UPDATE ON financial_journals
FOR EACH ROW EXECUTE FUNCTION validate_fee_journal_integrity();
"""

_FEE_ASSESSMENT_GUARD_UP = """
CREATE OR REPLACE FUNCTION guard_fee_assessment() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    required_journal_type text;
    accrual_journal_id uuid;
    reversal_journal_id uuid;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'fee assessments cannot be deleted';
    END IF;
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'reserved' THEN
            RAISE EXCEPTION 'fee assessments must start reserved';
        END IF;
        RETURN NEW;
    END IF;
    IF (to_jsonb(NEW) - 'status' - 'updated_at')
       IS DISTINCT FROM
       (to_jsonb(OLD) - 'status' - 'updated_at') THEN
        RAISE EXCEPTION 'fee assessment identity is immutable';
    END IF;
    IF OLD.status = NEW.status THEN
        RETURN NEW;
    END IF;
    IF NOT (
        (OLD.status = 'reserved' AND NEW.status IN ('accrued', 'released'))
        OR (OLD.status = 'accrued' AND NEW.status IN ('reversed', 'reconciled'))
        OR (OLD.status = 'reversed' AND NEW.status = 'reconciled')
    ) THEN
        RAISE EXCEPTION 'invalid fee assessment status transition';
    END IF;

    IF NEW.status = 'accrued' THEN
        PERFORM assert_fee_accrual_integrity(NEW.operation_id, NULL, FALSE);
    ELSIF NEW.status = 'reversed' THEN
        SELECT original.id INTO accrual_journal_id
        FROM financial_journals AS original
        WHERE original.operation_id = NEW.operation_id
          AND original.journal_type = 'accrual'
          AND original.status = 'posted';
        SELECT reversal.id INTO reversal_journal_id
        FROM financial_journals AS reversal
        WHERE reversal.reversal_of_id = accrual_journal_id
          AND reversal.journal_type = 'reversal'
          AND reversal.status = 'posted';
        IF accrual_journal_id IS NULL OR reversal_journal_id IS NULL THEN
            RAISE EXCEPTION 'reversed fee requires a posted full reversal journal';
        END IF;
        PERFORM assert_fee_reversal_integrity(reversal_journal_id, FALSE);
    ELSIF NEW.status = 'reconciled' THEN
        IF OLD.status = 'accrued' THEN
            PERFORM assert_fee_accrual_integrity(NEW.operation_id, NULL, FALSE);
        ELSE
            SELECT reversal.id INTO reversal_journal_id
            FROM financial_journals AS reversal
            JOIN financial_journals AS original
              ON original.id = reversal.reversal_of_id
            WHERE original.operation_id = NEW.operation_id
              AND original.journal_type = 'accrual'
              AND reversal.journal_type = 'reversal'
              AND reversal.status = 'posted';
            IF reversal_journal_id IS NULL THEN
                RAISE EXCEPTION 'reconciled reversed fee requires its posted reversal';
            END IF;
            PERFORM assert_fee_reversal_integrity(reversal_journal_id, FALSE);
        END IF;
    END IF;

    IF NEW.status IN ('accrued', 'released', 'reversed') THEN
        required_journal_type := CASE NEW.status
            WHEN 'accrued' THEN 'accrual'
            WHEN 'released' THEN 'release'
            WHEN 'reversed' THEN 'reversal'
        END;
        IF NEW.status = 'reversed' THEN
            IF NOT EXISTS (
                SELECT 1 FROM financial_journals AS reversal
                JOIN financial_journals AS original
                  ON original.id = reversal.reversal_of_id
                WHERE reversal.operation_id = NEW.operation_id
                  AND reversal.journal_type = required_journal_type
                  AND reversal.status = 'posted'
                  AND original.journal_type = 'accrual'
                  AND original.status = 'posted'
            ) THEN
                RAISE EXCEPTION 'fee transition requires its posted full-reversal journal';
            END IF;
        ELSIF NOT EXISTS (
            SELECT 1 FROM financial_journals
            WHERE operation_id = NEW.operation_id
              AND journal_type = required_journal_type
              AND status = 'posted'
        ) THEN
            RAISE EXCEPTION 'fee transition requires its posted journal';
        END IF;
    END IF;
    NEW.updated_at = now();
    RETURN NEW;
END;
$$;
"""

_FEE_ASSESSMENT_GUARD_DOWN = """
CREATE OR REPLACE FUNCTION guard_fee_assessment() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    required_journal_type text;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'fee assessments cannot be deleted';
    END IF;
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'reserved' THEN
            RAISE EXCEPTION 'fee assessments must start reserved';
        END IF;
        RETURN NEW;
    END IF;
    IF (to_jsonb(NEW) - 'status' - 'updated_at')
       IS DISTINCT FROM
       (to_jsonb(OLD) - 'status' - 'updated_at') THEN
        RAISE EXCEPTION 'fee assessment identity is immutable';
    END IF;
    IF OLD.status = NEW.status THEN
        RETURN NEW;
    END IF;
    IF NOT (
        (OLD.status = 'reserved' AND NEW.status IN ('accrued', 'released', 'reversed'))
        OR (OLD.status = 'accrued' AND NEW.status IN ('reversed', 'reconciled'))
        OR (OLD.status = 'reversed' AND NEW.status = 'reconciled')
    ) THEN
        RAISE EXCEPTION 'invalid fee assessment status transition';
    END IF;
    IF NEW.status IN ('accrued', 'released', 'reversed') THEN
        required_journal_type := CASE NEW.status
            WHEN 'accrued' THEN 'accrual'
            WHEN 'released' THEN 'release'
            WHEN 'reversed' THEN 'reversal'
        END;
        IF NOT EXISTS (
            SELECT 1 FROM financial_journals
            WHERE operation_id = NEW.operation_id
              AND journal_type = required_journal_type
              AND status = 'posted'
        ) THEN
            RAISE EXCEPTION 'fee transition requires its posted journal';
        END IF;
    END IF;
    NEW.updated_at = now();
    RETURN NEW;
END;
$$;
"""

_OPERATION_ACCOUNTING_UP = """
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

_OPERATION_ACCOUNTING_DOWN = """
CREATE OR REPLACE FUNCTION validate_financial_operation_accounting() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    operation_id_value uuid;
    operation_status text;
    assessment_status text;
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
    IF operation_status = 'succeeded'
       AND (assessment_status IS NULL
            OR assessment_status NOT IN ('accrued', 'reconciled')) THEN
        RAISE EXCEPTION 'successful operation requires an accrued fee';
    END IF;
    IF operation_status IN ('failed', 'cancelled')
       AND (assessment_status IS NULL
            OR assessment_status NOT IN ('released', 'reversed', 'reconciled')) THEN
        RAISE EXCEPTION 'failed operation requires a released fee';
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

_SETTLEMENT_FEE_REVERSAL_GUARD = """
CREATE FUNCTION guard_settlement_fee_reversal() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    operation_id_value uuid;
BEGIN
    SELECT operation_id INTO operation_id_value
    FROM fee_assessments
    WHERE id = NEW.fee_assessment_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'settlement item requires an existing fee assessment';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM financial_journals AS reversal
        JOIN financial_journals AS original
          ON original.id = reversal.reversal_of_id
        WHERE original.operation_id = operation_id_value
          AND original.journal_type = 'accrual'
          AND original.status = 'posted'
          AND reversal.journal_type = 'reversal'
          AND reversal.status = 'posted'
    ) THEN
        RAISE EXCEPTION
            'reversed fee accruals cannot be added to a treasury settlement';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_z_treasury_settlement_fee_reversal_guard
BEFORE INSERT OR UPDATE ON treasury_settlement_items
FOR EACH ROW EXECUTE FUNCTION guard_settlement_fee_reversal();
"""


def upgrade() -> None:
    bind = op.get_bind()
    has_duplicate_accruals = bind.execute(
        sa.text(
            """
            SELECT EXISTS (
                SELECT operation_id
                FROM financial_journals
                WHERE journal_type = 'accrual'
                GROUP BY operation_id
                HAVING count(*) > 1
            )
            """
        )
    ).scalar()
    if has_duplicate_accruals:
        raise RuntimeError(
            "Cannot enforce unique fee accruals while duplicate accrual journals exist"
        )

    op.create_index(
        "uq_financial_journal_original_accrual",
        "financial_journals",
        ["operation_id"],
        unique=True,
        postgresql_where=sa.text("journal_type = 'accrual'"),
    )
    op.execute(_ACCRUAL_VALIDATION)
    op.execute(_FEE_ASSESSMENT_GUARD_UP)
    op.execute(_OPERATION_ACCOUNTING_UP)
    op.execute(_SETTLEMENT_FEE_REVERSAL_GUARD)
    op.execute(
        """
        DO $$
        DECLARE
            assessment_row record;
            journal_id_value uuid;
            invalid_posted_accrual boolean;
        BEGIN
            SELECT EXISTS (
                SELECT 1
                FROM financial_journals AS journals
                LEFT JOIN fee_assessments AS fees
                  ON fees.operation_id = journals.operation_id
                WHERE journals.journal_type = 'accrual'
                  AND journals.status = 'posted'
                  AND (
                      fees.id IS NULL
                      OR fees.status NOT IN ('accrued', 'reversed', 'reconciled')
                  )
            ) INTO invalid_posted_accrual;
            IF invalid_posted_accrual THEN
                RAISE EXCEPTION 'posted accrual journal has no matching accrued fee assessment';
            END IF;

            FOR assessment_row IN
                SELECT operation_id, status
                FROM fee_assessments
                WHERE status IN ('accrued', 'reversed', 'reconciled')
            LOOP
                PERFORM assert_fee_accrual_integrity(
                    assessment_row.operation_id,
                    NULL,
                    FALSE
                );
                SELECT id INTO journal_id_value
                FROM financial_journals AS reversal
                JOIN financial_journals AS original
                  ON original.id = reversal.reversal_of_id
                WHERE reversal.operation_id = assessment_row.operation_id
                  AND original.journal_type = 'accrual'
                  AND reversal.journal_type = 'reversal'
                  AND reversal.status = 'posted';
                IF assessment_row.status = 'reversed' AND journal_id_value IS NULL THEN
                    RAISE EXCEPTION 'reversed fee assessment has no posted reversal journal';
                END IF;
                IF journal_id_value IS NOT NULL THEN
                    PERFORM assert_fee_reversal_integrity(journal_id_value, FALSE);
                END IF;
                journal_id_value := NULL;
            END LOOP;

            FOR journal_id_value IN
                SELECT id
                FROM financial_journals
                WHERE journal_type = 'reversal'
                  AND status = 'posted'
            LOOP
                PERFORM assert_fee_reversal_integrity(journal_id_value, FALSE);
            END LOOP;
        END;
        $$;
        """
    )


def downgrade() -> None:
    bind = op.get_bind()
    has_fee_journals = bind.execute(
        sa.text(
            """
            SELECT EXISTS (
                SELECT 1 FROM financial_journals
                WHERE journal_type IN ('accrual', 'reversal')
            )
            """
        )
    ).scalar()
    if has_fee_journals:
        raise RuntimeError(
            "Cannot downgrade fee accrual integrity while accrual or reversal journals exist"
        )

    op.execute(
        "DROP TRIGGER trg_financial_journal_fee_integrity ON financial_journals"
    )
    op.execute(
        "DROP TRIGGER trg_z_treasury_settlement_fee_reversal_guard "
        "ON treasury_settlement_items"
    )
    op.execute("DROP FUNCTION guard_settlement_fee_reversal()")
    op.execute("DROP FUNCTION validate_fee_journal_integrity()")
    op.execute(_FEE_ASSESSMENT_GUARD_DOWN)
    op.execute(_OPERATION_ACCOUNTING_DOWN)
    op.execute("DROP FUNCTION assert_fee_reversal_integrity(uuid, boolean)")
    op.execute("DROP FUNCTION assert_fee_accrual_integrity(uuid, uuid, boolean)")
    op.drop_index(
        "uq_financial_journal_original_accrual",
        table_name="financial_journals",
    )
