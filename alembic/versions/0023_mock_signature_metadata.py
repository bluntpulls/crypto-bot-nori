"""Add mock signing metadata records for isolated provider integration.

Revision ID: 0023_mock_signature_metadata
Revises: 0022_signing_authorization
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0023_mock_signature_metadata"
down_revision = "0022_signing_authorization"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "treasury_signature_records",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("intent_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("authorization_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("provider_type", sa.String(length=32), nullable=False),
        sa.Column("signer_id", sa.String(length=128), nullable=False),
        sa.Column("public_key_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("payload_hash", sa.String(length=64), nullable=False),
        sa.Column("signature_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("signature_format", sa.String(length=32), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["intent_id"],
            ["treasury_settlement_intents.id"],
            name="fk_treasury_signature_intent",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["authorization_id"],
            ["treasury_signing_authorizations.id"],
            name="fk_treasury_signature_authorization",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "authorization_id",
            name="uq_treasury_signature_authorization",
        ),
        sa.UniqueConstraint(
            "intent_id",
            "signature_fingerprint",
            name="uq_treasury_signature_intent",
        ),
        sa.CheckConstraint(
            "provider_type IN ('mock_evm', 'mock_solana')",
            name="ck_treasury_signature_provider",
        ),
        sa.CheckConstraint(
            "length(trim(signature_fingerprint)) > 0",
            name="ck_treasury_signature_fingerprint",
        ),
        sa.CheckConstraint(
            "length(trim(public_key_fingerprint)) > 0",
            name="ck_treasury_signature_public_key",
        ),
    )
    op.execute(
        """
        CREATE FUNCTION guard_treasury_signature_record() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                RAISE EXCEPTION 'Treasury signature records are append-only';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_treasury_signature_append_only
        BEFORE UPDATE OR DELETE ON treasury_signature_records
        FOR EACH ROW EXECUTE FUNCTION guard_treasury_signature_record();
        """
    )


def downgrade() -> None:
    bind = op.get_bind()
    has_records = bind.execute(
        sa.text("SELECT EXISTS (SELECT 1 FROM treasury_signature_records)")
    ).scalar()
    if has_records:
        raise RuntimeError(
            "Cannot downgrade mock signature metadata while records exist"
        )
    op.execute(
        """
        DROP TRIGGER IF EXISTS trg_treasury_signature_append_only
            ON treasury_signature_records;
        DROP FUNCTION IF EXISTS guard_treasury_signature_record();
        """
    )
    op.drop_table("treasury_signature_records")
