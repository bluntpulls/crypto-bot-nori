"""Add fail-closed TRON USDT withdrawal lifecycle records.

Revision ID: 0031_tron_usdt_withdrawals
Revises: 0030_internal_usdt_transfer
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0031_tron_usdt_withdrawals"
down_revision = "0030_internal_usdt_transfer"
branch_labels = None
depends_on = None

_STATES = (
    "'CREATED', 'QUOTED', 'AWAITING_CONFIRMATION', 'RESERVED', 'APPROVED', "
    "'SIGNING', 'SIGNED', 'SUBMITTED', 'CONFIRMING', 'COMPLETED', 'REJECTED', "
    "'EXPIRED', 'CANCELLED', 'FAILED', 'UNCERTAIN', 'MANUAL_REVIEW'"
)


def upgrade() -> None:
    op.drop_constraint("ck_financial_account_type", "financial_accounts", type_="check")
    op.create_check_constraint(
        "ck_financial_account_type",
        "financial_accounts",
        "account_type IN ('customer_wallet', 'customer_reserved', "
        "'platform_fee_payable', 'platform_revenue', 'treasury', "
        "'deposit_clearing', 'withdrawal_clearing')",
    )
    op.drop_constraint("ck_financial_journal_type", "financial_journals", type_="check")
    op.create_check_constraint(
        "ck_financial_journal_type",
        "financial_journals",
        "journal_type IN ('reservation', 'accrual', 'release', 'reversal', "
        "'settlement', 'deposit', 'deposit_reversal', 'internal_transfer', "
        "'withdrawal_reservation', 'withdrawal_release', 'withdrawal_settlement')",
    )

    op.create_table(
        "tron_withdrawal_intents",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("quote_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("operation_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("intent_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("resource_estimate", sa.JSON(), nullable=True),
        sa.Column("unsigned_transaction_hash", sa.String(length=64), nullable=True),
        sa.Column("transaction_id", sa.String(length=64), nullable=True),
        sa.Column("signed_transaction_hash", sa.String(length=64), nullable=True),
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
            ["quote_id"],
            ["transfer_quotes.id"],
            name="fk_tron_withdrawal_intent_quote",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["operation_id"],
            ["financial_operations.id"],
            name="fk_tron_withdrawal_intent_operation",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("quote_id", name="uq_tron_withdrawal_intent_quote"),
        sa.UniqueConstraint("operation_id", name="uq_tron_withdrawal_intent_operation"),
        sa.CheckConstraint(
            f"status IN ({_STATES})",
            name="ck_tron_withdrawal_intent_status",
        ),
        sa.CheckConstraint(
            "intent_fingerprint ~ '^[0-9a-f]{64}$'",
            name="ck_tron_withdrawal_intent_fingerprint",
        ),
        sa.CheckConstraint(
            "unsigned_transaction_hash IS NULL OR "
            "unsigned_transaction_hash ~ '^[0-9a-f]{64}$'",
            name="ck_tron_withdrawal_unsigned_hash",
        ),
        sa.CheckConstraint(
            "transaction_id IS NULL OR transaction_id ~ '^[0-9a-f]{64}$'",
            name="ck_tron_withdrawal_transaction_id",
        ),
        sa.CheckConstraint(
            "signed_transaction_hash IS NULL OR "
            "signed_transaction_hash ~ '^[0-9a-f]{64}$'",
            name="ck_tron_withdrawal_signed_hash",
        ),
    )
    op.create_index(
        "ix_tron_withdrawal_intents_status_updated",
        "tron_withdrawal_intents",
        ["status", "updated_at"],
    )
    op.create_index(
        "uq_tron_withdrawal_transaction_id",
        "tron_withdrawal_intents",
        ["transaction_id"],
        unique=True,
        postgresql_where=sa.text("transaction_id IS NOT NULL"),
    )
    op.create_table(
        "tron_withdrawal_audit_events",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("intent_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("from_state", sa.String(length=32), nullable=True),
        sa.Column("to_state", sa.String(length=32), nullable=False),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column("evidence_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["intent_id"],
            ["tron_withdrawal_intents.id"],
            name="fk_tron_withdrawal_audit_intent",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            f"from_state IS NULL OR from_state IN ({_STATES})",
            name="ck_tron_withdrawal_audit_from_state",
        ),
        sa.CheckConstraint(
            f"to_state IN ({_STATES})",
            name="ck_tron_withdrawal_audit_to_state",
        ),
        sa.CheckConstraint(
            "evidence_hash ~ '^[0-9a-f]{64}$'",
            name="ck_tron_withdrawal_audit_evidence_hash",
        ),
    )

    op.execute(
        """
        CREATE FUNCTION guard_tron_withdrawal_intent() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'TRON withdrawal intents cannot be deleted';
            END IF;
            IF TG_OP = 'INSERT' THEN
                IF NEW.status <> 'CREATED' THEN
                    RAISE EXCEPTION 'TRON withdrawal intents must start in CREATED';
                END IF;
                RETURN NEW;
            END IF;
            IF (to_jsonb(NEW) - 'status' - 'operation_id' - 'resource_estimate'
                - 'unsigned_transaction_hash' - 'transaction_id'
                - 'signed_transaction_hash' - 'updated_at')
               IS DISTINCT FROM
               (to_jsonb(OLD) - 'status' - 'operation_id' - 'resource_estimate'
                - 'unsigned_transaction_hash' - 'transaction_id'
                - 'signed_transaction_hash' - 'updated_at') THEN
                RAISE EXCEPTION 'TRON withdrawal intent identity is immutable';
            END IF;
            IF OLD.operation_id IS NOT NULL
               AND NEW.operation_id IS DISTINCT FROM OLD.operation_id THEN
                RAISE EXCEPTION 'TRON withdrawal operation identity is immutable';
            END IF;
            IF OLD.unsigned_transaction_hash IS NOT NULL
               AND NEW.unsigned_transaction_hash IS DISTINCT FROM OLD.unsigned_transaction_hash THEN
                RAISE EXCEPTION 'unsigned transaction commitment is immutable';
            END IF;
            IF OLD.transaction_id IS NOT NULL
               AND NEW.transaction_id IS DISTINCT FROM OLD.transaction_id THEN
                RAISE EXCEPTION 'TRON transaction identity is immutable';
            END IF;
            IF OLD.signed_transaction_hash IS NOT NULL
               AND NEW.signed_transaction_hash IS DISTINCT FROM OLD.signed_transaction_hash THEN
                RAISE EXCEPTION 'signed transaction commitment is immutable';
            END IF;
            IF OLD.status = NEW.status THEN
                RETURN NEW;
            END IF;
            IF NOT (
                (OLD.status = 'CREATED' AND NEW.status = 'QUOTED')
                OR (OLD.status = 'QUOTED' AND NEW.status = 'AWAITING_CONFIRMATION')
                OR (OLD.status = 'AWAITING_CONFIRMATION'
                 AND NEW.status IN ('RESERVED', 'REJECTED', 'EXPIRED', 'CANCELLED'))
                OR (OLD.status = 'RESERVED'
                 AND NEW.status IN ('APPROVED', 'FAILED', 'CANCELLED', 'MANUAL_REVIEW'))
                OR (OLD.status = 'APPROVED'
                 AND NEW.status IN ('SIGNING', 'FAILED', 'CANCELLED', 'MANUAL_REVIEW'))
                OR (OLD.status = 'SIGNING'
                 AND NEW.status IN ('SIGNED', 'FAILED', 'UNCERTAIN', 'MANUAL_REVIEW'))
                OR (OLD.status = 'SIGNED'
                 AND NEW.status IN ('SUBMITTED', 'UNCERTAIN', 'MANUAL_REVIEW'))
                OR (OLD.status = 'SUBMITTED'
                 AND NEW.status IN ('CONFIRMING', 'UNCERTAIN', 'MANUAL_REVIEW'))
                OR (OLD.status = 'CONFIRMING'
                 AND NEW.status IN ('COMPLETED', 'FAILED', 'UNCERTAIN', 'MANUAL_REVIEW'))
                OR (OLD.status = 'UNCERTAIN'
                 AND NEW.status IN ('CONFIRMING', 'COMPLETED', 'FAILED', 'MANUAL_REVIEW'))
                OR (OLD.status = 'MANUAL_REVIEW'
                 AND NEW.status IN ('CONFIRMING', 'COMPLETED', 'FAILED'))
            ) THEN
                RAISE EXCEPTION 'invalid TRON withdrawal state transition';
            END IF;
            IF NEW.status IN ('SIGNED', 'SUBMITTED', 'CONFIRMING', 'COMPLETED')
               AND (NEW.transaction_id IS NULL OR NEW.signed_transaction_hash IS NULL) THEN
                RAISE EXCEPTION 'signed withdrawal identity must be persisted first';
            END IF;
            NEW.updated_at = now();
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_tron_withdrawal_intent_guard
        BEFORE INSERT OR UPDATE OR DELETE ON tron_withdrawal_intents
        FOR EACH ROW EXECUTE FUNCTION guard_tron_withdrawal_intent();

        CREATE FUNCTION guard_tron_withdrawal_audit_event() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'TRON withdrawal audit events are append-only';
        END;
        $$;
        CREATE TRIGGER trg_tron_withdrawal_audit_append_only
        BEFORE UPDATE OR DELETE ON tron_withdrawal_audit_events
        FOR EACH ROW EXECUTE FUNCTION guard_tron_withdrawal_audit_event();

        CREATE FUNCTION require_tron_withdrawal_audit_event() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.status IS DISTINCT FROM OLD.status
               AND NOT EXISTS (
                   SELECT 1 FROM tron_withdrawal_audit_events
                   WHERE intent_id = NEW.id
                     AND from_state = OLD.status
                     AND to_state = NEW.status
               ) THEN
                RAISE EXCEPTION 'TRON withdrawal state change requires an audit event';
            END IF;
            RETURN NULL;
        END;
        $$;
        CREATE CONSTRAINT TRIGGER trg_tron_withdrawal_state_audit
        AFTER UPDATE ON tron_withdrawal_intents
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION require_tron_withdrawal_audit_event();
        """
    )


def downgrade() -> None:
    bind = op.get_bind()
    has_records = bind.scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM tron_withdrawal_intents) "
            "OR EXISTS (SELECT 1 FROM financial_journals "
            "WHERE journal_type IN ('withdrawal_reservation', "
            "'withdrawal_release', 'withdrawal_settlement'))"
        )
    )
    if has_records:
        raise RuntimeError(
            "Cannot downgrade TRON withdrawals while withdrawal records or accounting exist"
        )

    op.execute(
        """
        DROP TRIGGER trg_tron_withdrawal_state_audit ON tron_withdrawal_intents;
        DROP FUNCTION require_tron_withdrawal_audit_event();
        DROP TRIGGER trg_tron_withdrawal_audit_append_only ON tron_withdrawal_audit_events;
        DROP FUNCTION guard_tron_withdrawal_audit_event();
        DROP TRIGGER trg_tron_withdrawal_intent_guard ON tron_withdrawal_intents;
        DROP FUNCTION guard_tron_withdrawal_intent();
        """
    )
    op.drop_table("tron_withdrawal_audit_events")
    op.drop_index(
        "ix_tron_withdrawal_intents_status_updated",
        table_name="tron_withdrawal_intents",
    )
    op.drop_index(
        "uq_tron_withdrawal_transaction_id",
        table_name="tron_withdrawal_intents",
    )
    op.drop_table("tron_withdrawal_intents")
    op.drop_constraint("ck_financial_journal_type", "financial_journals", type_="check")
    op.create_check_constraint(
        "ck_financial_journal_type",
        "financial_journals",
        "journal_type IN ('reservation', 'accrual', 'release', 'reversal', "
        "'settlement', 'deposit', 'deposit_reversal', 'internal_transfer')",
    )
    op.drop_constraint("ck_financial_account_type", "financial_accounts", type_="check")
    op.create_check_constraint(
        "ck_financial_account_type",
        "financial_accounts",
        "account_type IN ('customer_wallet', 'customer_reserved', "
        "'platform_fee_payable', 'platform_revenue', 'treasury', "
        "'deposit_clearing')",
    )
