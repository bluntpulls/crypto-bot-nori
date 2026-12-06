"""Persist cross-network Treasury clearing and reconciliation evidence.

Revision ID: 0041_treasury_clearing
Revises: 0040_treasury_outbox_recovery
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0041_treasury_clearing"
down_revision = "0040_treasury_outbox_recovery"
branch_labels = None
depends_on = None

_STATUSES = (
    "'PENDING', 'BACKED', 'PAYOUT_PENDING', 'SETTLED', "
    "'REVERSED', 'DISPUTED', 'MANUAL_REVIEW'"
)


def upgrade() -> None:
    op.create_table(
        "treasury_trx_fee_reservations",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("execution_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("treasury_account_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("network_id", sa.Integer(), nullable=False),
        sa.Column("asset_token_id", sa.Integer(), nullable=False),
        sa.Column("position_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("reserved_amount_sun", sa.BigInteger(), nullable=False),
        sa.Column("actual_fee_sun", sa.BigInteger(), nullable=True),
        sa.Column(
            "status",
            sa.String(16),
            server_default=sa.text("'reserved'"),
            nullable=False,
        ),
        sa.Column("evidence_hash", sa.String(64), nullable=False),
        sa.Column("settlement_evidence_hash", sa.String(64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "reserved_amount_sun > 0",
            name="ck_treasury_trx_fee_reservation_amount",
        ),
        sa.CheckConstraint(
            "status IN ('reserved', 'settled', 'released')",
            name="ck_treasury_trx_fee_reservation_status",
        ),
        sa.CheckConstraint(
            "actual_fee_sun IS NULL OR "
            "(actual_fee_sun >= 0 AND actual_fee_sun <= reserved_amount_sun)",
            name="ck_treasury_trx_fee_reservation_actual_fee",
        ),
        sa.CheckConstraint(
            "evidence_hash ~ '^[0-9a-f]{64}$' AND "
            "(settlement_evidence_hash IS NULL OR "
            "settlement_evidence_hash ~ '^[0-9a-f]{64}$')",
            name="ck_treasury_trx_fee_reservation_evidence",
        ),
        sa.CheckConstraint(
            "(status = 'reserved' AND actual_fee_sun IS NULL "
            "AND settlement_evidence_hash IS NULL AND settled_at IS NULL "
            "AND released_at IS NULL) OR "
            "(status = 'settled' AND actual_fee_sun IS NOT NULL "
            "AND settlement_evidence_hash IS NOT NULL AND settled_at IS NOT NULL "
            "AND released_at IS NULL) OR "
            "(status = 'released' AND actual_fee_sun IS NULL "
            "AND settlement_evidence_hash IS NULL AND settled_at IS NULL "
            "AND released_at IS NOT NULL)",
            name="ck_treasury_trx_fee_reservation_state",
        ),
        sa.ForeignKeyConstraint(
            ["execution_id"],
            ["treasury_tron_payout_executions.id"],
            name="fk_treasury_trx_fee_reservation_execution",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["treasury_account_id", "network_id", "asset_token_id"],
            [
                "treasury_accounts.id",
                "treasury_accounts.network_id",
                "treasury_accounts.asset_token_id",
            ],
            name="fk_treasury_trx_fee_reservation_account_asset",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["position_id"],
            ["treasury_liquidity_positions.id"],
            name="fk_treasury_trx_fee_reservation_position",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "execution_id",
            name="uq_treasury_trx_fee_reservation_execution",
        ),
    )
    op.execute(
        """
        CREATE FUNCTION guard_treasury_trx_fee_reservation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'Treasury TRX fee reservations cannot be deleted';
            END IF;
            IF ROW(
                NEW.id, NEW.execution_id, NEW.treasury_account_id, NEW.network_id,
                NEW.asset_token_id, NEW.position_id, NEW.reserved_amount_sun,
                NEW.evidence_hash, NEW.created_at
            ) IS DISTINCT FROM ROW(
                OLD.id, OLD.execution_id, OLD.treasury_account_id, OLD.network_id,
                OLD.asset_token_id, OLD.position_id, OLD.reserved_amount_sun,
                OLD.evidence_hash, OLD.created_at
            ) THEN
                RAISE EXCEPTION 'Treasury TRX fee reservation identity is immutable';
            END IF;
            IF OLD.status <> NEW.status AND NOT (
                OLD.status = 'reserved' AND NEW.status IN ('settled', 'released')
            ) THEN
                RAISE EXCEPTION 'Invalid Treasury TRX fee reservation transition';
            END IF;
            IF OLD.status IN ('settled', 'released')
               AND ROW(
                   NEW.actual_fee_sun, NEW.settlement_evidence_hash,
                   NEW.settled_at, NEW.released_at
               ) IS DISTINCT FROM ROW(
                   OLD.actual_fee_sun, OLD.settlement_evidence_hash,
                   OLD.settled_at, OLD.released_at
               ) THEN
                RAISE EXCEPTION 'Treasury TRX fee settlement evidence is immutable';
            END IF;
            IF OLD.status = 'reserved'
               AND NEW.status = 'reserved'
               AND ROW(
                   NEW.actual_fee_sun, NEW.settlement_evidence_hash,
                   NEW.settled_at, NEW.released_at
               ) IS DISTINCT FROM ROW(
                   OLD.actual_fee_sun, OLD.settlement_evidence_hash,
                   OLD.settled_at, OLD.released_at
               ) THEN
                RAISE EXCEPTION
                    'Treasury TRX fee evidence only changes on a terminal transition';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_treasury_trx_fee_reservation_guard
            BEFORE UPDATE OR DELETE ON treasury_trx_fee_reservations
            FOR EACH ROW EXECUTE FUNCTION guard_treasury_trx_fee_reservation();
        """
    )

    op.create_table(
        "treasury_cross_network_clearings",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("source_fee_assessment_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_network_id", sa.Integer(), nullable=False),
        sa.Column("source_asset_token_id", sa.Integer(), nullable=False),
        sa.Column("source_amount_base_units", sa.Numeric(78, 0), nullable=False),
        sa.Column("source_accrual_journal_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_receivable_account_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_fee_payable_account_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("destination_payout_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("destination_intent_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("destination_execution_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("destination_network_id", sa.Integer(), nullable=False),
        sa.Column("destination_asset_token_id", sa.Integer(), nullable=False),
        sa.Column("destination_amount_base_units", sa.Numeric(78, 0), nullable=False),
        sa.Column("destination_clearing_account_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("destination_payable_account_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("backing_position_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("backing_reservation_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("backing_evidence_hash", sa.String(64), nullable=True),
        sa.Column(
            "network_fee_reservation_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
        ),
        sa.Column("network_fee_evidence_hash", sa.String(64), nullable=True),
        sa.Column(
            "reconciliation_status",
            sa.String(24),
            server_default=sa.text("'PENDING'"),
            nullable=False,
        ),
        sa.Column("evidence_fingerprint", sa.String(64), nullable=False),
        sa.Column("last_evidence_hash", sa.String(64), nullable=True),
        sa.Column("retry_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("last_error_code", sa.String(64), nullable=True),
        sa.Column("reconciled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "reconciliation_status IN (" + _STATUSES + ")",
            name="ck_treasury_cross_network_clearing_status",
        ),
        sa.CheckConstraint(
            "source_amount_base_units > 0 AND destination_amount_base_units > 0",
            name="ck_treasury_cross_network_clearing_amount",
        ),
        sa.CheckConstraint(
            "evidence_fingerprint ~ '^[0-9a-f]{64}$'",
            name="ck_treasury_cross_network_clearing_fingerprint",
        ),
        sa.CheckConstraint(
            "last_evidence_hash IS NULL OR last_evidence_hash ~ '^[0-9a-f]{64}$'",
            name="ck_treasury_cross_network_clearing_evidence",
        ),
        sa.CheckConstraint(
            "backing_evidence_hash IS NULL OR backing_evidence_hash ~ '^[0-9a-f]{64}$'",
            name="ck_treasury_cross_network_clearing_backing_evidence",
        ),
        sa.CheckConstraint(
            "(backing_position_id IS NULL AND backing_reservation_id IS NULL "
            "AND backing_evidence_hash IS NULL) OR "
            "(backing_position_id IS NOT NULL AND backing_reservation_id IS NOT NULL "
            "AND backing_evidence_hash IS NOT NULL)",
            name="ck_treasury_cross_network_clearing_backing_pair",
        ),
        sa.CheckConstraint(
            "(network_fee_reservation_id IS NULL AND network_fee_evidence_hash IS NULL) "
            "OR (network_fee_reservation_id IS NOT NULL "
            "AND network_fee_evidence_hash IS NOT NULL)",
            name="ck_treasury_cross_network_clearing_network_fee_pair",
        ),
        sa.ForeignKeyConstraint(
            ["source_fee_assessment_id"],
            ["fee_assessments.id"],
            name="fk_treasury_cross_network_clearing_assessment",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["source_asset_token_id", "source_network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_treasury_cross_network_clearing_source_asset",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["destination_asset_token_id", "destination_network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_treasury_cross_network_clearing_destination_asset",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["source_receivable_account_id", "source_network_id", "source_asset_token_id"],
            [
                "financial_accounts.id",
                "financial_accounts.network_id",
                "financial_accounts.asset_token_id",
            ],
            name="fk_treasury_cross_network_clearing_source_receivable",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            [
                "source_fee_payable_account_id",
                "source_network_id",
                "source_asset_token_id",
            ],
            [
                "financial_accounts.id",
                "financial_accounts.network_id",
                "financial_accounts.asset_token_id",
            ],
            name="fk_treasury_cross_network_clearing_source_fee_payable",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            [
                "destination_clearing_account_id",
                "destination_network_id",
                "destination_asset_token_id",
            ],
            [
                "financial_accounts.id",
                "financial_accounts.network_id",
                "financial_accounts.asset_token_id",
            ],
            name="fk_treasury_cross_network_clearing_destination_account",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            [
                "destination_payable_account_id",
                "destination_network_id",
                "destination_asset_token_id",
            ],
            [
                "financial_accounts.id",
                "financial_accounts.network_id",
                "financial_accounts.asset_token_id",
            ],
            name="fk_treasury_cross_network_clearing_destination_payable",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["source_accrual_journal_id"],
            ["financial_journals.id"],
            name="fk_treasury_cross_network_clearing_accrual",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["destination_payout_id"],
            ["fee_payouts.id"],
            name="fk_treasury_cross_network_clearing_payout",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["destination_intent_id"],
            ["treasury_settlement_intents.id"],
            name="fk_treasury_cross_network_clearing_intent",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["destination_execution_id"],
            ["treasury_tron_payout_executions.id"],
            name="fk_treasury_cross_network_clearing_execution",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["backing_position_id"],
            ["treasury_liquidity_positions.id"],
            name="fk_treasury_cross_network_clearing_position",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["backing_reservation_id"],
            ["treasury_liquidity_reservations.id"],
            name="fk_treasury_cross_network_clearing_reservation",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["network_fee_reservation_id"],
            ["treasury_trx_fee_reservations.id"],
            name="fk_treasury_cross_network_clearing_network_fee_reservation",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "source_fee_assessment_id",
            name="uq_treasury_cross_network_clearing_assessment",
        ),
        sa.UniqueConstraint(
            "destination_payout_id",
            name="uq_treasury_cross_network_clearing_payout",
        ),
        sa.UniqueConstraint(
            "destination_execution_id",
            name="uq_treasury_cross_network_clearing_execution",
        ),
        sa.UniqueConstraint(
            "backing_reservation_id",
            name="uq_treasury_cross_network_clearing_backing_reservation",
        ),
        sa.UniqueConstraint(
            "network_fee_reservation_id",
            name="uq_treasury_cross_network_clearing_network_fee_reservation",
        ),
        sa.UniqueConstraint(
            "evidence_fingerprint",
            name="uq_treasury_cross_network_clearing_fingerprint",
        ),
    )
    op.create_index(
        "ix_treasury_cross_network_clearing_status_created",
        "treasury_cross_network_clearings",
        ["reconciliation_status", "created_at"],
    )

    op.create_table(
        "treasury_cross_network_clearing_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("clearing_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("from_status", sa.String(24), nullable=True),
        sa.Column("to_status", sa.String(24), nullable=False),
        sa.Column("event_type", sa.String(24), nullable=False),
        sa.Column("actor_identity", sa.String(128), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("evidence_hash", sa.String(64), nullable=False),
        sa.Column("details", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "event_type IN ('created', 'backing_verified', 'payout_pending', "
            "'settled', 'reversed', 'disputed', 'manual_review', "
            "'reconciliation_failed')",
            name="ck_treasury_cross_network_clearing_event_type",
        ),
        sa.CheckConstraint(
            "from_status IS NULL OR from_status IN (" + _STATUSES + ")",
            name="ck_treasury_cross_network_clearing_event_from_status",
        ),
        sa.CheckConstraint(
            "to_status IN (" + _STATUSES + ")",
            name="ck_treasury_cross_network_clearing_event_to_status",
        ),
        sa.CheckConstraint(
            "evidence_hash ~ '^[0-9a-f]{64}$'",
            name="ck_treasury_cross_network_clearing_event_evidence",
        ),
        sa.ForeignKeyConstraint(
            ["clearing_id"],
            ["treasury_cross_network_clearings.id"],
            name="fk_treasury_cross_network_clearing_event",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "clearing_id",
            "idempotency_key",
            name="uq_treasury_cross_network_clearing_event_idempotency",
        ),
    )
    op.create_index(
        "ix_treasury_cross_network_clearing_events_created",
        "treasury_cross_network_clearing_events",
        ["clearing_id", "created_at"],
    )

    op.execute(
        """
        CREATE FUNCTION guard_treasury_cross_network_clearing()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'Treasury clearing records cannot be deleted';
            END IF;
            IF ROW(
                NEW.id, NEW.source_fee_assessment_id, NEW.source_network_id,
                NEW.source_asset_token_id, NEW.source_amount_base_units,
                NEW.source_accrual_journal_id, NEW.source_receivable_account_id,
                NEW.source_fee_payable_account_id,
                NEW.destination_payout_id, NEW.destination_intent_id,
                NEW.destination_execution_id, NEW.destination_network_id,
                NEW.destination_asset_token_id, NEW.destination_amount_base_units,
                NEW.destination_clearing_account_id, NEW.destination_payable_account_id,
                NEW.evidence_fingerprint,
                NEW.created_at
            ) IS DISTINCT FROM ROW(
                OLD.id, OLD.source_fee_assessment_id, OLD.source_network_id,
                OLD.source_asset_token_id, OLD.source_amount_base_units,
                OLD.source_accrual_journal_id, OLD.source_receivable_account_id,
                OLD.source_fee_payable_account_id,
                OLD.destination_payout_id, OLD.destination_intent_id,
                OLD.destination_execution_id, OLD.destination_network_id,
                OLD.destination_asset_token_id, OLD.destination_amount_base_units,
                OLD.destination_clearing_account_id, OLD.destination_payable_account_id,
                OLD.evidence_fingerprint,
                OLD.created_at
            ) THEN
                RAISE EXCEPTION 'Treasury clearing identity is immutable';
            END IF;
            IF ROW(
                NEW.backing_position_id, NEW.backing_reservation_id,
                NEW.backing_evidence_hash
            ) IS DISTINCT FROM ROW(
                OLD.backing_position_id, OLD.backing_reservation_id,
                OLD.backing_evidence_hash
            ) AND NOT (
                OLD.backing_position_id IS NULL
                AND OLD.backing_reservation_id IS NULL
                AND OLD.reconciliation_status = 'PENDING'
                AND NEW.backing_position_id IS NOT NULL
                AND NEW.backing_reservation_id IS NOT NULL
                AND NEW.backing_evidence_hash IS NOT NULL
                AND NEW.reconciliation_status = 'BACKED'
            ) THEN
                RAISE EXCEPTION 'Treasury clearing backing can only be bound once';
            END IF;
            IF ROW(
                NEW.network_fee_reservation_id, NEW.network_fee_evidence_hash
            ) IS DISTINCT FROM ROW(
                OLD.network_fee_reservation_id, OLD.network_fee_evidence_hash
            ) AND NOT (
                OLD.network_fee_reservation_id IS NULL
                AND OLD.reconciliation_status = 'PENDING'
                AND NEW.network_fee_reservation_id IS NOT NULL
                AND NEW.network_fee_evidence_hash IS NOT NULL
                AND NEW.reconciliation_status = 'BACKED'
            ) THEN
                RAISE EXCEPTION 'Treasury network-fee backing can only be bound once';
            END IF;
            IF OLD.reconciliation_status <> NEW.reconciliation_status AND NOT (
                (OLD.reconciliation_status = 'PENDING'
                    AND NEW.reconciliation_status IN
                        ('BACKED', 'REVERSED', 'DISPUTED', 'MANUAL_REVIEW'))
                OR (OLD.reconciliation_status = 'BACKED'
                    AND NEW.reconciliation_status IN
                        ('PAYOUT_PENDING', 'SETTLED', 'REVERSED', 'DISPUTED',
                         'MANUAL_REVIEW'))
                OR (OLD.reconciliation_status = 'PAYOUT_PENDING'
                    AND NEW.reconciliation_status IN
                        ('SETTLED', 'REVERSED', 'DISPUTED', 'MANUAL_REVIEW'))
                OR (OLD.reconciliation_status = 'SETTLED'
                    AND NEW.reconciliation_status IN ('DISPUTED', 'MANUAL_REVIEW'))
                OR (OLD.reconciliation_status = 'DISPUTED'
                    AND NEW.reconciliation_status IN
                        ('SETTLED', 'REVERSED', 'MANUAL_REVIEW'))
            ) THEN
                RAISE EXCEPTION 'Invalid Treasury clearing state transition';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_treasury_cross_network_clearing_guard
            BEFORE UPDATE OR DELETE ON treasury_cross_network_clearings
            FOR EACH ROW EXECUTE FUNCTION guard_treasury_cross_network_clearing();

        CREATE FUNCTION guard_treasury_cross_network_clearing_event()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Treasury clearing evidence is append-only';
        END;
        $$;
        CREATE TRIGGER trg_treasury_cross_network_clearing_event_guard
            BEFORE UPDATE OR DELETE ON treasury_cross_network_clearing_events
            FOR EACH ROW EXECUTE FUNCTION guard_treasury_cross_network_clearing_event();
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM treasury_cross_network_clearings)
               OR EXISTS (SELECT 1 FROM treasury_cross_network_clearing_events)
               OR EXISTS (SELECT 1 FROM treasury_trx_fee_reservations) THEN
                RAISE EXCEPTION
                    'Cannot downgrade while Treasury clearing evidence exists';
            END IF;
        END;
        $$;
        DROP TRIGGER trg_treasury_cross_network_clearing_event_guard
            ON treasury_cross_network_clearing_events;
        DROP TRIGGER trg_treasury_cross_network_clearing_guard
            ON treasury_cross_network_clearings;
        DROP FUNCTION guard_treasury_cross_network_clearing_event();
        DROP FUNCTION guard_treasury_cross_network_clearing();
        DROP TRIGGER trg_treasury_trx_fee_reservation_guard
            ON treasury_trx_fee_reservations;
        DROP FUNCTION guard_treasury_trx_fee_reservation();
        """
    )
    op.drop_table("treasury_cross_network_clearing_events")
    op.drop_table("treasury_cross_network_clearings")
    op.drop_table("treasury_trx_fee_reservations")
