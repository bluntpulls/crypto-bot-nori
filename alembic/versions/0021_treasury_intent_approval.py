"""Add Treasury settlement intents, approvals, allowlists and audit events.

Revision ID: 0021_treasury_intent_approval
Revises: 0020_treasury_custody_foundation
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0021_treasury_intent_approval"
down_revision = "0020_treasury_custody_foundation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "treasury_approval_policies",
        sa.Column(
            "network_limit",
            sa.Numeric(36, 18),
            server_default="0",
            nullable=False,
        ),
    )
    op.add_column(
        "treasury_approval_policies",
        sa.Column(
            "asset_limit",
            sa.Numeric(36, 18),
            server_default="0",
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "ck_treasury_approval_network_limit",
        "treasury_approval_policies",
        "network_limit >= 0",
    )
    op.create_check_constraint(
        "ck_treasury_approval_asset_limit",
        "treasury_approval_policies",
        "asset_limit >= 0",
    )

    op.create_table(
        "treasury_destination_allowlist",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("treasury_account_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("network_id", sa.Integer(), nullable=False),
        sa.Column("asset_token_id", sa.Integer(), nullable=False),
        sa.Column("destination_address", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="active", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["treasury_account_id", "network_id", "asset_token_id"],
            [
                "treasury_accounts.id",
                "treasury_accounts.network_id",
                "treasury_accounts.asset_token_id",
            ],
            name="fk_treasury_allowlist_account_asset",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "treasury_account_id",
            "destination_address",
            name="uq_treasury_allowlist_address",
        ),
        sa.CheckConstraint(
            "status IN ('active', 'disabled')",
            name="ck_treasury_allowlist_status",
        ),
        sa.CheckConstraint(
            "length(trim(destination_address)) > 0",
            name="ck_treasury_allowlist_address",
        ),
    )

    op.create_table(
        "treasury_settlement_intents",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("treasury_account_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("network_id", sa.Integer(), nullable=False),
        sa.Column("asset_token_id", sa.Integer(), nullable=False),
        sa.Column("destination_address", sa.String(length=128), nullable=False),
        sa.Column("amount_base_units", sa.Numeric(36, 0), nullable=False),
        sa.Column("estimated_network_fee", sa.Numeric(36, 18), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("policy_version", sa.String(length=64), nullable=False),
        sa.Column("intent_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("owner_identity", sa.String(length=128), nullable=False),
        sa.Column(
            "status",
            sa.String(length=24),
            server_default="awaiting_approval",
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["treasury_account_id", "network_id", "asset_token_id"],
            [
                "treasury_accounts.id",
                "treasury_accounts.network_id",
                "treasury_accounts.asset_token_id",
            ],
            name="fk_treasury_intent_account_asset",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "idempotency_key",
            name="uq_treasury_intent_idempotency",
        ),
        sa.UniqueConstraint(
            "id",
            "treasury_account_id",
            "network_id",
            "asset_token_id",
            name="uq_treasury_intent_identity",
        ),
        sa.CheckConstraint(
            "amount_base_units > 0",
            name="ck_treasury_intent_amount",
        ),
        sa.CheckConstraint(
            "estimated_network_fee >= 0",
            name="ck_treasury_intent_network_fee",
        ),
        sa.CheckConstraint(
            "length(trim(intent_fingerprint)) = 64",
            name="ck_treasury_intent_fingerprint",
        ),
        sa.CheckConstraint(
            "length(trim(destination_address)) > 0",
            name="ck_treasury_intent_destination",
        ),
        sa.CheckConstraint(
            "status IN ('awaiting_approval', 'approved', 'rejected', "
            "'cancelled', 'expired')",
            name="ck_treasury_intent_status",
        ),
    )
    op.create_index(
        "ix_treasury_intent_status_created",
        "treasury_settlement_intents",
        ["status", "created_at"],
    )

    op.create_table(
        "treasury_settlement_approvals",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("intent_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("treasury_account_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("network_id", sa.Integer(), nullable=False),
        sa.Column("asset_token_id", sa.Integer(), nullable=False),
        sa.Column("actor_identity", sa.String(length=128), nullable=False),
        sa.Column("intent_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("approval_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            [
                "intent_id",
                "treasury_account_id",
                "network_id",
                "asset_token_id",
            ],
            [
                "treasury_settlement_intents.id",
                "treasury_settlement_intents.treasury_account_id",
                "treasury_settlement_intents.network_id",
                "treasury_settlement_intents.asset_token_id",
            ],
            name="fk_treasury_approval_intent_identity",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "intent_id",
            "actor_identity",
            name="uq_treasury_approval_actor",
        ),
        sa.UniqueConstraint(
            "intent_id",
            "idempotency_key",
            name="uq_treasury_approval_intent_key",
        ),
        sa.CheckConstraint(
            "status IN ('granted', 'rejected', 'revoked')",
            name="ck_treasury_settlement_approval_status",
        ),
        sa.CheckConstraint(
            "length(trim(intent_fingerprint)) = 64",
            name="ck_treasury_approval_fingerprint",
        ),
    )

    op.create_table(
        "treasury_settlement_audit_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("intent_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("actor_identity", sa.String(length=128), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("event_details", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["intent_id"],
            ["treasury_settlement_intents.id"],
            name="fk_treasury_audit_intent",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "length(trim(actor_identity)) > 0",
            name="ck_treasury_audit_actor",
        ),
        sa.CheckConstraint(
            "length(trim(event_type)) > 0",
            name="ck_treasury_audit_event_type",
        ),
    )

    op.execute(
        """
        CREATE FUNCTION guard_treasury_settlement_intent() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'Treasury settlement intents cannot be deleted';
            END IF;
            IF TG_OP = 'UPDATE' THEN
                IF (to_jsonb(NEW) - 'status') IS DISTINCT FROM
                   (to_jsonb(OLD) - 'status') THEN
                    RAISE EXCEPTION 'Treasury settlement intent parameters are immutable';
                END IF;
                IF OLD.status <> NEW.status AND NOT (
                    (OLD.status = 'awaiting_approval'
                     AND NEW.status IN ('approved', 'rejected', 'cancelled', 'expired'))
                    OR
                    (OLD.status = 'approved'
                     AND NEW.status = 'awaiting_approval')
                ) THEN
                    RAISE EXCEPTION 'Invalid Treasury settlement intent transition';
                END IF;
                IF NEW.status = 'approved'
                   AND NEW.expires_at <= now() THEN
                    RAISE EXCEPTION 'Expired Treasury settlement intent cannot be approved';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_treasury_settlement_intent_guard
        BEFORE UPDATE OR DELETE ON treasury_settlement_intents
        FOR EACH ROW EXECUTE FUNCTION guard_treasury_settlement_intent();

        CREATE FUNCTION guard_treasury_settlement_approval() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'Treasury settlement approvals cannot be deleted';
            END IF;
            IF TG_OP = 'UPDATE' THEN
                IF (to_jsonb(NEW) - 'status' - 'revoked_at')
                   IS DISTINCT FROM
                   (to_jsonb(OLD) - 'status' - 'revoked_at') THEN
                    RAISE EXCEPTION 'Treasury settlement approval parameters are immutable';
                END IF;
                IF OLD.status = 'revoked' THEN
                    RAISE EXCEPTION 'Revoked Treasury settlement approval cannot change';
                END IF;
                IF NEW.status = 'revoked' AND NEW.revoked_at IS NULL THEN
                    RAISE EXCEPTION 'Approval revocation requires a timestamp';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_treasury_settlement_approval_guard
        BEFORE UPDATE OR DELETE ON treasury_settlement_approvals
        FOR EACH ROW EXECUTE FUNCTION guard_treasury_settlement_approval();

        CREATE FUNCTION guard_treasury_settlement_audit() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                RAISE EXCEPTION 'Treasury settlement audit events are append-only';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_treasury_settlement_audit_append_only
        BEFORE UPDATE OR DELETE ON treasury_settlement_audit_events
        FOR EACH ROW EXECUTE FUNCTION guard_treasury_settlement_audit();
        """
    )


def downgrade() -> None:
    bind = op.get_bind()
    has_intents = bind.execute(
        sa.text("SELECT EXISTS (SELECT 1 FROM treasury_settlement_intents)")
    ).scalar()
    if has_intents:
        raise RuntimeError(
            "Cannot downgrade Treasury intent approval while settlement intents exist"
        )

    op.execute(
        """
        DROP TRIGGER IF EXISTS trg_treasury_settlement_audit_append_only
            ON treasury_settlement_audit_events;
        DROP TRIGGER IF EXISTS trg_treasury_settlement_approval_guard
            ON treasury_settlement_approvals;
        DROP TRIGGER IF EXISTS trg_treasury_settlement_intent_guard
            ON treasury_settlement_intents;
        DROP FUNCTION IF EXISTS guard_treasury_settlement_audit();
        DROP FUNCTION IF EXISTS guard_treasury_settlement_approval();
        DROP FUNCTION IF EXISTS guard_treasury_settlement_intent();
        """
    )
    op.drop_table("treasury_settlement_audit_events")
    op.drop_table("treasury_settlement_approvals")
    op.drop_index(
        "ix_treasury_intent_status_created",
        table_name="treasury_settlement_intents",
    )
    op.drop_table("treasury_settlement_intents")
    op.drop_table("treasury_destination_allowlist")
    op.drop_constraint(
        "ck_treasury_approval_asset_limit",
        "treasury_approval_policies",
        type_="check",
    )
    op.drop_constraint(
        "ck_treasury_approval_network_limit",
        "treasury_approval_policies",
        type_="check",
    )
    op.drop_column("treasury_approval_policies", "asset_limit")
    op.drop_column("treasury_approval_policies", "network_limit")
