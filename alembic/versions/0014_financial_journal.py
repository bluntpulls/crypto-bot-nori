"""Add financial operations, fee assessments, and balanced journal postings.

Revision ID: 0014_financial_journal
Revises: 0013_transfer_quotes
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0014_financial_journal"
down_revision = "0013_transfer_quotes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "financial_operations",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("quote_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("operation_type", sa.String(length=24), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="reserved", nullable=False),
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
            ["quote_id", "operation_type"],
            ["transfer_quotes.id", "transfer_quotes.operation_type"],
            name="fk_financial_operation_quote_type",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("quote_id", name="uq_financial_operation_quote"),
        sa.UniqueConstraint("idempotency_key", name="uq_financial_operation_idempotency"),
        sa.CheckConstraint(
            "status IN ('reserved', 'uncertain', 'succeeded', 'failed', 'cancelled')",
            name="ck_financial_operation_status",
        ),
    )
    op.create_table(
        "financial_accounts",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("account_type", sa.String(length=32), nullable=False),
        sa.Column("wallet_id", sa.Integer(), nullable=True),
        sa.Column("network_id", sa.Integer(), nullable=False),
        sa.Column("asset_token_id", sa.Integer(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.true(), nullable=False),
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
            ["wallet_id"],
            ["wallets.id"],
            name="fk_financial_accounts_wallet_id_wallets",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["network_id"],
            ["supported_networks.id"],
            name="fk_financial_accounts_network_id_supported_networks",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["asset_token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_financial_account_asset_network",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "id",
            "network_id",
            "asset_token_id",
            name="uq_financial_account_identity",
        ),
        sa.CheckConstraint(
            "account_type IN "
            "('customer_wallet', 'customer_reserved', 'platform_fee_payable', "
            "'platform_revenue', 'treasury')",
            name="ck_financial_account_type",
        ),
        sa.CheckConstraint(
            "(account_type IN ('customer_wallet', 'customer_reserved') "
            "AND wallet_id IS NOT NULL) OR "
            "(account_type NOT IN ('customer_wallet', 'customer_reserved') "
            "AND wallet_id IS NULL)",
            name="ck_financial_account_wallet_owner",
        ),
    )
    op.create_index(
        "uq_financial_customer_wallet_asset",
        "financial_accounts",
        ["wallet_id", "account_type", "network_id", "asset_token_id"],
        unique=True,
        postgresql_where=sa.text(
            "account_type IN ('customer_wallet', 'customer_reserved')"
        ),
    )
    op.create_index(
        "uq_financial_system_account_asset",
        "financial_accounts",
        ["account_type", "network_id", "asset_token_id"],
        unique=True,
        postgresql_where=sa.text(
            "account_type NOT IN ('customer_wallet', 'customer_reserved')"
        ),
    )
    op.create_table(
        "financial_journals",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("operation_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("settlement_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("journal_type", sa.String(length=24), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=8), server_default="draft", nullable=False),
        sa.Column("reversal_of_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("posted_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["operation_id"],
            ["financial_operations.id"],
            name="fk_financial_journals_operation_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["reversal_of_id"],
            ["financial_journals.id"],
            name="fk_financial_journal_reversal",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("idempotency_key", name="uq_financial_journal_idempotency"),
        sa.UniqueConstraint("reversal_of_id", name="uq_financial_journal_reversal"),
        sa.CheckConstraint(
            "journal_type IN ('reservation', 'accrual', 'release', 'reversal', 'settlement')",
            name="ck_financial_journal_type",
        ),
        sa.CheckConstraint(
            "(journal_type = 'settlement' AND operation_id IS NULL AND settlement_id IS NOT NULL) "
            "OR (journal_type <> 'settlement' AND operation_id IS NOT NULL "
            "AND settlement_id IS NULL)",
            name="ck_financial_journal_reference",
        ),
        sa.CheckConstraint(
            "(journal_type = 'reversal' AND reversal_of_id IS NOT NULL) OR "
            "(journal_type <> 'reversal' AND reversal_of_id IS NULL)",
            name="ck_financial_journal_reversal_reference",
        ),
        sa.CheckConstraint(
            "(status = 'draft' AND posted_at IS NULL) OR "
            "(status = 'posted' AND posted_at IS NOT NULL)",
            name="ck_financial_journal_posted_at",
        ),
    )
    op.create_table(
        "financial_postings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("journal_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("account_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("side", sa.String(length=6), nullable=False),
        sa.Column("amount", sa.Numeric(36, 18), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["journal_id"],
            ["financial_journals.id"],
            name="fk_financial_postings_journal_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["financial_accounts.id"],
            name="fk_financial_postings_account_id",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("side IN ('debit', 'credit')", name="ck_financial_posting_side"),
        sa.CheckConstraint("amount > 0", name="ck_financial_posting_amount"),
    )
    op.create_table(
        "fee_assessments",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("operation_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("network_id", sa.Integer(), nullable=False),
        sa.Column("fee_token_id", sa.Integer(), nullable=False),
        sa.Column("fee_amount", sa.Numeric(36, 18), nullable=False),
        sa.Column("fee_usd_amount", sa.Numeric(36, 18), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="reserved", nullable=False),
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
            ["operation_id"],
            ["financial_operations.id"],
            name="fk_fee_assessment_operation_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["network_id"],
            ["supported_networks.id"],
            name="fk_fee_assessments_network_id_supported_networks",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["fee_token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_fee_assessment_asset_network",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("operation_id", name="uq_fee_assessment_operation"),
        sa.CheckConstraint(
            "fee_amount > 0 AND fee_usd_amount > 0",
            name="ck_fee_assessment_amount",
        ),
        sa.CheckConstraint(
            "status IN ('reserved', 'accrued', 'released', 'reversed', 'reconciled')",
            name="ck_fee_assessment_status",
        ),
    )
    op.create_index(
        "ix_financial_operations_status_created",
        "financial_operations",
        ["status", "created_at"],
    )
    op.create_index(
        "ix_fee_assessments_status_created",
        "fee_assessments",
        ["status", "created_at"],
    )
    op.execute(
        """
        CREATE FUNCTION guard_financial_journal() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            posting_count integer;
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'financial journals cannot be deleted';
            END IF;
            IF TG_OP = 'INSERT' THEN
                IF NEW.status <> 'draft' OR NEW.posted_at IS NOT NULL THEN
                    RAISE EXCEPTION 'journals must be created as drafts';
                END IF;
                RETURN NEW;
            END IF;
            IF OLD.status <> 'draft' THEN
                RAISE EXCEPTION 'posted financial journals are immutable';
            END IF;
            IF (to_jsonb(NEW) - 'status' - 'posted_at')
               IS DISTINCT FROM
               (to_jsonb(OLD) - 'status' - 'posted_at') THEN
                RAISE EXCEPTION 'financial journal identity is immutable';
            END IF;
            IF NEW.status = OLD.status THEN
                IF NEW.posted_at IS DISTINCT FROM OLD.posted_at THEN
                    RAISE EXCEPTION 'journal posting timestamp is immutable';
                END IF;
                RETURN NEW;
            END IF;
            IF NEW.status <> 'posted' OR NEW.posted_at IS NULL THEN
                RAISE EXCEPTION 'journal may only transition from draft to posted';
            END IF;
            SELECT count(*) INTO posting_count
            FROM financial_postings
            WHERE journal_id = NEW.id;
            IF posting_count < 2 THEN
                RAISE EXCEPTION 'posted journal requires at least two postings';
            END IF;
            IF EXISTS (
                SELECT accounts.network_id, accounts.asset_token_id
                FROM financial_postings AS postings
                JOIN financial_accounts AS accounts ON accounts.id = postings.account_id
                WHERE postings.journal_id = NEW.id
                GROUP BY accounts.network_id, accounts.asset_token_id
                HAVING
                    sum(CASE WHEN postings.side = 'debit' THEN postings.amount ELSE 0 END)
                    <>
                    sum(CASE WHEN postings.side = 'credit' THEN postings.amount ELSE 0 END)
            ) THEN
                RAISE EXCEPTION 'journal postings must balance per network and asset';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_financial_journal_guard
        BEFORE INSERT OR UPDATE OR DELETE ON financial_journals
        FOR EACH ROW EXECUTE FUNCTION guard_financial_journal();

        CREATE FUNCTION guard_financial_account() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'financial accounts cannot be deleted';
            END IF;
            IF (to_jsonb(NEW) - 'is_active' - 'updated_at')
               IS DISTINCT FROM
               (to_jsonb(OLD) - 'is_active' - 'updated_at') THEN
                RAISE EXCEPTION 'financial account identity is immutable';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_financial_account_guard
        BEFORE UPDATE OR DELETE ON financial_accounts
        FOR EACH ROW EXECUTE FUNCTION guard_financial_account();

        CREATE FUNCTION validate_financial_operation_quote() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            quote_status text;
        BEGIN
            SELECT status INTO quote_status
            FROM transfer_quotes
            WHERE id = NEW.quote_id;
            IF quote_status IS DISTINCT FROM 'confirmed' THEN
                RAISE EXCEPTION 'financial operations require a confirmed quote';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_financial_operation_quote
        BEFORE INSERT ON financial_operations
        FOR EACH ROW EXECUTE FUNCTION validate_financial_operation_quote();

        CREATE FUNCTION guard_financial_operation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'financial operations cannot be deleted';
            END IF;
            IF TG_OP = 'INSERT' THEN
                IF NEW.status <> 'reserved' THEN
                    RAISE EXCEPTION 'financial operations must start reserved';
                END IF;
                RETURN NEW;
            END IF;
            IF (to_jsonb(NEW) - 'status' - 'updated_at')
               IS DISTINCT FROM
               (to_jsonb(OLD) - 'status' - 'updated_at') THEN
                RAISE EXCEPTION 'financial operation identity is immutable';
            END IF;
            IF OLD.status = NEW.status THEN
                RETURN NEW;
            END IF;
            IF NOT (
                (OLD.status = 'reserved'
                 AND NEW.status IN ('uncertain', 'succeeded', 'failed', 'cancelled'))
                OR (OLD.status = 'uncertain' AND NEW.status IN ('succeeded', 'failed'))
            ) THEN
                RAISE EXCEPTION 'invalid financial operation status transition';
            END IF;
            NEW.updated_at = now();
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_financial_operation_guard
        BEFORE INSERT OR UPDATE OR DELETE ON financial_operations
        FOR EACH ROW EXECUTE FUNCTION guard_financial_operation();

        CREATE FUNCTION require_financial_operation_for_confirmed_quote() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.status = 'confirmed'
               AND NOT EXISTS (
                   SELECT 1 FROM financial_operations
                   WHERE quote_id = NEW.id
               ) THEN
                RAISE EXCEPTION 'confirmed quote requires a durable financial operation';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE CONSTRAINT TRIGGER trg_confirmed_quote_has_operation
        AFTER UPDATE ON transfer_quotes
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION require_financial_operation_for_confirmed_quote();

        CREATE FUNCTION guard_financial_posting() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            journal_status text;
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                RAISE EXCEPTION 'financial postings are append-only';
            END IF;
            SELECT status INTO journal_status
            FROM financial_journals
            WHERE id = NEW.journal_id
            FOR KEY SHARE;
            IF journal_status IS DISTINCT FROM 'draft' THEN
                RAISE EXCEPTION 'postings may only be added to draft journals';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_financial_posting_guard
        BEFORE INSERT OR UPDATE OR DELETE ON financial_postings
        FOR EACH ROW EXECUTE FUNCTION guard_financial_posting();

        CREATE FUNCTION guard_fee_assessment() RETURNS trigger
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
        CREATE TRIGGER trg_fee_assessment_guard
        BEFORE INSERT OR UPDATE OR DELETE ON fee_assessments
        FOR EACH ROW EXECUTE FUNCTION guard_fee_assessment();

        CREATE FUNCTION validate_fee_assessment_quote() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            operation_quote_id uuid;
            quote_fee_token_id integer;
            quote_network_id integer;
            quote_fee_amount numeric;
            quote_fee_usd numeric;
        BEGIN
            SELECT operations.quote_id INTO operation_quote_id
            FROM financial_operations AS operations
            WHERE operations.id = NEW.operation_id;
            SELECT quotes.fee_token_id, quotes.network_id,
                   quotes.platform_fee_amount, quotes.platform_fee_usd
            INTO quote_fee_token_id, quote_network_id, quote_fee_amount, quote_fee_usd
            FROM transfer_quotes AS quotes
            WHERE quotes.id = operation_quote_id;
            IF quote_fee_token_id IS NULL
               OR NEW.fee_token_id <> quote_fee_token_id
               OR NEW.network_id <> quote_network_id
               OR NEW.fee_amount <> quote_fee_amount
               OR NEW.fee_usd_amount <> quote_fee_usd THEN
                RAISE EXCEPTION 'fee assessment must match its immutable quote';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_fee_assessment_quote
        BEFORE INSERT ON fee_assessments
        FOR EACH ROW EXECUTE FUNCTION validate_fee_assessment_quote();

        CREATE FUNCTION validate_financial_operation_accounting() RETURNS trigger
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
        CREATE CONSTRAINT TRIGGER trg_operation_accounting_consistency
        AFTER INSERT OR UPDATE ON financial_operations
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION validate_financial_operation_accounting();
        CREATE CONSTRAINT TRIGGER trg_fee_accounting_consistency
        AFTER INSERT OR UPDATE ON fee_assessments
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION validate_financial_operation_accounting();
        """
    )


def downgrade() -> None:
    bind = op.get_bind()
    for table in (
        "financial_postings",
        "financial_journals",
        "fee_assessments",
        "financial_operations",
        "financial_accounts",
    ):
        has_rows = bind.execute(
            sa.text(f"SELECT EXISTS (SELECT 1 FROM {table})")
        ).scalar()
        if has_rows:
            raise RuntimeError(
                f"Cannot drop financial journal schema while {table} records exist"
            )

    op.execute("DROP TRIGGER trg_fee_assessment_guard ON fee_assessments")
    op.execute("DROP FUNCTION guard_fee_assessment()")
    op.execute("DROP TRIGGER trg_fee_assessment_quote ON fee_assessments")
    op.execute("DROP FUNCTION validate_fee_assessment_quote()")
    op.execute("DROP TRIGGER trg_fee_accounting_consistency ON fee_assessments")
    op.execute("DROP TRIGGER trg_operation_accounting_consistency ON financial_operations")
    op.execute("DROP FUNCTION validate_financial_operation_accounting()")
    op.execute(
        "DROP TRIGGER trg_confirmed_quote_has_operation ON transfer_quotes"
    )
    op.execute("DROP FUNCTION require_financial_operation_for_confirmed_quote()")
    op.execute("DROP TRIGGER trg_financial_operation_guard ON financial_operations")
    op.execute("DROP FUNCTION guard_financial_operation()")
    op.execute("DROP TRIGGER trg_financial_operation_quote ON financial_operations")
    op.execute("DROP FUNCTION validate_financial_operation_quote()")
    op.execute("DROP TRIGGER trg_financial_posting_guard ON financial_postings")
    op.execute("DROP FUNCTION guard_financial_posting()")
    op.execute("DROP TRIGGER trg_financial_account_guard ON financial_accounts")
    op.execute("DROP FUNCTION guard_financial_account()")
    op.execute("DROP TRIGGER trg_financial_journal_guard ON financial_journals")
    op.execute("DROP FUNCTION guard_financial_journal()")
    op.drop_index("ix_fee_assessments_status_created", table_name="fee_assessments")
    op.drop_index("ix_financial_operations_status_created", table_name="financial_operations")
    op.drop_table("fee_assessments")
    op.drop_table("financial_postings")
    op.drop_table("financial_journals")
    op.drop_index("uq_financial_system_account_asset", table_name="financial_accounts")
    op.drop_index("uq_financial_customer_wallet_asset", table_name="financial_accounts")
    op.drop_table("financial_accounts")
    op.drop_table("financial_operations")
