"""Add fail-closed BingX destination approvals and evidence records.

Revision ID: 0025_trusted_bingx_dest_approval
Revises: 0024_fee_payout_accounting
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0025_trusted_bingx_dest_approval"
down_revision = "0024_fee_payout_accounting"
branch_labels = None
depends_on = None


_DESTINATION_GUARD = """
CREATE FUNCTION guard_bingx_payout_destination_version() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    valid_approvals integer;
    distinct_approvers integer;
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
        NEW.proposed_by_telegram_id,
        NEW.proposed_at,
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
        OLD.proposed_by_telegram_id,
        OLD.proposed_at,
        OLD.registration_idempotency_key,
        OLD.created_at
    ) THEN
        RAISE EXCEPTION 'BingX payout destination identity is immutable';
    END IF;
    IF OLD.status = 'retired'
       AND ROW(NEW.retired_at, NEW.retired_by, NEW.retirement_reason)
       IS DISTINCT FROM
       ROW(OLD.retired_at, OLD.retired_by, OLD.retirement_reason) THEN
        RAISE EXCEPTION 'Retired destination history is immutable';
    END IF;

    IF NEW.status = OLD.status THEN
        RETURN NEW;
    END IF;

    IF OLD.status = 'pending_approval' AND NEW.status = 'active' THEN
        SELECT
            count(*),
            count(DISTINCT approval.approver_telegram_id)
        INTO valid_approvals, distinct_approvers
        FROM bingx_payout_destination_approvals AS approval
        WHERE approval.destination_version_id = NEW.id
          AND approval.address_fingerprint = NEW.address_fingerprint
          AND approval.confirmed_asset = 'USDT'
          AND approval.confirmed_network = 'tron_shasta'
          AND approval.evidence_source = 'bingx_official_ui'
          AND approval.approved_at <= statement_timestamp()
          AND approval.expires_at > statement_timestamp()
          AND NOT EXISTS (
              SELECT 1
              FROM bingx_payout_destination_approval_events AS event
              WHERE event.approval_id = approval.id
          );
        IF valid_approvals <> 2 OR distinct_approvers <> 2 THEN
            RAISE EXCEPTION 'Destination activation requires two current distinct approvals';
        END IF;
        IF NOT EXISTS (
            SELECT 1
            FROM bingx_payout_destination_approvals AS approval
            WHERE approval.destination_version_id = NEW.id
              AND approval.approval_role = 'proposer'
              AND approval.address_fingerprint = NEW.address_fingerprint
              AND approval.approved_at <= statement_timestamp()
              AND approval.expires_at > statement_timestamp()
              AND NOT EXISTS (
                  SELECT 1
                  FROM bingx_payout_destination_approval_events AS event
                  WHERE event.approval_id = approval.id
              )
        ) OR NOT EXISTS (
            SELECT 1
            FROM bingx_payout_destination_approvals AS approval
            WHERE approval.destination_version_id = NEW.id
              AND approval.approval_role = 'reviewer'
              AND approval.address_fingerprint = NEW.address_fingerprint
              AND approval.approved_at <= statement_timestamp()
              AND approval.expires_at > statement_timestamp()
              AND NOT EXISTS (
                  SELECT 1
                  FROM bingx_payout_destination_approval_events AS event
                  WHERE event.approval_id = approval.id
              )
        ) THEN
            RAISE EXCEPTION 'Destination activation requires a proposer and reviewer';
        END IF;
        RETURN NEW;
    END IF;

    IF OLD.status = 'active' AND NEW.status = 'suspended' THEN
        IF NOT EXISTS (
            SELECT 1
            FROM bingx_payout_destination_approval_events AS event
            WHERE event.destination_version_id = OLD.id
        ) THEN
            RAISE EXCEPTION 'An active destination may only be suspended after an approval event';
        END IF;
        RETURN NEW;
    END IF;

    IF OLD.status = 'pending_approval' AND NEW.status = 'suspended' THEN
        IF NOT EXISTS (
            SELECT 1
            FROM bingx_payout_destination_approval_events AS event
            WHERE event.destination_version_id = OLD.id
        ) THEN
            RAISE EXCEPTION 'A pending destination may only be suspended after an approval event';
        END IF;
        RETURN NEW;
    END IF;

    IF OLD.status IN ('active', 'pending_approval', 'suspended', 'unverified')
       AND NEW.status = 'retired'
       AND NEW.retired_at IS NOT NULL
       AND NEW.retired_by IS NOT NULL
       AND length(trim(NEW.retirement_reason)) > 0
       AND OLD.retired_at IS NULL
       AND OLD.retired_by IS NULL
       AND OLD.retirement_reason IS NULL THEN
        RETURN NEW;
    END IF;

    RAISE EXCEPTION 'Invalid BingX payout destination state transition';
