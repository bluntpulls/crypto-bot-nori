"""Guard TRON withdrawal transitions and require transition audit records.

Revision ID: 0033_tron_withdrawal_approval
Revises: 0032_tron_withdrawal_execution
"""

from __future__ import annotations

from alembic import op

revision = "0033_tron_withdrawal_approval"
down_revision = "0032_tron_withdrawal_execution"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE FUNCTION guard_tron_withdrawal_intent_transition() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.status <> 'CREATED'
                   OR NEW.operation_id IS NOT NULL
                   OR NEW.unsigned_transaction_hash IS NOT NULL
                   OR NEW.transaction_id IS NOT NULL
                   OR NEW.signed_transaction_hash IS NOT NULL THEN
                    RAISE EXCEPTION 'TRON withdrawal intents must start in CREATED';
                END IF;
                RETURN NEW;
            END IF;

            IF NEW.quote_id IS DISTINCT FROM OLD.quote_id
               OR NEW.intent_fingerprint IS DISTINCT FROM OLD.intent_fingerprint
               OR NEW.resource_estimate::jsonb IS DISTINCT FROM OLD.resource_estimate::jsonb
               OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
                RAISE EXCEPTION 'TRON withdrawal intent identity is immutable';
            END IF;
            IF OLD.operation_id IS NOT NULL
               AND NEW.operation_id IS DISTINCT FROM OLD.operation_id THEN
                RAISE EXCEPTION 'TRON withdrawal reservation identity is immutable';
            END IF;
            IF NEW.operation_id IS DISTINCT FROM OLD.operation_id
               AND (OLD.operation_id IS NOT NULL OR NEW.status <> 'RESERVED') THEN
                RAISE EXCEPTION 'reservation identity may only be set on RESERVED';
            END IF;
            IF (OLD.unsigned_transaction_hash IS NOT NULL
                AND NEW.unsigned_transaction_hash IS DISTINCT FROM OLD.unsigned_transaction_hash)
               OR (OLD.transaction_id IS NOT NULL
                   AND NEW.transaction_id IS DISTINCT FROM OLD.transaction_id)
               OR (OLD.signed_transaction_hash IS NOT NULL
                   AND NEW.signed_transaction_hash
                       IS DISTINCT FROM OLD.signed_transaction_hash) THEN
                RAISE EXCEPTION 'signed transaction identity is immutable';
            END IF;
            IF ((NEW.unsigned_transaction_hash IS DISTINCT FROM OLD.unsigned_transaction_hash)
                OR (NEW.transaction_id IS DISTINCT FROM OLD.transaction_id)
                OR (NEW.signed_transaction_hash IS DISTINCT FROM OLD.signed_transaction_hash))
               AND NEW.status <> 'SIGNED' THEN
                RAISE EXCEPTION 'transaction identity may only be set on SIGNED';
            END IF;

            IF NEW.status IS DISTINCT FROM OLD.status THEN
                IF NOT (
                    (OLD.status = 'CREATED' AND NEW.status = 'QUOTED')
                    OR (OLD.status = 'QUOTED' AND NEW.status = 'AWAITING_CONFIRMATION')
                    OR (OLD.status = 'AWAITING_CONFIRMATION'
                        AND NEW.status IN ('RESERVED', 'CANCELLED', 'EXPIRED', 'REJECTED'))
                    OR (OLD.status = 'RESERVED' AND NEW.status = 'APPROVED')
                    OR (OLD.status = 'APPROVED' AND NEW.status = 'SIGNING')
                    OR (OLD.status = 'SIGNING'
                        AND NEW.status IN ('SIGNED', 'UNCERTAIN', 'MANUAL_REVIEW'))
                    OR (OLD.status = 'SIGNED' AND NEW.status IN ('SUBMITTED', 'MANUAL_REVIEW'))
                    OR (OLD.status = 'SUBMITTED'
                        AND NEW.status IN ('CONFIRMING', 'UNCERTAIN', 'MANUAL_REVIEW'))
                    OR (OLD.status = 'CONFIRMING'
                        AND NEW.status IN ('COMPLETED', 'FAILED', 'MANUAL_REVIEW'))
                    OR (OLD.status = 'UNCERTAIN'
                        AND NEW.status IN ('CONFIRMING', 'MANUAL_REVIEW'))
                    OR (OLD.status = 'MANUAL_REVIEW' AND NEW.status = 'CONFIRMING')
                ) THEN
                    RAISE EXCEPTION 'invalid TRON withdrawal state transition';
                END IF;

                IF NEW.status IN ('RESERVED', 'APPROVED')
                   AND (
                       NEW.operation_id IS NULL
                       OR NOT EXISTS (
                           SELECT 1
                           FROM financial_operations AS operation
                           WHERE operation.id = NEW.operation_id
                             AND operation.quote_id = NEW.quote_id
                             AND operation.operation_type = 'withdrawal'
                             AND operation.status = 'reserved'
                       )
                   ) THEN
                    RAISE EXCEPTION 'reservation transition requires a reserved ledger operation';
                END IF;
                IF NEW.status IN ('RESERVED', 'APPROVED')
                   AND (
                       NOT EXISTS (
                           SELECT 1 FROM financial_journals
                           WHERE operation_id = NEW.operation_id
                             AND journal_type = 'withdrawal_reservation'
                             AND status = 'posted'
                       )
                       OR NOT EXISTS (
                           SELECT 1 FROM financial_journals
                           WHERE operation_id = NEW.operation_id
                             AND journal_type = 'reservation'
                             AND status = 'posted'
                       )
                       OR NOT EXISTS (
                           SELECT 1 FROM fee_assessments
                           WHERE operation_id = NEW.operation_id
                             AND status = 'reserved'
                       )
                   ) THEN
                    RAISE EXCEPTION
                        'reservation transition requires posted principal and fee reservations';
                END IF;
                IF NEW.status = 'SIGNED'
                   AND (
                       NEW.operation_id IS NULL
                       OR NEW.unsigned_transaction_hash IS NULL
                       OR NEW.transaction_id IS NULL
                       OR NEW.signed_transaction_hash IS NULL
                   ) THEN
                    RAISE EXCEPTION 'SIGNED requires durable transaction identity';
                END IF;
                IF NEW.status IN ('SUBMITTED', 'CONFIRMING', 'COMPLETED', 'FAILED')
                   AND NEW.transaction_id IS NULL THEN
                    RAISE EXCEPTION 'submitted withdrawal states require a transaction identity';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_tron_withdrawal_intent_transition
        BEFORE INSERT OR UPDATE ON tron_withdrawal_intents
        FOR EACH ROW EXECUTE FUNCTION guard_tron_withdrawal_intent_transition();

        CREATE FUNCTION verify_tron_withdrawal_transition_audit() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.status IS DISTINCT FROM OLD.status
               AND NOT EXISTS (
                   SELECT 1
                   FROM tron_withdrawal_audit_events AS audit
                   WHERE audit.intent_id = NEW.id
                     AND audit.from_state = OLD.status
                     AND audit.to_state = NEW.status
               ) THEN
                RAISE EXCEPTION 'TRON withdrawal transition requires an audit event';
            END IF;
            IF NEW.status = 'SIGNED'
               AND NOT EXISTS (
                   SELECT 1
                   FROM tron_withdrawal_signed_transactions AS signed
                   WHERE signed.intent_id = NEW.id
                     AND signed.transaction_id = NEW.transaction_id
                     AND signed.unsigned_transaction_hash = NEW.unsigned_transaction_hash
                     AND signed.signed_transaction_hash = NEW.signed_transaction_hash
               ) THEN
                RAISE EXCEPTION 'SIGNED withdrawal requires persisted signed bytes';
            END IF;
            IF NEW.status = 'SUBMITTED'
               AND NOT EXISTS (
                   SELECT 1
                   FROM tron_withdrawal_broadcast_attempts AS attempt
                   WHERE attempt.intent_id = NEW.id
                     AND attempt.transaction_id = NEW.transaction_id
               ) THEN
                RAISE EXCEPTION 'SUBMITTED withdrawal requires a durable broadcast attempt';
            END IF;
            IF NEW.status = 'COMPLETED'
               AND NOT EXISTS (
                   SELECT 1
                   FROM financial_operations AS operation
                   JOIN financial_journals AS journal
                     ON journal.operation_id = operation.id
                   WHERE operation.id = NEW.operation_id
                     AND operation.status = 'succeeded'
                     AND journal.journal_type = 'withdrawal_settlement'
                     AND journal.status = 'posted'
               ) THEN
                RAISE EXCEPTION 'COMPLETED withdrawal requires a posted settlement';
            END IF;
            IF NEW.status = 'FAILED'
               AND NOT EXISTS (
                   SELECT 1
                   FROM financial_operations AS operation
                   JOIN financial_journals AS journal
                     ON journal.operation_id = operation.id
                   WHERE operation.id = NEW.operation_id
                     AND operation.status = 'failed'
                     AND journal.journal_type = 'withdrawal_release'
                     AND journal.status = 'posted'
               ) THEN
                RAISE EXCEPTION 'FAILED withdrawal requires a posted reservation release';
            END IF;
            RETURN NULL;
        END;
        $$;
        CREATE CONSTRAINT TRIGGER trg_tron_withdrawal_transition_audit
        AFTER UPDATE ON tron_withdrawal_intents
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION verify_tron_withdrawal_transition_audit();
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TRIGGER trg_tron_withdrawal_transition_audit ON tron_withdrawal_intents;
        DROP FUNCTION verify_tron_withdrawal_transition_audit();
        DROP TRIGGER trg_tron_withdrawal_intent_transition ON tron_withdrawal_intents;
        DROP FUNCTION guard_tron_withdrawal_intent_transition();
        """
    )
