"""Add isolated BingX fee payout accounting records.

Revision ID: 0024_fee_payout_accounting
Revises: 0023_mock_signature_metadata
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0024_fee_payout_accounting"
down_revision = "0023_mock_signature_metadata"
branch_labels = None
depends_on = None


_CREATE_PAYOUT_GUARDS = """
CREATE FUNCTION guard_bingx_payout_destination_version() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'BingX payout destination versions are immutable';
    END IF;
    IF ROW(
        NEW.id,
        NEW.exchange,
        NEW.network_id,
        NEW.asset_token_id,
        NEW.version_number,
        NEW.destination_address,
        NEW.address_fingerprint,
        NEW.verification_evidence_hash,
        NEW.verified_by,
        NEW.verified_at,
        NEW.registration_idempotency_key,
        NEW.created_at
    ) IS DISTINCT FROM ROW(
        OLD.id,
        OLD.exchange,
        OLD.network_id,
        OLD.asset_token_id,
        OLD.version_number,
        OLD.destination_address,
        OLD.address_fingerprint,
        OLD.verification_evidence_hash,
        OLD.verified_by,
        OLD.verified_at,
        OLD.registration_idempotency_key,
        OLD.created_at
    ) THEN
        RAISE EXCEPTION 'BingX payout destination identity is immutable';
    END IF;
    IF OLD.status <> 'active'
       OR NEW.status <> 'retired'
       OR NEW.retired_at IS NULL
       OR NEW.retired_by IS NULL
       OR length(trim(NEW.retirement_reason)) = 0
       OR OLD.retired_at IS NOT NULL
       OR OLD.retired_by IS NOT NULL
       OR OLD.retirement_reason IS NOT NULL THEN
        RAISE EXCEPTION 'BingX payout destination may only be retired once';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_bingx_payout_destination_version_immutable
BEFORE UPDATE OR DELETE ON bingx_payout_destination_versions
FOR EACH ROW EXECUTE FUNCTION guard_bingx_payout_destination_version();

CREATE FUNCTION guard_fee_payout_eligibility() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    assessment_status text;
    assessment_network_id integer;
    assessment_fee_token_id integer;
    assessment_fee_amount numeric;
    assessment_operation_id uuid;
    operation_status text;
    quote_status text;
    quote_network_id integer;
    quote_fee_token_id integer;
    quote_amount_usd numeric;
    quote_fee_amount numeric;
    quote_policy_version text;
    fee_symbol text;
    fee_decimals integer;
    fee_kind text;
    destination_status text;
    destination_network_family text;
    destination_network_key text;
    destination_is_testnet boolean;
    destination_symbol text;
    destination_decimals integer;
    destination_kind text;