END;
$$;
CREATE TRIGGER trg_bingx_payout_destination_version_immutable
BEFORE UPDATE OR DELETE ON bingx_payout_destination_versions
FOR EACH ROW EXECUTE FUNCTION guard_bingx_payout_destination_version();
"""

_DESTINATION_INSERT_GUARD = """
CREATE FUNCTION guard_bingx_payout_destination_insert() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    network_family text;
    network_key text;
    network_is_testnet boolean;
    network_is_active boolean;
    token_symbol text;
    token_kind text;
    token_decimals integer;
    token_is_active boolean;
BEGIN
    IF NEW.status <> 'pending_approval'
       OR NEW.exchange <> 'bingx'
       OR NEW.proposed_by_telegram_id IS NULL
       OR NEW.proposed_at IS NULL
       OR NEW.proposed_at > statement_timestamp()
       OR NEW.retired_at IS NOT NULL
       OR NEW.retired_by IS NOT NULL
       OR NEW.retirement_reason IS NOT NULL THEN
        RAISE EXCEPTION 'New BingX destinations must begin pending two-person approval';
    END IF;

    SELECT network.network_family, network.key, network.is_testnet, network.is_active
    INTO network_family, network_key, network_is_testnet, network_is_active
    FROM supported_networks AS network
    WHERE network.id = NEW.network_id
    FOR UPDATE;
    SELECT token.symbol, CAST(token.kind AS VARCHAR), token.decimals, token.is_active
    INTO token_symbol, token_kind, token_decimals, token_is_active
    FROM supported_tokens AS token
    WHERE token.id = NEW.asset_token_id
      AND token.network_id = NEW.network_id
    FOR UPDATE;

    IF network_family IS DISTINCT FROM 'tron'
       OR network_key IS DISTINCT FROM 'tron_shasta'
       OR network_is_testnet IS NOT TRUE
       OR network_is_active IS NOT TRUE
       OR token_symbol IS DISTINCT FROM 'USDT'
       OR token_kind IS DISTINCT FROM 'trc20'
       OR token_decimals IS DISTINCT FROM 6
       OR token_is_active IS NOT TRUE THEN
        RAISE EXCEPTION 'BingX destination must use active Shasta USDT TRC-20 metadata';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_bingx_payout_destination_insert_guard
BEFORE INSERT ON bingx_payout_destination_versions
FOR EACH ROW EXECUTE FUNCTION guard_bingx_payout_destination_insert();
"""


_PAYOUT_DESTINATION_APPROVAL_GUARD = """
CREATE FUNCTION guard_fee_payout_destination_approval() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    destination_network_id integer;
    destination_token_id integer;
    destination_status text;
    approval_count integer;
    distinct_approvers integer;
    proposer_count integer;
    reviewer_count integer;
    pending_count integer;
