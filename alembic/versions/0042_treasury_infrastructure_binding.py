"""Bind Treasury approvals to reviewed infrastructure configuration."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0042_treasury_infra"
down_revision = "0041_treasury_clearing"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "treasury_tron_payout_executions",
        sa.Column("infrastructure_config_fingerprint", sa.String(64), nullable=True),
    )
    op.create_check_constraint(
        "ck_treasury_tron_payout_infrastructure_fingerprint",
        "treasury_tron_payout_executions",
        "infrastructure_config_fingerprint IS NULL OR "
        "infrastructure_config_fingerprint ~ '^[0-9a-f]{64}$'",
    )
    op.drop_constraint(
        "ck_treasury_tron_payout_broadcast_state",
        "treasury_tron_payout_executions",
        type_="check",
    )
    op.create_check_constraint(
        "ck_treasury_tron_payout_broadcast_state",
        "treasury_tron_payout_executions",
        "(broadcast_attempt_count = 0 AND broadcast_status IS NULL "
        "AND broadcast_request_hash IS NULL AND broadcast_response_hash IS NULL "
        "AND broadcast_started_at IS NULL AND broadcast_finished_at IS NULL) "
        "OR (broadcast_attempt_count = 1 AND broadcast_status IN "
        "('started', 'accepted', 'rejected', 'uncertain') "
        "AND broadcast_request_hash ~ '^[0-9a-f]{64}$' "
        "AND broadcast_started_at IS NOT NULL "
        "AND ((broadcast_status = 'started' AND broadcast_finished_at IS NULL) "
        "OR (broadcast_status <> 'started' AND broadcast_finished_at IS NOT NULL)))",
    )
    op.execute(
        """
        CREATE FUNCTION guard_treasury_infrastructure_fingerprint()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.infrastructure_config_fingerprint IS NOT NULL
               AND NEW.infrastructure_config_fingerprint
                   IS DISTINCT FROM OLD.infrastructure_config_fingerprint THEN
                RAISE EXCEPTION
                    'Treasury approval infrastructure fingerprint is immutable';
            END IF;
            IF OLD.infrastructure_config_fingerprint IS NULL
               AND NEW.infrastructure_config_fingerprint IS NOT NULL
               AND NOT (
                   OLD.status = 'awaiting_approval'
                   AND NEW.status = 'approved'
               ) THEN
                RAISE EXCEPTION
                    'Infrastructure fingerprint may only be bound on final approval';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER treasury_infrastructure_fingerprint_immutable
        BEFORE UPDATE ON treasury_tron_payout_executions
        FOR EACH ROW EXECUTE FUNCTION guard_treasury_infrastructure_fingerprint();
        """
    )


def downgrade() -> None:
    connection = op.get_bind()
    fingerprinted = connection.execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM treasury_tron_payout_executions "
            "WHERE infrastructure_config_fingerprint IS NOT NULL)"
        )
    ).scalar_one()
    rejected_broadcast = connection.execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM treasury_tron_payout_executions "
            "WHERE broadcast_status = 'rejected')"
        )
    ).scalar_one()
    if fingerprinted or rejected_broadcast:
        raise RuntimeError(
            "Cannot downgrade while infrastructure approvals or rejected broadcast "
            "evidence would be discarded"
        )
    op.execute(
        """
        DROP TRIGGER treasury_infrastructure_fingerprint_immutable
            ON treasury_tron_payout_executions;
        DROP FUNCTION guard_treasury_infrastructure_fingerprint();
        """
    )
    op.drop_constraint(
        "ck_treasury_tron_payout_broadcast_state",
        "treasury_tron_payout_executions",
        type_="check",
    )
    op.create_check_constraint(
        "ck_treasury_tron_payout_broadcast_state",
        "treasury_tron_payout_executions",
        "(broadcast_attempt_count = 0 AND broadcast_status IS NULL "
        "AND broadcast_request_hash IS NULL AND broadcast_response_hash IS NULL "
        "AND broadcast_started_at IS NULL AND broadcast_finished_at IS NULL) "
        "OR (broadcast_attempt_count = 1 AND broadcast_status IN "
        "('started', 'accepted', 'uncertain') "
        "AND broadcast_request_hash ~ '^[0-9a-f]{64}$' "
        "AND broadcast_started_at IS NOT NULL "
        "AND ((broadcast_status = 'started' AND broadcast_finished_at IS NULL) "
        "OR (broadcast_status <> 'started' AND broadcast_finished_at IS NOT NULL)))",
    )
    op.drop_constraint(
        "ck_treasury_tron_payout_infrastructure_fingerprint",
        "treasury_tron_payout_executions",
        type_="check",
    )
    op.drop_column(
        "treasury_tron_payout_executions",
        "infrastructure_config_fingerprint",
    )
