"""Bound Treasury outbox retries and persist terminal delivery failures.

Revision ID: 0040_treasury_outbox_recovery
Revises: 0039_treasury_worker_health
"""

from __future__ import annotations

from alembic import op

revision = "0040_treasury_outbox_recovery"
down_revision = "0039_treasury_worker_health"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE fee_payout_outbox
            DROP CONSTRAINT ck_fee_payout_outbox_status,
            ADD CONSTRAINT ck_fee_payout_outbox_status
                CHECK (status IN (
                    'blocked', 'pending', 'processing', 'completed',
                    'cancelled', 'failed'
                )),
            DROP CONSTRAINT ck_fee_payout_outbox_release_evidence,
            ADD CONSTRAINT ck_fee_payout_outbox_release_evidence
                CHECK (
                    (status IN ('pending', 'processing', 'completed', 'failed')
                     AND release_evidence_hash IS NOT NULL
                     AND release_evidence_hash ~ '^[0-9a-f]{64}$')
                    OR (status IN ('blocked', 'cancelled')
                        AND release_evidence_hash IS NULL)
                ),
            DROP CONSTRAINT ck_fee_payout_outbox_state,
            ADD CONSTRAINT ck_fee_payout_outbox_state
                CHECK (
                    (status = 'blocked' AND block_reason IS NOT NULL
                     AND lease_owner IS NULL AND lease_expires_at IS NULL
                     AND completed_at IS NULL)
                    OR (status = 'pending' AND block_reason IS NULL
                        AND lease_owner IS NULL AND lease_expires_at IS NULL
                        AND completed_at IS NULL)
                    OR (status = 'processing' AND block_reason IS NULL
                        AND lease_owner IS NOT NULL
                        AND lease_expires_at IS NOT NULL
                        AND completed_at IS NULL)
                    OR (status = 'completed' AND block_reason IS NULL
                        AND lease_owner IS NULL AND lease_expires_at IS NULL
                        AND completed_at IS NOT NULL)
                    OR (status = 'cancelled' AND lease_owner IS NULL
                        AND lease_expires_at IS NULL AND completed_at IS NULL)
                    OR (status = 'failed' AND block_reason IS NOT NULL
                        AND lease_owner IS NULL AND lease_expires_at IS NULL
                        AND completed_at IS NULL)
                )
        ;

        CREATE OR REPLACE FUNCTION guard_fee_payout_outbox() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'Fee payout outbox records cannot be deleted';
            END IF;
            IF ROW(NEW.payout_id, NEW.event_type, NEW.idempotency_key, NEW.created_at)
               IS DISTINCT FROM
               ROW(OLD.payout_id, OLD.event_type, OLD.idempotency_key, OLD.created_at) THEN
                RAISE EXCEPTION 'Fee payout outbox identity is immutable';
            END IF;
            IF NEW.release_evidence_hash IS DISTINCT FROM OLD.release_evidence_hash
               AND NOT (
                   OLD.status = 'blocked'
                   AND NEW.status = 'pending'
                   AND NEW.release_evidence_hash ~ '^[0-9a-f]{64}$'
               )
               AND NOT (
                   OLD.status IN ('blocked', 'pending')
                   AND NEW.status = 'cancelled'
                   AND NEW.release_evidence_hash IS NULL
               ) THEN
                RAISE EXCEPTION
                    'Outbox release evidence can only be set on explicit release';
            END IF;
            IF OLD.status = 'blocked'
               AND NEW.status NOT IN ('pending', 'cancelled') THEN
                RAISE EXCEPTION 'Invalid blocked outbox transition';
            ELSIF OLD.status = 'pending'
               AND NEW.status NOT IN ('processing', 'cancelled') THEN
                RAISE EXCEPTION 'Invalid pending outbox transition';
            ELSIF OLD.status = 'processing'
               AND NEW.status NOT IN (
                   'pending', 'processing', 'completed', 'cancelled', 'failed'
               ) THEN
                RAISE EXCEPTION 'Invalid processing outbox transition';
            ELSIF OLD.status IN ('completed', 'cancelled', 'failed')
               AND NEW.status <> OLD.status THEN
                RAISE EXCEPTION 'Terminal outbox records cannot be reopened';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM fee_payout_outbox WHERE status = 'failed'
            ) THEN
                RAISE EXCEPTION
                    'Cannot downgrade while terminal Treasury outbox failures exist';
            END IF;
        END;
        $$;

        ALTER TABLE fee_payout_outbox
            DROP CONSTRAINT ck_fee_payout_outbox_state,
            ADD CONSTRAINT ck_fee_payout_outbox_state
                CHECK (
                    (status = 'blocked' AND block_reason IS NOT NULL
                     AND lease_owner IS NULL AND lease_expires_at IS NULL
                     AND completed_at IS NULL)
                    OR (status = 'pending' AND block_reason IS NULL
                        AND lease_owner IS NULL AND lease_expires_at IS NULL
                        AND completed_at IS NULL)
                    OR (status = 'processing' AND block_reason IS NULL
                        AND lease_owner IS NOT NULL
                        AND lease_expires_at IS NOT NULL
                        AND completed_at IS NULL)
                    OR (status = 'completed' AND block_reason IS NULL
                        AND lease_owner IS NULL AND lease_expires_at IS NULL
                        AND completed_at IS NOT NULL)
                    OR (status = 'cancelled' AND lease_owner IS NULL
                        AND lease_expires_at IS NULL AND completed_at IS NULL)
                ),
            DROP CONSTRAINT ck_fee_payout_outbox_release_evidence,
            ADD CONSTRAINT ck_fee_payout_outbox_release_evidence
                CHECK (
                    (status IN ('pending', 'processing', 'completed')
                     AND release_evidence_hash IS NOT NULL
                     AND release_evidence_hash ~ '^[0-9a-f]{64}$')
                    OR (status IN ('blocked', 'cancelled')
                        AND release_evidence_hash IS NULL)
                ),
            DROP CONSTRAINT ck_fee_payout_outbox_status,
            ADD CONSTRAINT ck_fee_payout_outbox_status
                CHECK (status IN (
                    'blocked', 'pending', 'processing', 'completed', 'cancelled'
                ))
        ;

        CREATE OR REPLACE FUNCTION guard_fee_payout_outbox() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'Fee payout outbox records cannot be deleted';
            END IF;
            IF ROW(NEW.payout_id, NEW.event_type, NEW.idempotency_key, NEW.created_at)
               IS DISTINCT FROM
               ROW(OLD.payout_id, OLD.event_type, OLD.idempotency_key, OLD.created_at) THEN
                RAISE EXCEPTION 'Fee payout outbox identity is immutable';
            END IF;
            IF NEW.release_evidence_hash IS DISTINCT FROM OLD.release_evidence_hash
               AND NOT (
                   OLD.status = 'blocked'
                   AND NEW.status = 'pending'
                   AND NEW.release_evidence_hash ~ '^[0-9a-f]{64}$'
               )
               AND NOT (
                   OLD.status IN ('blocked', 'pending')
                   AND NEW.status = 'cancelled'
                   AND NEW.release_evidence_hash IS NULL
               ) THEN
                RAISE EXCEPTION
                    'Outbox release evidence can only be set on explicit release';
            END IF;
            IF OLD.status = 'blocked'
               AND NEW.status NOT IN ('pending', 'cancelled') THEN
                RAISE EXCEPTION 'Invalid blocked outbox transition';
            ELSIF OLD.status = 'pending'
               AND NEW.status NOT IN ('processing', 'cancelled') THEN
                RAISE EXCEPTION 'Invalid pending outbox transition';
            ELSIF OLD.status = 'processing'
               AND NEW.status NOT IN ('pending', 'processing', 'completed', 'cancelled') THEN
                RAISE EXCEPTION 'Invalid processing outbox transition';
            ELSIF OLD.status IN ('completed', 'cancelled')
               AND NEW.status <> OLD.status THEN
                RAISE EXCEPTION 'Terminal outbox records cannot be reopened';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