BEGIN
    SELECT network_id, asset_token_id, status
    INTO destination_network_id, destination_token_id, destination_status
    FROM bingx_payout_destination_versions
    WHERE id = NEW.destination_version_id
    FOR UPDATE;

    IF NOT FOUND OR destination_status <> 'active' THEN
        RAISE EXCEPTION 'Payout destination is not active';
    END IF;

    PERFORM 1 FROM supported_networks
    WHERE id = destination_network_id
    FOR UPDATE;
    PERFORM 1 FROM supported_tokens
    WHERE id = destination_token_id
      AND network_id = destination_network_id
    FOR UPDATE;

    SELECT count(*)
    INTO pending_count
    FROM bingx_payout_destination_versions AS pending
    WHERE pending.exchange = 'bingx'
      AND pending.network_id = destination_network_id
      AND pending.asset_token_id = destination_token_id
      AND pending.status = 'pending_approval';

    IF pending_count <> 0 THEN
        RAISE EXCEPTION 'A pending BingX destination rotation blocks new payouts';
    END IF;

    SELECT
        count(*),
        count(DISTINCT approval.approver_telegram_id),
        count(*) FILTER (WHERE approval.approval_role = 'proposer'),
        count(*) FILTER (WHERE approval.approval_role = 'reviewer')
    INTO approval_count, distinct_approvers, proposer_count, reviewer_count
    FROM bingx_payout_destination_approvals AS approval
    WHERE approval.destination_version_id = NEW.destination_version_id
      AND approval.address_fingerprint = (
          SELECT destination.address_fingerprint
          FROM bingx_payout_destination_versions AS destination
          WHERE destination.id = NEW.destination_version_id
      )
      AND approval.confirmed_asset = 'USDT'
      AND approval.confirmed_network = 'tron_shasta'
      AND approval.evidence_source = 'bingx_official_ui'
      AND approval.approved_at <= statement_timestamp()
      AND approval.expires_at > statement_timestamp()
      AND NOT EXISTS (
          SELECT 1
          FROM bingx_payout_destination_approval_events AS event
          WHERE event.approval_id = approval.id
      );

    IF approval_count <> 2
       OR distinct_approvers <> 2
       OR proposer_count <> 1
       OR reviewer_count <> 1 THEN
        RAISE EXCEPTION 'Payout destination lacks two current independent approvals';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_fee_payout_zz_destination_approval
BEFORE INSERT ON fee_payouts
FOR EACH ROW EXECUTE FUNCTION guard_fee_payout_destination_approval();
"""

_TREASURY_TESTNET_IDENTITY = """
CREATE OR REPLACE FUNCTION validate_treasury_testnet_identity() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    network_key text;
    network_family text;
    chain_id integer;
    is_testnet boolean;
BEGIN
    SELECT network.key, network.network_family, network.chain_id, network.is_testnet
    INTO network_key, network_family, chain_id, is_testnet
    FROM supported_networks AS network
    WHERE network.id = NEW.network_id;

    IF is_testnet IS NOT TRUE
       OR NOT (
           (network_key = 'ethereum'
            AND network_family = 'evm'
            AND chain_id = 11155111)
           OR (network_key = 'solana'
               AND network_family = 'solana'
               AND chain_id = 103)
           OR (network_key = 'tron_shasta'
               AND network_family = 'tron'
               AND chain_id IS NULL)
       ) THEN
        RAISE EXCEPTION
            'Treasury custody is restricted to Ethereum Sepolia, Solana Devnet, and TRON Shasta';
    END IF;
    RETURN NEW;
END;
$$;
"""

_TREASURY_TESTNET_IDENTITY_LEGACY = """
CREATE OR REPLACE FUNCTION validate_treasury_testnet_identity() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    network_key text;
    network_family text;
    chain_id integer;
    is_testnet boolean;
BEGIN
    SELECT network.key, network.network_family, network.chain_id, network.is_testnet
    INTO network_key, network_family, chain_id, is_testnet
    FROM supported_networks AS network
    WHERE network.id = NEW.network_id;

    IF is_testnet IS NOT TRUE
       OR NOT (
           (network_key = 'ethereum'
            AND network_family = 'evm'
            AND chain_id = 11155111)
           OR (network_key = 'solana'
               AND network_family = 'solana'
               AND chain_id = 103)
       ) THEN
        RAISE EXCEPTION
            'Treasury custody is restricted to Ethereum Sepolia and Solana Devnet';
    END IF;
    RETURN NEW;