BEGIN
    SELECT
        assessment.status,
        assessment.network_id,
        assessment.fee_token_id,
        assessment.fee_amount,
        assessment.operation_id,
        operation.status,
        transfer_quote.status,
        transfer_quote.network_id,
        transfer_quote.fee_token_id,
        transfer_quote.amount_usd,
        transfer_quote.platform_fee_amount,
        transfer_quote.policy_version,
        fee_token.symbol,
        fee_token.decimals,
        CAST(fee_token.kind AS VARCHAR)
    INTO
        assessment_status,
        assessment_network_id,
        assessment_fee_token_id,
        assessment_fee_amount,
        assessment_operation_id,
        operation_status,
        quote_status,
        quote_network_id,
        quote_fee_token_id,
        quote_amount_usd,
        quote_fee_amount,
        quote_policy_version,
        fee_symbol,
        fee_decimals,
        fee_kind
    FROM fee_assessments AS assessment
    JOIN financial_operations AS operation
      ON operation.id = assessment.operation_id
    JOIN transfer_quotes AS transfer_quote
      ON transfer_quote.id = operation.quote_id
    JOIN supported_tokens AS fee_token
      ON fee_token.id = assessment.fee_token_id
     AND fee_token.network_id = assessment.network_id
    WHERE assessment.id = NEW.fee_assessment_id
    FOR UPDATE OF assessment, operation;

    IF NOT FOUND
       OR assessment_status <> 'accrued'
       OR operation_status <> 'succeeded'
       OR quote_status <> 'confirmed'
       OR assessment_network_id <> quote_network_id
       OR assessment_fee_token_id <> quote_fee_token_id
       OR quote_amount_usd < 40
       OR assessment_fee_amount <> 20
       OR quote_fee_amount <> 20
       OR fee_symbol <> 'USDT'
       OR fee_decimals <> 6
       OR fee_kind NOT IN ('erc20', 'trc20')
       OR quote_policy_version <> NEW.fee_policy_version
       OR quote_policy_version <> 'stage2.5.2-usdt20-min40-v1'
       OR NEW.amount_base_units <> 20000000 THEN
        RAISE EXCEPTION 'Fee payout does not satisfy the approved fee policy';
    END IF;

    SELECT
        destination.status,
        network.network_family,
        network.key,
        network.is_testnet,
        token.symbol,
        token.decimals,
        CAST(token.kind AS VARCHAR)
    INTO
        destination_status,
        destination_network_family,
        destination_network_key,
        destination_is_testnet,
        destination_symbol,
        destination_decimals,
        destination_kind
    FROM bingx_payout_destination_versions AS destination
    JOIN supported_networks AS network
      ON network.id = destination.network_id
    JOIN supported_tokens AS token
      ON token.id = destination.asset_token_id
     AND token.network_id = destination.network_id
    WHERE destination.id = NEW.destination_version_id
    FOR UPDATE OF destination;

    IF NOT FOUND
       OR destination_status <> 'active'
       OR destination_network_family <> 'tron'
       OR destination_network_key <> 'tron_shasta'
       OR destination_is_testnet IS NOT TRUE
       OR destination_symbol <> 'USDT'
       OR destination_decimals <> 6
       OR destination_kind <> 'trc20' THEN
        RAISE EXCEPTION 'Payout destination must be active Shasta USDT TRC-20';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_fee_payout_eligibility
BEFORE INSERT ON fee_payouts
FOR EACH ROW EXECUTE FUNCTION guard_fee_payout_eligibility();

CREATE FUNCTION guard_fee_payout_record() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    outbox_status text;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'Fee payout records are immutable';
    END IF;
    IF ROW(
        NEW.id,
        NEW.fee_assessment_id,
        NEW.destination_version_id,
        NEW.amount_base_units,
        NEW.fee_policy_version,
        NEW.idempotency_key,
        NEW.created_by,
        NEW.created_at
    ) IS DISTINCT FROM ROW(
        OLD.id,
        OLD.fee_assessment_id,
        OLD.destination_version_id,
        OLD.amount_base_units,
        OLD.fee_policy_version,
        OLD.idempotency_key,
        OLD.created_by,
        OLD.created_at
    ) THEN
        RAISE EXCEPTION 'Fee payout intent fields are immutable';
    END IF;
    IF OLD.status <> 'queued'
       OR NEW.status <> 'cancelled'
       OR OLD.cancelled_at IS NOT NULL
       OR OLD.cancelled_by IS NOT NULL
       OR OLD.cancellation_reason IS NOT NULL
       OR OLD.cancellation_idempotency_key IS NOT NULL
       OR NEW.cancelled_at IS NULL
       OR NEW.cancelled_by IS NULL
       OR length(trim(NEW.cancellation_reason)) = 0
       OR length(trim(NEW.cancellation_idempotency_key)) = 0 THEN
        RAISE EXCEPTION 'Fee payout may only be cancelled once before processing';
    END IF;
    SELECT status INTO outbox_status
    FROM fee_payout_outbox
    WHERE payout_id = OLD.id
    FOR UPDATE;
    IF outbox_status IS NULL OR outbox_status NOT IN ('blocked', 'pending') THEN
        RAISE EXCEPTION 'A claimed or completed payout cannot be cancelled automatically';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_fee_payout_immutable
BEFORE UPDATE OR DELETE ON fee_payouts
FOR EACH ROW EXECUTE FUNCTION guard_fee_payout_record();

