"""Add replay-bound Treasury signing authorization records.

Revision ID: 0022_signing_authorization
Revises: 0021_treasury_intent_approval
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0022_signing_authorization"
down_revision = "0021_treasury_intent_approval"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "treasury_signing_authorizations",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("intent_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("signer_id", sa.String(length=128), nullable=False),
        sa.Column("signer_public_key_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("signing_request_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("payload_hash", sa.String(length=64), nullable=False),
        sa.Column("replay_key", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="active", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["intent_id"],
            ["treasury_settlement_intents.id"],
            name="fk_treasury_signing_authorization_intent",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("replay_key", name="uq_treasury_signing_replay_key"),
        sa.CheckConstraint(
            "length(signing_request_fingerprint) = 64",
            name="ck_treasury_signing_request_fingerprint",
        ),
        sa.CheckConstraint(
            "length(signer_public_key_fingerprint) = 64",
            name="ck_treasury_signing_public_key_fingerprint",
        ),
        sa.CheckConstraint(
            "length(payload_hash) = 64",
            name="ck_treasury_signing_payload_hash",
        ),
        sa.CheckConstraint(
            "length(trim(replay_key)) > 0",
            name="ck_treasury_signing_replay_key",
        ),
        sa.CheckConstraint(
            "status IN ('active', 'consumed', 'revoked')",
            name="ck_treasury_signing_authorization_status",
        ),
    )
    op.execute(
        """
        CREATE FUNCTION guard_treasury_signing_authorization() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'Treasury signing authorizations cannot be deleted';
            END IF;
            IF TG_OP = 'UPDATE' THEN
                IF (to_jsonb(NEW) - 'status' - 'consumed_at')
                   IS DISTINCT FROM
                   (to_jsonb(OLD) - 'status' - 'consumed_at') THEN
                    RAISE EXCEPTION 'Treasury signing authorization parameters are immutable';
                END IF;
                IF OLD.status <> 'active' THEN
                    RAISE EXCEPTION 'Treasury signing authorization is already final';
                END IF;
                IF NEW.status = 'consumed' AND NEW.consumed_at IS NULL THEN
                    RAISE EXCEPTION 'Consumed signing authorization requires consumed_at';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_treasury_signing_authorization_guard
        BEFORE UPDATE OR DELETE ON treasury_signing_authorizations
        FOR EACH ROW EXECUTE FUNCTION guard_treasury_signing_authorization();
        """
    )


def downgrade() -> None:
    bind = op.get_bind()
    has_authorizations = bind.execute(
        sa.text("SELECT EXISTS (SELECT 1 FROM treasury_signing_authorizations)")
    ).scalar()
    if has_authorizations:
        raise RuntimeError(
            "Cannot downgrade Treasury signing authorization while records exist"
        )
    op.execute(
        """
        DROP TRIGGER IF EXISTS trg_treasury_signing_authorization_guard
            ON treasury_signing_authorizations;
        DROP FUNCTION IF EXISTS guard_treasury_signing_authorization();
        """
    )
    op.drop_table("treasury_signing_authorizations")