END;
$$;
"""


def upgrade() -> None:
    op.add_column(
        "fee_payouts",
        sa.Column("intent_fingerprint", sa.String(length=64), nullable=True),
    )
    op.create_check_constraint(
        "ck_fee_payout_intent_fingerprint",
        "fee_payouts",
        "intent_fingerprint IS NULL OR intent_fingerprint ~ '^[0-9a-f]{64}$'",
    )
    op.execute(
        """
        CREATE FUNCTION guard_fee_payout_intent_fingerprint() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.intent_fingerprint IS NULL
                   OR NEW.intent_fingerprint !~ '^[0-9a-f]{64}$' THEN
                    RAISE EXCEPTION 'New fee payouts require a canonical intent fingerprint';
                END IF;
                RETURN NEW;
            END IF;
            IF NEW.intent_fingerprint IS DISTINCT FROM OLD.intent_fingerprint THEN
                RAISE EXCEPTION 'Fee payout intent fingerprint is immutable';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_fee_payout_intent_fingerprint
        BEFORE INSERT OR UPDATE ON fee_payouts
        FOR EACH ROW EXECUTE FUNCTION guard_fee_payout_intent_fingerprint();
        """
    )
    op.add_column(
        "bingx_payout_destination_versions",
        sa.Column("proposed_by_telegram_id", sa.BigInteger(), nullable=True),
    )
    op.add_column(
        "bingx_payout_destination_versions",
        sa.Column("proposed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.alter_column(
        "bingx_payout_destination_versions",
        "verified_at",
        nullable=True,
    )
    op.create_table(
        "bingx_payout_destination_approvals",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("destination_version_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("address_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("approver_telegram_id", sa.BigInteger(), nullable=False),
        sa.Column("approval_role", sa.String(length=16), nullable=False),
        sa.Column("confirmed_asset", sa.String(length=16), nullable=False),
        sa.Column("confirmed_network", sa.String(length=32), nullable=False),
        sa.Column("evidence_source", sa.String(length=32), nullable=False),
        sa.Column("evidence_reference", sa.String(length=512), nullable=False),
        sa.Column("evidence_hash", sa.String(length=64), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "address_fingerprint ~ '^[0-9a-f]{64}$'",
            name="ck_bingx_destination_approval_fingerprint",
        ),
        sa.CheckConstraint(
            "approver_telegram_id > 0",
            name="ck_bingx_destination_approval_actor",
        ),
        sa.CheckConstraint(
            "approval_role IN ('proposer', 'reviewer')",
            name="ck_bingx_destination_approval_role",
        ),
        sa.CheckConstraint(
            "confirmed_asset = 'USDT' AND confirmed_network = 'tron_shasta'",
            name="ck_bingx_destination_approval_asset_network",
        ),
        sa.CheckConstraint(
            "evidence_source = 'bingx_official_ui'",
            name="ck_bingx_destination_approval_evidence_source",
        ),
        sa.CheckConstraint(
            "length(trim(evidence_reference)) > 0 AND length(trim(reason)) > 0",
            name="ck_bingx_destination_approval_evidence_reason",
        ),
        sa.CheckConstraint(
            "evidence_hash IS NULL OR evidence_hash ~ '^[0-9a-f]{64}$'",
            name="ck_bingx_destination_approval_evidence_hash",
        ),
        sa.CheckConstraint(
            "expires_at > approved_at AND expires_at <= approved_at + interval '24 hours'",
            name="ck_bingx_destination_approval_expiry",
        ),
        sa.ForeignKeyConstraint(
            ["destination_version_id"],
            ["bingx_payout_destination_versions.id"],
            name="fk_bingx_destination_approval_version",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "destination_version_id",
            "approver_telegram_id",
            name="uq_bingx_destination_approval_actor",
        ),
        sa.UniqueConstraint(
            "destination_version_id",
            "approval_role",
            name="uq_bingx_destination_approval_role",
        ),
        sa.UniqueConstraint(
            "destination_version_id",
            "address_fingerprint",
            "approval_role",
            name="uq_bingx_destination_approval_fingerprint_role",
        ),
        sa.UniqueConstraint(
            "idempotency_key",
            name="uq_bingx_destination_approval_idempotency",
        ),
    )
    op.create_table(
        "bingx_payout_destination_approval_events",
        sa.Column("idempotency_key", sa.String(length=128), primary_key=True),
        sa.Column("approval_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("destination_version_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("actor_telegram_id", sa.BigInteger(), nullable=False),
        sa.Column("event_type", sa.String(length=16), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "actor_telegram_id > 0",
            name="ck_bingx_destination_approval_event_actor",
        ),
        sa.CheckConstraint(
            "event_type IN ('revoked', 'disputed')",
            name="ck_bingx_destination_approval_event_type",
        ),
        sa.CheckConstraint(
            "length(trim(reason)) > 0",
            name="ck_bingx_destination_approval_event_reason",
        ),
        sa.ForeignKeyConstraint(
            ["approval_id"],
            ["bingx_payout_destination_approvals.id"],
            name="fk_bingx_destination_approval_event_approval",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["destination_version_id"],
            ["bingx_payout_destination_versions.id"],
            name="fk_bingx_destination_approval_event_version",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "approval_id",
            "event_type",
            name="uq_bingx_destination_approval_event",
        ),
    )

    op.drop_constraint(
        "ck_bingx_payout_destination_status",
        "bingx_payout_destination_versions",
        type_="check",
    )
    op.create_check_constraint(
        "ck_bingx_payout_destination_status",
        "bingx_payout_destination_versions",
        "status IN ('pending_approval', 'active', 'suspended', 'retired', 'unverified')",
    )
    op.alter_column(
        "bingx_payout_destination_versions",
        "status",
        server_default=sa.text("'pending_approval'"),
    )
    op.drop_constraint(
        "ck_bingx_payout_destination_retirement",
        "bingx_payout_destination_versions",
        type_="check",
    )
    op.create_check_constraint(
        "ck_bingx_payout_destination_retirement",
        "bingx_payout_destination_versions",
        "(status = 'retired' AND retired_at IS NOT NULL AND retired_by IS NOT NULL "
        "AND length(trim(retirement_reason)) > 0) OR "
        "(status <> 'retired' AND retired_at IS NULL AND retired_by IS NULL "
        "AND retirement_reason IS NULL)",
    )

    op.execute(
        "DROP TRIGGER trg_bingx_payout_destination_version_immutable "
        "ON bingx_payout_destination_versions"
    )
    op.execute("DROP FUNCTION guard_bingx_payout_destination_version()")
    op.execute(
        "UPDATE bingx_payout_destination_versions SET status = 'unverified' WHERE status = 'active'"
    )

    op.drop_constraint(
        "ck_bingx_payout_destination_audit_type",
        "bingx_payout_destination_audit_events",
        type_="check",
    )
    op.create_check_constraint(
        "ck_bingx_payout_destination_audit_type",
        "bingx_payout_destination_audit_events",
        "event_type IN ('activated', 'retired', 'proposed', 'approval_granted', "
        "'approval_revoked', 'disputed', 'suspended')",
    )
    op.create_index(
        "uq_bingx_payout_destination_one_pending",
        "bingx_payout_destination_versions",
        ["exchange", "network_id", "asset_token_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending_approval'"),
    )

    op.execute(
        """
        CREATE FUNCTION guard_bingx_payout_destination_approval_append_only()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                RAISE EXCEPTION 'BingX destination approvals are append-only';
            END IF;
            PERFORM 1
            FROM bingx_payout_destination_versions AS destination
            WHERE destination.id = NEW.destination_version_id
              AND destination.status = 'pending_approval'
              AND destination.address_fingerprint = NEW.address_fingerprint
            FOR UPDATE;
            IF NOT FOUND
               OR NEW.approved_at > statement_timestamp()
               OR NEW.expires_at <= statement_timestamp() THEN
                RAISE EXCEPTION 'Approval must be current and match a pending destination';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_bingx_payout_destination_approval_append_only
        BEFORE INSERT OR UPDATE OR DELETE ON bingx_payout_destination_approvals
        FOR EACH ROW EXECUTE FUNCTION guard_bingx_payout_destination_approval_append_only();

        CREATE FUNCTION guard_bingx_payout_destination_approval_event()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                RAISE EXCEPTION 'BingX destination approval events are append-only';
            END IF;
            PERFORM 1
            FROM bingx_payout_destination_versions
            WHERE id = NEW.destination_version_id
            FOR UPDATE;
            IF NOT EXISTS (
                SELECT 1
                FROM bingx_payout_destination_approvals AS approval
                WHERE approval.id = NEW.approval_id
                  AND approval.destination_version_id = NEW.destination_version_id
            ) THEN
                RAISE EXCEPTION 'Approval event does not match its destination';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_bingx_payout_destination_approval_event
        BEFORE INSERT OR UPDATE OR DELETE ON bingx_payout_destination_approval_events
        FOR EACH ROW EXECUTE FUNCTION guard_bingx_payout_destination_approval_event();

        CREATE FUNCTION guard_bingx_payout_destination_audit_0025()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                RAISE EXCEPTION 'Payout destination audit events are append-only';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_bingx_payout_destination_audit_append_only_0025
        BEFORE UPDATE OR DELETE ON bingx_payout_destination_audit_events
        FOR EACH ROW EXECUTE FUNCTION guard_bingx_payout_destination_audit_0025();
        """
    )
    op.execute(_DESTINATION_INSERT_GUARD)
    op.execute(_DESTINATION_GUARD)
    op.execute(_PAYOUT_DESTINATION_APPROVAL_GUARD)
    op.execute(_TREASURY_TESTNET_IDENTITY)


def downgrade() -> None:
    bind = op.get_bind()
    has_approval_data = bind.execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM bingx_payout_destination_approvals) "
            "OR EXISTS (SELECT 1 FROM bingx_payout_destination_approval_events)"
        )
    ).scalar()
    has_unverified_destinations = bind.execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM bingx_payout_destination_versions "
            "WHERE status = 'unverified')"
        )
    ).scalar()
    has_new_destination_states = bind.execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM bingx_payout_destination_versions "
            "WHERE status IN ('pending_approval', 'suspended')) "
            "OR EXISTS (SELECT 1 FROM bingx_payout_destination_audit_events "
            "WHERE event_type NOT IN ('activated', 'retired'))"
        )
    ).scalar()
    if has_approval_data or has_unverified_destinations or has_new_destination_states:
        raise RuntimeError(
            "Cannot downgrade trusted BingX destination approvals without losing "
            "approval evidence or restoring unverified destinations as active"
        )

    has_fingerprinted_payouts = bind.execute(
        sa.text("SELECT EXISTS (SELECT 1 FROM fee_payouts WHERE intent_fingerprint IS NOT NULL)")
    ).scalar()
    if has_fingerprinted_payouts:
        raise RuntimeError(
            "Cannot downgrade trusted payout fingerprints without losing immutable intent evidence"
        )
    has_shasta_treasury_records = bind.execute(
        sa.text(
            """
            SELECT EXISTS (
                SELECT 1
                FROM treasury_custody_records AS custody
                JOIN supported_networks AS network
                  ON network.id = custody.network_id
                WHERE network.key = 'tron_shasta'
            ) OR EXISTS (
                SELECT 1
                FROM treasury_address_verifications AS verification
                JOIN supported_networks AS network
                  ON network.id = verification.network_id
                WHERE network.key = 'tron_shasta'
            ) OR EXISTS (
                SELECT 1
                FROM treasury_approval_policies AS policy
                JOIN supported_networks AS network
                  ON network.id = policy.network_id
                WHERE network.key = 'tron_shasta'
            )
            """
        )
    ).scalar()
    if has_shasta_treasury_records:
        raise RuntimeError("Cannot downgrade while Shasta Treasury custody evidence exists")

    op.execute("DROP TRIGGER IF EXISTS trg_fee_payout_zz_destination_approval ON fee_payouts")
    op.execute("DROP FUNCTION IF EXISTS guard_fee_payout_destination_approval()")
    op.execute("DROP TRIGGER IF EXISTS trg_fee_payout_intent_fingerprint ON fee_payouts")
    op.execute("DROP FUNCTION IF EXISTS guard_fee_payout_intent_fingerprint()")
    op.execute(
        "DROP TRIGGER IF EXISTS trg_bingx_payout_destination_insert_guard "
        "ON bingx_payout_destination_versions"
    )
    op.execute("DROP FUNCTION IF EXISTS guard_bingx_payout_destination_insert()")
    op.execute(
        "DROP TRIGGER IF EXISTS trg_bingx_payout_destination_approval_append_only "
        "ON bingx_payout_destination_approvals"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_bingx_payout_destination_approval_event "
        "ON bingx_payout_destination_approval_events"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_bingx_payout_destination_audit_append_only_0025 "
        "ON bingx_payout_destination_audit_events"
    )
    op.execute("DROP FUNCTION IF EXISTS guard_bingx_payout_destination_approval_append_only()")
    op.execute("DROP FUNCTION IF EXISTS guard_bingx_payout_destination_approval_event()")
    op.execute("DROP FUNCTION IF EXISTS guard_bingx_payout_destination_audit_0025()")
    op.execute(
        "DROP TRIGGER IF EXISTS trg_bingx_payout_destination_version_immutable "
        "ON bingx_payout_destination_versions"
    )
    op.execute("DROP FUNCTION IF EXISTS guard_bingx_payout_destination_version()")
    op.drop_index(
        "uq_bingx_payout_destination_one_pending",
        table_name="bingx_payout_destination_versions",
    )
    op.drop_constraint(
        "ck_bingx_payout_destination_audit_type",
        "bingx_payout_destination_audit_events",
        type_="check",
    )
    op.create_check_constraint(
        "ck_bingx_payout_destination_audit_type",
        "bingx_payout_destination_audit_events",
        "event_type IN ('activated', 'retired')",
    )
    op.drop_constraint(
        "ck_bingx_payout_destination_retirement",
        "bingx_payout_destination_versions",
        type_="check",
    )
    op.create_check_constraint(
        "ck_bingx_payout_destination_retirement",
        "bingx_payout_destination_versions",
        "(status = 'active' AND retired_at IS NULL AND retired_by IS NULL "
        "AND retirement_reason IS NULL) OR "
        "(status = 'retired' AND retired_at IS NOT NULL AND retired_by IS NOT NULL "
        "AND length(trim(retirement_reason)) > 0)",
    )
    op.drop_constraint(
        "ck_bingx_payout_destination_status",
        "bingx_payout_destination_versions",
        type_="check",
    )
    op.create_check_constraint(
        "ck_bingx_payout_destination_status",
        "bingx_payout_destination_versions",
        "status IN ('active', 'retired')",
    )
    op.alter_column(
        "bingx_payout_destination_versions",
        "status",
        server_default=sa.text("'active'"),
    )
    op.alter_column(
        "bingx_payout_destination_versions",
        "verified_at",
        nullable=False,
    )
    op.drop_column("bingx_payout_destination_versions", "proposed_at")
    op.drop_column("bingx_payout_destination_versions", "proposed_by_telegram_id")
    op.drop_table("bingx_payout_destination_approval_events")
    op.drop_table("bingx_payout_destination_approvals")
    op.drop_constraint(
        "ck_fee_payout_intent_fingerprint",
        "fee_payouts",
        type_="check",
    )
    op.drop_column("fee_payouts", "intent_fingerprint")
    op.execute(
        """
        CREATE FUNCTION guard_bingx_payout_destination_version() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'BingX payout destination versions are immutable';
            END IF;
            IF OLD.status <> 'active'
               OR NEW.status <> 'retired'
               OR NEW.retired_at IS NULL
               OR NEW.retired_by IS NULL
               OR length(trim(NEW.retirement_reason)) = 0 THEN
                RAISE EXCEPTION 'BingX payout destination may only be retired once';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_bingx_payout_destination_version_immutable
        BEFORE UPDATE OR DELETE ON bingx_payout_destination_versions
        FOR EACH ROW EXECUTE FUNCTION guard_bingx_payout_destination_version();
        """
    )
    op.execute(_TREASURY_TESTNET_IDENTITY_LEGACY)