CREATE FUNCTION record_fee_payout_creation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO fee_payout_audit_events (
        idempotency_key,
        payout_id,
        event_type,
        previous_status,
        new_status,
        actor_identity,
        reason
    ) VALUES (
        NEW.idempotency_key || chr(58) || 'queued',
        NEW.id,
        'queued',
        NULL,
        'queued',
        NEW.created_by,
        concat(
            'Eligible accrued fee queued; payout remains blocked pending ',
            'Treasury funding reconciliation'
        )
    );
    INSERT INTO fee_payout_outbox (
        payout_id,
        event_type,
        idempotency_key,
        status,
        block_reason
    ) VALUES (
        NEW.id,
        'fee_payout_queued',
        NEW.idempotency_key || chr(58) || 'outbox',
        'blocked',
        'treasury_funding_reconciliation_required'
    );
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_fee_payout_creation_records
AFTER INSERT ON fee_payouts
FOR EACH ROW EXECUTE FUNCTION record_fee_payout_creation();

CREATE FUNCTION record_fee_payout_cancellation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.status = 'queued' AND NEW.status = 'cancelled' THEN
        UPDATE fee_payout_outbox
        SET status = 'cancelled',
            block_reason = NULL,
            release_evidence_hash = NULL,
            lease_owner = NULL,
            lease_expires_at = NULL,
            completed_at = NULL,
            updated_at = now()
        WHERE payout_id = NEW.id
          AND status IN ('blocked', 'pending');
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Fee payout outbox cannot be cancelled in its current state';
        END IF;
        INSERT INTO fee_payout_audit_events (
            idempotency_key,
            payout_id,
            event_type,
            previous_status,
            new_status,
            actor_identity,
            reason
        ) VALUES (
            NEW.id::text || chr(58) || 'cancelled',
            NEW.id,
            'cancelled',
            'queued',
            'cancelled',
            NEW.cancelled_by,
            NEW.cancellation_reason
        );
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_fee_payout_cancellation_records
AFTER UPDATE OF status ON fee_payouts
FOR EACH ROW EXECUTE FUNCTION record_fee_payout_cancellation();

CREATE FUNCTION guard_fee_payout_state_history() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'Fee payout audit events are append-only';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_fee_payout_audit_append_only
BEFORE UPDATE OR DELETE ON fee_payout_audit_events
FOR EACH ROW EXECUTE FUNCTION guard_fee_payout_state_history();

CREATE FUNCTION guard_fee_payout_destination_audit() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'Payout destination audit events are append-only';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_fee_payout_destination_audit_append_only
BEFORE UPDATE OR DELETE ON bingx_payout_destination_audit_events
FOR EACH ROW EXECUTE FUNCTION guard_fee_payout_destination_audit();

CREATE FUNCTION guard_fee_payout_outbox() RETURNS trigger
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
        RAISE EXCEPTION 'Outbox release evidence can only be set on explicit release';
    END IF;
    IF OLD.status = 'blocked' AND NEW.status NOT IN ('pending', 'cancelled') THEN
        RAISE EXCEPTION 'Invalid blocked outbox transition';
    ELSIF OLD.status = 'pending'
       AND NEW.status NOT IN ('processing', 'cancelled') THEN
        RAISE EXCEPTION 'Invalid pending outbox transition';
    ELSIF OLD.status = 'processing'
       AND NEW.status NOT IN ('pending', 'processing', 'completed', 'cancelled') THEN
        RAISE EXCEPTION 'Invalid processing outbox transition';
    ELSIF OLD.status IN ('completed', 'cancelled') AND NEW.status <> OLD.status THEN
        RAISE EXCEPTION 'Terminal outbox records cannot be reopened';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_fee_payout_outbox_guard
BEFORE UPDATE OR DELETE ON fee_payout_outbox
FOR EACH ROW EXECUTE FUNCTION guard_fee_payout_outbox();

