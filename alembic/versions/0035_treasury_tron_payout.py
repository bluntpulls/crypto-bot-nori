"""Bind TRON Treasury payout sources to two-person Treasury approval.

Revision ID: 0035_treasury_tron_payout
Revises: 0034_bingx_payout
"""

from __future__ import annotations

from alembic import op

revision = "0035_treasury_tron_payout"
down_revision = "0034_bingx_payout"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE treasury_tron_payout_executions (
            id uuid PRIMARY KEY,
            fee_payout_id uuid NOT NULL UNIQUE
                REFERENCES fee_payouts(id) ON DELETE RESTRICT,
            treasury_intent_id uuid NOT NULL UNIQUE
                REFERENCES treasury_settlement_intents(id) ON DELETE RESTRICT,
            source_fingerprint varchar(64) NOT NULL
                CHECK (source_fingerprint ~ '^[0-9a-f]{64}$'),
            status varchar(24) NOT NULL DEFAULT 'awaiting_approval'
                CHECK (status IN (
                    'awaiting_approval', 'approved', 'blocked',
                    'cancelled', 'expired', 'manual_review'
                )),
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX ix_treasury_tron_payout_execution_status_updated
            ON treasury_tron_payout_executions (status, updated_at);

        CREATE TABLE treasury_tron_payout_audit_events (
            id uuid PRIMARY KEY,
            execution_id uuid NOT NULL
                REFERENCES treasury_tron_payout_executions(id) ON DELETE RESTRICT,
            from_state varchar(24)
                CHECK (from_state IS NULL OR from_state IN (
                    'awaiting_approval', 'approved', 'blocked',
                    'cancelled', 'expired', 'manual_review'
                )),
            to_state varchar(24) NOT NULL CHECK (to_state IN (
                'awaiting_approval', 'approved', 'blocked',
                'cancelled', 'expired', 'manual_review'
            )),
            event_type varchar(32) NOT NULL CHECK (event_type IN (
                'source_registered', 'approval_satisfied',
                'approval_revoked', 'approval_expired',
                'source_cancelled', 'execution_blocked'
            )),
            actor_identity varchar(128) NOT NULL
                CHECK (length(trim(actor_identity)) > 0),
            evidence_hash varchar(64) NOT NULL
                CHECK (evidence_hash ~ '^[0-9a-f]{64}$'),
            idempotency_key varchar(128) NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT uq_treasury_tron_payout_audit_idempotency
                UNIQUE (execution_id, idempotency_key)
        );

        CREATE FUNCTION guard_treasury_tron_payout_execution() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.status <> 'awaiting_approval'
                   OR NOT EXISTS (
                       SELECT 1
                       FROM fee_payouts AS payout
                       JOIN fee_payout_outbox AS outbox
                         ON outbox.payout_id = payout.id
                       JOIN treasury_settlement_intents AS treasury_intent
                         ON treasury_intent.id = NEW.treasury_intent_id
                       JOIN bingx_payout_destination_versions AS destination
                         ON destination.id = payout.destination_version_id
                       JOIN supported_networks AS network
                         ON network.id = destination.network_id
                       JOIN supported_tokens AS token
                         ON token.id = destination.asset_token_id
                        AND token.network_id = destination.network_id
                       WHERE payout.id = NEW.fee_payout_id
                         AND payout.status = 'queued'
                         AND payout.intent_fingerprint IS NOT NULL
                         AND outbox.status = 'blocked'
                         AND destination.status = 'active'
                         AND destination.exchange = 'bingx'
                         AND treasury_intent.status = 'awaiting_approval'
                         AND treasury_intent.network_id = destination.network_id
                         AND treasury_intent.asset_token_id = destination.asset_token_id
                         AND treasury_intent.destination_address = destination.destination_address
                         AND treasury_intent.amount_base_units = payout.amount_base_units
                         AND network.key = 'tron_mainnet'
                         AND network.is_active IS FALSE
                         AND token.symbol = 'USDT'
                         AND token.kind = 'trc20'
                         AND token.decimals = 6
                         AND token.contract_address = 'TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t'
                         AND token.is_active IS FALSE
                   ) THEN
                    RAISE EXCEPTION
                        'Treasury TRON payout must bind to an awaiting, blocked Mainnet payout';
                END IF;
                RETURN NEW;
            END IF;

            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'Treasury TRON payout execution history is immutable';
            END IF;
            IF ROW(
                NEW.id, NEW.fee_payout_id, NEW.treasury_intent_id,
                NEW.source_fingerprint, NEW.created_at
            ) IS DISTINCT FROM ROW(
                OLD.id, OLD.fee_payout_id, OLD.treasury_intent_id,
                OLD.source_fingerprint, OLD.created_at
            ) THEN
                RAISE EXCEPTION 'Treasury TRON payout source identity is immutable';
            END IF;
            IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
                (OLD.status = 'awaiting_approval'
                    AND NEW.status IN ('approved', 'blocked', 'cancelled',
                                       'expired', 'manual_review'))
                OR (OLD.status = 'approved'
                    AND NEW.status IN ('awaiting_approval', 'blocked',
                                       'cancelled', 'manual_review'))
                OR (OLD.status = 'expired' AND NEW.status = 'cancelled')
                OR (OLD.status = 'blocked' AND NEW.status = 'manual_review')
            ) THEN
                RAISE EXCEPTION 'Invalid Treasury TRON payout state transition';
            END IF;
            IF NEW.status = 'approved'
               AND NOT EXISTS (
                   SELECT 1
                   FROM treasury_settlement_intents AS intent
                   JOIN treasury_approval_policies AS policy
                     ON policy.treasury_account_id = intent.treasury_account_id
                    AND policy.status = 'active'
                   WHERE intent.id = NEW.treasury_intent_id
                     AND intent.status = 'approved'
                     AND (
                         (NOT policy.requires_two_approvers AND EXISTS (
                             SELECT 1
                             FROM treasury_settlement_approvals AS approval
                             WHERE approval.intent_id = intent.id
                               AND approval.status = 'granted'
                               AND approval.revoked_at IS NULL
                               AND approval.approval_expires_at > statement_timestamp()
                               AND approval.intent_fingerprint = intent.intent_fingerprint
                         ))
                         OR (
                             policy.requires_two_approvers
                             AND intent.owner_identity NOT IN (
                                 SELECT approval.actor_identity
                                 FROM treasury_settlement_approvals AS approval
                                 WHERE approval.intent_id = intent.id
                                   AND approval.status = 'granted'
                                   AND approval.revoked_at IS NULL
                                   AND approval.approval_expires_at > statement_timestamp()
                                   AND approval.intent_fingerprint = intent.intent_fingerprint
                             )
                             AND (
                                 SELECT count(DISTINCT approval.actor_identity)
                                 FROM treasury_settlement_approvals AS approval
                                 WHERE approval.intent_id = intent.id
                                   AND approval.status = 'granted'
                                   AND approval.revoked_at IS NULL
                                   AND approval.approval_expires_at > statement_timestamp()
                                   AND approval.intent_fingerprint = intent.intent_fingerprint
                             ) >= 2
                         )
                     )
               ) THEN
                RAISE EXCEPTION
                    'Treasury payout approval requires current Treasury approvals';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_treasury_tron_payout_execution
        BEFORE INSERT OR UPDATE OR DELETE ON treasury_tron_payout_executions
        FOR EACH ROW EXECUTE FUNCTION guard_treasury_tron_payout_execution();

        CREATE FUNCTION guard_treasury_tron_payout_audit() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                RAISE EXCEPTION 'Treasury TRON payout audit history is append-only';
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM treasury_tron_payout_executions AS execution
                WHERE execution.id = NEW.execution_id
            ) THEN
                RAISE EXCEPTION 'Treasury TRON payout source was not found';
            END IF;
            IF NOT (
                (NEW.event_type = 'source_registered'
                    AND NEW.from_state IS NULL
                    AND NEW.to_state = 'awaiting_approval')
                OR (NEW.event_type = 'approval_satisfied'
                    AND NEW.from_state = 'awaiting_approval'
                    AND NEW.to_state = 'approved')
                OR (NEW.event_type = 'approval_revoked'
                    AND NEW.from_state = 'approved'
                    AND NEW.to_state = 'awaiting_approval')
                OR (NEW.event_type = 'approval_expired'
                    AND NEW.from_state = 'awaiting_approval'
                    AND NEW.to_state = 'expired')
                OR (NEW.event_type = 'source_cancelled'
                    AND NEW.from_state IN ('awaiting_approval', 'approved', 'expired')
                    AND NEW.to_state = 'cancelled')
                OR (NEW.event_type = 'execution_blocked'
                    AND NEW.to_state = 'blocked')
            ) THEN
                RAISE EXCEPTION 'Treasury TRON payout audit event does not match its transition';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_treasury_tron_payout_audit
        BEFORE INSERT OR UPDATE OR DELETE ON treasury_tron_payout_audit_events
        FOR EACH ROW EXECUTE FUNCTION guard_treasury_tron_payout_audit();

        CREATE FUNCTION verify_treasury_tron_payout_transition_audit() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NOT EXISTS (
                    SELECT 1
                    FROM treasury_tron_payout_audit_events AS audit
                    WHERE audit.execution_id = NEW.id
                      AND audit.from_state IS NULL
                      AND audit.to_state = NEW.status
                      AND audit.event_type = 'source_registered'
                ) THEN
                    RAISE EXCEPTION
                        'Treasury TRON payout source creation requires an audit event';
                END IF;
                RETURN NULL;
            END IF;
            IF NEW.status IS DISTINCT FROM OLD.status
               AND NOT EXISTS (
                   SELECT 1
                   FROM treasury_tron_payout_audit_events AS audit
                   WHERE audit.execution_id = NEW.id
                     AND audit.from_state = OLD.status
                     AND audit.to_state = NEW.status
               ) THEN
                RAISE EXCEPTION
                    'Treasury TRON payout state transition requires an audit event';
            END IF;
            RETURN NULL;
        END;
        $$;
        CREATE CONSTRAINT TRIGGER trg_treasury_tron_payout_transition_audit
        AFTER INSERT OR UPDATE ON treasury_tron_payout_executions
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION verify_treasury_tron_payout_transition_audit();

        CREATE FUNCTION guard_fee_payout_with_treasury_tron_execution() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.status = 'queued' AND NEW.status = 'cancelled'
               AND EXISTS (
                   SELECT 1 FROM treasury_tron_payout_executions AS execution
                   WHERE execution.fee_payout_id = OLD.id
                     AND execution.status <> 'cancelled'
               ) THEN
                RAISE EXCEPTION
                    'Cancel the linked Treasury TRON payout before cancelling its fee payout';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_fee_payout_with_treasury_tron_execution
        BEFORE UPDATE OF status ON fee_payouts
        FOR EACH ROW EXECUTE FUNCTION guard_fee_payout_with_treasury_tron_execution();
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM treasury_tron_payout_executions) THEN
                RAISE EXCEPTION
                    'Cannot downgrade while Treasury TRON payout approval history exists';
            END IF;
        END;
        $$;
        DROP TRIGGER trg_fee_payout_with_treasury_tron_execution ON fee_payouts;
        DROP FUNCTION guard_fee_payout_with_treasury_tron_execution();
        DROP TRIGGER trg_treasury_tron_payout_transition_audit
            ON treasury_tron_payout_executions;
        DROP FUNCTION verify_treasury_tron_payout_transition_audit();
        DROP TRIGGER trg_treasury_tron_payout_audit
            ON treasury_tron_payout_audit_events;
        DROP FUNCTION guard_treasury_tron_payout_audit();
        DROP TRIGGER trg_treasury_tron_payout_execution
            ON treasury_tron_payout_executions;
        DROP FUNCTION guard_treasury_tron_payout_execution();
        DROP TABLE treasury_tron_payout_audit_events;
        DROP TABLE treasury_tron_payout_executions;
        """
    )