CREATE FUNCTION guard_fee_assessment_payout_reversal() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.status = 'reversed' AND OLD.status <> 'reversed'
       AND EXISTS (
           SELECT 1
           FROM fee_payouts AS payout
           WHERE payout.fee_assessment_id = NEW.id
             AND payout.status <> 'cancelled'
       ) THEN
        RAISE EXCEPTION 'Cancel the fee payout before reversing its accrual';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_fee_assessment_payout_reversal
BEFORE UPDATE OF status ON fee_assessments
FOR EACH ROW EXECUTE FUNCTION guard_fee_assessment_payout_reversal();
"""


def upgrade() -> None:
    op.create_table(
        "bingx_payout_destination_versions",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("exchange", sa.String(length=16), server_default="bingx", nullable=False),
        sa.Column("network_id", sa.Integer(), nullable=False),
        sa.Column("asset_token_id", sa.Integer(), nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("destination_address", sa.String(length=128), nullable=False),
        sa.Column("address_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("verification_evidence_hash", sa.String(length=64), nullable=False),
        sa.Column("verified_by", sa.String(length=128), nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="active", nullable=False),
        sa.Column("registration_idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retired_by", sa.String(length=128), nullable=True),
        sa.Column("retirement_reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint("exchange = 'bingx'", name="ck_bingx_payout_destination_exchange"),
        sa.CheckConstraint(
            "version_number > 0",
            name="ck_bingx_payout_destination_version",
        ),
        sa.CheckConstraint(
            "length(trim(destination_address)) > 0",
            name="ck_bingx_payout_destination_address",
        ),
        sa.CheckConstraint(
            "address_fingerprint ~ '^[0-9a-f]{64}$'",
            name="ck_bingx_payout_destination_address_fingerprint",
        ),
        sa.CheckConstraint(
            "verification_evidence_hash ~ '^[0-9a-f]{64}$'",
            name="ck_bingx_payout_destination_evidence",
        ),
        sa.CheckConstraint(
            "status IN ('active', 'retired')",
            name="ck_bingx_payout_destination_status",
        ),
        sa.CheckConstraint(
            "(status = 'active' AND retired_at IS NULL AND retired_by IS NULL "
            "AND retirement_reason IS NULL) OR "
            "(status = 'retired' AND retired_at IS NOT NULL "
            "AND retired_by IS NOT NULL AND length(trim(retirement_reason)) > 0)",
            name="ck_bingx_payout_destination_retirement",
        ),
        sa.UniqueConstraint(
            "exchange",
            "network_id",
            "asset_token_id",
            "version_number",
            name="uq_bingx_payout_destination_version",
        ),
        sa.UniqueConstraint(
            "registration_idempotency_key",
            name="uq_bingx_payout_destination_idempotency",
        ),
        sa.ForeignKeyConstraint(
            ["network_id"],
            ["supported_networks.id"],
            name="fk_bingx_payout_destination_network",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["asset_token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_bingx_payout_destination_asset_network",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "uq_bingx_payout_destination_one_active",
        "bingx_payout_destination_versions",
        ["exchange", "network_id", "asset_token_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )

    op.create_table(
        "bingx_payout_destination_audit_events",
        sa.Column("idempotency_key", sa.String(length=128), primary_key=True),
        sa.Column("destination_version_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("event_type", sa.String(length=16), nullable=False),
        sa.Column("actor_identity", sa.String(length=128), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("evidence_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "event_type IN ('activated', 'retired')",
            name="ck_bingx_payout_destination_audit_type",
        ),
        sa.CheckConstraint(
            "evidence_hash ~ '^[0-9a-f]{64}$'",
            name="ck_bingx_payout_destination_audit_evidence",
        ),
        sa.ForeignKeyConstraint(
            ["destination_version_id"],
            ["bingx_payout_destination_versions.id"],
            name="fk_bingx_payout_destination_audit_version",
            ondelete="RESTRICT",
        ),
    )

    op.create_table(
        "fee_payouts",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("fee_assessment_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("destination_version_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("amount_base_units", sa.Numeric(precision=78, scale=0), nullable=False),
        sa.Column("fee_policy_version", sa.String(length=32), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="queued", nullable=False),
        sa.Column("created_by", sa.String(length=128), nullable=False),
        sa.Column("cancellation_idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("cancellation_reason", sa.Text(), nullable=True),
        sa.Column("cancelled_by", sa.String(length=128), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "amount_base_units = 20000000",
            name="ck_fee_payout_exact_usdt_amount",
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'cancelled')",
            name="ck_fee_payout_status",
        ),
        sa.CheckConstraint(
            "fee_policy_version = 'stage2.5.2-usdt20-min40-v1'",
            name="ck_fee_payout_policy_version",
        ),
        sa.CheckConstraint(
            "(status = 'queued' AND cancelled_at IS NULL AND cancelled_by IS NULL "
            "AND cancellation_reason IS NULL AND cancellation_idempotency_key IS NULL) "
            "OR (status = 'cancelled' AND cancelled_at IS NOT NULL "
            "AND cancelled_by IS NOT NULL AND length(trim(cancellation_reason)) > 0 "
            "AND length(trim(cancellation_idempotency_key)) > 0)",
            name="ck_fee_payout_cancellation",
        ),
        sa.UniqueConstraint("fee_assessment_id", name="uq_fee_payout_assessment"),
        sa.UniqueConstraint("idempotency_key", name="uq_fee_payout_idempotency"),
        sa.ForeignKeyConstraint(
            ["fee_assessment_id"],
            ["fee_assessments.id"],
            name="fk_fee_payout_assessment",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["destination_version_id"],
            ["bingx_payout_destination_versions.id"],
            name="fk_fee_payout_destination_version",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_fee_payout_status_created",
        "fee_payouts",
        ["status", "created_at"],
    )

    op.create_table(
        "fee_payout_audit_events",
        sa.Column("idempotency_key", sa.String(length=128), primary_key=True),
        sa.Column("payout_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("event_type", sa.String(length=16), nullable=False),
        sa.Column("previous_status", sa.String(length=16), nullable=True),
        sa.Column("new_status", sa.String(length=16), nullable=False),
        sa.Column("actor_identity", sa.String(length=128), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "event_type IN ('queued', 'cancelled')",
            name="ck_fee_payout_audit_type",
        ),
        sa.ForeignKeyConstraint(
            ["payout_id"],
            ["fee_payouts.id"],
            name="fk_fee_payout_audit_payout",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "payout_id",
            "event_type",
            name="uq_fee_payout_audit_transition",
        ),
    )

    op.create_table(
        "fee_payout_outbox",
        sa.Column("payout_id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "event_type",
            sa.String(length=32),
            server_default="fee_payout_queued",
            nullable=False,
        ),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="blocked", nullable=False),
        sa.Column("block_reason", sa.String(length=128), nullable=True),
        sa.Column("release_evidence_hash", sa.String(length=64), nullable=True),
        sa.Column("attempt_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("lease_owner", sa.String(length=128), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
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
        sa.CheckConstraint(
            "event_type = 'fee_payout_queued'",
            name="ck_fee_payout_outbox_event",
        ),
        sa.CheckConstraint(
            "status IN ('blocked', 'pending', 'processing', 'completed', 'cancelled')",
            name="ck_fee_payout_outbox_status",
        ),
        sa.CheckConstraint("attempt_count >= 0", name="ck_fee_payout_outbox_attempts"),
        sa.CheckConstraint(
            "(status IN ('pending', 'processing', 'completed') "
            "AND release_evidence_hash ~ '^[0-9a-f]{64}$') OR "
            "(status IN ('blocked', 'cancelled') AND release_evidence_hash IS NULL)",
            name="ck_fee_payout_outbox_release_evidence",
        ),
        sa.CheckConstraint(
            "(status = 'blocked' AND block_reason IS NOT NULL "
            "AND lease_owner IS NULL AND lease_expires_at IS NULL "
            "AND completed_at IS NULL) OR "
            "(status = 'pending' AND block_reason IS NULL "
            "AND lease_owner IS NULL AND lease_expires_at IS NULL "
            "AND completed_at IS NULL) OR "
            "(status = 'processing' AND block_reason IS NULL "
            "AND lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL "
            "AND completed_at IS NULL) OR "
            "(status = 'completed' AND block_reason IS NULL "
            "AND lease_owner IS NULL AND lease_expires_at IS NULL "
            "AND completed_at IS NOT NULL) OR "
            "(status = 'cancelled' AND lease_owner IS NULL "
            "AND lease_expires_at IS NULL AND completed_at IS NULL)",
            name="ck_fee_payout_outbox_state",
        ),
        sa.UniqueConstraint(
            "idempotency_key",
            name="uq_fee_payout_outbox_idempotency",
        ),
        sa.ForeignKeyConstraint(
            ["payout_id"],
            ["fee_payouts.id"],
            name="fk_fee_payout_outbox_payout",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_fee_payout_outbox_status_created",
        "fee_payout_outbox",
        ["status", "created_at"],
    )

    op.execute(_CREATE_PAYOUT_GUARDS)


def downgrade() -> None:
    bind = op.get_bind()
    has_data = bind.execute(
        sa.text(
            """
            SELECT EXISTS (SELECT 1 FROM fee_payout_outbox)
                OR EXISTS (SELECT 1 FROM fee_payout_audit_events)
                OR EXISTS (SELECT 1 FROM fee_payouts)
                OR EXISTS (SELECT 1 FROM bingx_payout_destination_audit_events)
                OR EXISTS (SELECT 1 FROM bingx_payout_destination_versions)
            """
        )
    ).scalar()
    if has_data:
        raise RuntimeError("Cannot downgrade fee payout accounting while records exist")

    op.execute(
        """
        DROP TRIGGER IF EXISTS trg_fee_assessment_payout_reversal ON fee_assessments;
        DROP FUNCTION IF EXISTS guard_fee_assessment_payout_reversal();
        DROP TRIGGER IF EXISTS trg_fee_payout_outbox_guard ON fee_payout_outbox;
        DROP FUNCTION IF EXISTS guard_fee_payout_outbox();
        DROP TRIGGER IF EXISTS trg_fee_payout_audit_append_only ON fee_payout_audit_events;
        DROP FUNCTION IF EXISTS guard_fee_payout_state_history();
        DROP TRIGGER IF EXISTS trg_fee_payout_destination_audit_append_only
            ON bingx_payout_destination_audit_events;
        DROP FUNCTION IF EXISTS guard_fee_payout_destination_audit();
        DROP TRIGGER IF EXISTS trg_fee_payout_immutable ON fee_payouts;
        DROP FUNCTION IF EXISTS guard_fee_payout_record();
        DROP TRIGGER IF EXISTS trg_fee_payout_cancellation_records ON fee_payouts;
        DROP FUNCTION IF EXISTS record_fee_payout_cancellation();
        DROP TRIGGER IF EXISTS trg_fee_payout_creation_records ON fee_payouts;
        DROP FUNCTION IF EXISTS record_fee_payout_creation();
        DROP TRIGGER IF EXISTS trg_fee_payout_eligibility ON fee_payouts;
        DROP FUNCTION IF EXISTS guard_fee_payout_eligibility();
        DROP TRIGGER IF EXISTS trg_bingx_payout_destination_version_immutable
            ON bingx_payout_destination_versions;
        DROP FUNCTION IF EXISTS guard_bingx_payout_destination_version();
        """
    )
    op.drop_index("ix_fee_payout_outbox_status_created", table_name="fee_payout_outbox")
    op.drop_table("fee_payout_outbox")
    op.drop_table("fee_payout_audit_events")
    op.drop_index("ix_fee_payout_status_created", table_name="fee_payouts")
    op.drop_table("fee_payouts")
    op.drop_table("bingx_payout_destination_audit_events")
    op.drop_index(
        "uq_bingx_payout_destination_one_active",
        table_name="bingx_payout_destination_versions",
    )
    op.drop_table("bingx_payout_destination_versions")
