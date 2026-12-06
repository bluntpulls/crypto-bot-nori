"""Add Treasury custody identities and provider-neutral signer metadata.

Revision ID: 0020_treasury_custody_foundation
Revises: 0019_transfer_quote_idempotency
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0020_treasury_custody_foundation"
down_revision = "0019_transfer_quote_idempotency"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "treasury_custody_records",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("treasury_account_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("network_id", sa.Integer(), nullable=False),
        sa.Column("asset_token_id", sa.Integer(), nullable=False),
        sa.Column("custody_mode", sa.String(length=32), nullable=False),
        sa.Column("custody_provider", sa.String(length=128), nullable=False),
        sa.Column(
            "status",
            sa.String(length=16),
            server_default="pending",
            nullable=False,
        ),
        sa.Column(
            "key_rotation_interval_days",
            sa.Integer(),
            server_default="90",
            nullable=False,
        ),
        sa.Column("last_rotation_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_rotation_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.ForeignKeyConstraint(
            ["treasury_account_id", "network_id", "asset_token_id"],
            [
                "treasury_accounts.id",
                "treasury_accounts.network_id",
                "treasury_accounts.asset_token_id",
            ],
            name="fk_treasury_custody_account_asset",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "treasury_account_id",
            name="uq_treasury_custody_account",
        ),
        sa.UniqueConstraint(
            "id",
            "treasury_account_id",
            name="uq_treasury_custody_id_account",
        ),
        sa.CheckConstraint(
            "custody_mode IN ('external_signer', 'hsm', 'kms')",
            name="ck_treasury_custody_mode",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'active', 'disabled', 'rotating')",
            name="ck_treasury_custody_status",
        ),
        sa.CheckConstraint(
            "key_rotation_interval_days >= 1",
            name="ck_treasury_custody_rotation_interval",
        ),
        sa.CheckConstraint(
            "length(trim(custody_provider)) > 0",
            name="ck_treasury_custody_provider",
        ),
    )

    op.create_table(
        "treasury_signer_identities",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("custody_record_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("treasury_account_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("external_signer_id", sa.String(length=128), nullable=False),
        sa.Column("public_key_fingerprint", sa.String(length=128), nullable=False),
        sa.Column(
            "status",
            sa.String(length=16),
            server_default="pending",
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("rotated_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["custody_record_id", "treasury_account_id"],
            [
                "treasury_custody_records.id",
                "treasury_custody_records.treasury_account_id",
            ],
            name="fk_treasury_signer_custody_account",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "custody_record_id",
            "external_signer_id",
            name="uq_treasury_signer_external_id",
        ),
        sa.UniqueConstraint(
            "custody_record_id",
            "public_key_fingerprint",
            name="uq_treasury_signer_fingerprint",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'active', 'rotated', 'disabled')",
            name="ck_treasury_signer_status",
        ),
        sa.CheckConstraint(
            "length(trim(external_signer_id)) > 0",
            name="ck_treasury_signer_external_id",
        ),
        sa.CheckConstraint(
            "length(trim(public_key_fingerprint)) > 0",
            name="ck_treasury_signer_fingerprint",
        ),
    )
    op.create_index(
        "uq_treasury_signer_one_active",
        "treasury_signer_identities",
        ["custody_record_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )

    op.create_table(
        "treasury_address_verifications",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("treasury_account_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("network_id", sa.Integer(), nullable=False),
        sa.Column("asset_token_id", sa.Integer(), nullable=False),
        sa.Column("address", sa.String(length=128), nullable=False),
        sa.Column("public_key_fingerprint", sa.String(length=128), nullable=False),
        sa.Column("verification_method", sa.String(length=64), nullable=False),
        sa.Column(
            "status",
            sa.String(length=16),
            server_default="pending",
            nullable=False,
        ),
        sa.Column("evidence_hash", sa.String(length=128), nullable=True),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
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
            name="fk_treasury_address_account_asset",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "treasury_account_id",
            "address",
            name="uq_treasury_address_account",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'verified', 'rejected', 'expired')",
            name="ck_treasury_address_verification_status",
        ),
        sa.CheckConstraint(
            "length(trim(address)) > 0",
            name="ck_treasury_address_verification_address",
        ),
        sa.CheckConstraint(
            "length(trim(public_key_fingerprint)) > 0",
            name="ck_treasury_address_verification_fingerprint",
        ),
    )

    op.create_table(
        "treasury_approval_policies",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("treasury_account_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("network_id", sa.Integer(), nullable=False),
        sa.Column("asset_token_id", sa.Integer(), nullable=False),
        sa.Column(
            "requires_two_approvers",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "per_transaction_limit",
            sa.Numeric(36, 18),
            server_default="0",
            nullable=False,
        ),
        sa.Column(
            "daily_limit",
            sa.Numeric(36, 18),
            server_default="0",
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.String(length=16),
            server_default="active",
            nullable=False,
        ),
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
        sa.ForeignKeyConstraint(
            ["treasury_account_id", "network_id", "asset_token_id"],
            [
                "treasury_accounts.id",
                "treasury_accounts.network_id",
                "treasury_accounts.asset_token_id",
            ],
            name="fk_treasury_approval_account_asset",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "treasury_account_id",
            name="uq_treasury_approval_account",
        ),
        sa.CheckConstraint(
            "status IN ('active', 'disabled')",
            name="ck_treasury_approval_status",
        ),
        sa.CheckConstraint(
            "per_transaction_limit >= 0",
            name="ck_treasury_approval_per_limit",
        ),
        sa.CheckConstraint(
            "daily_limit >= 0",
            name="ck_treasury_approval_daily_limit",
        ),
    )

    op.execute(
        """
        CREATE FUNCTION validate_treasury_testnet_identity() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            network_key text;
            network_family text;
            chain_id integer;
            is_testnet boolean;
        BEGIN
            SELECT n.key, n.network_family, n.chain_id, n.is_testnet
            INTO network_key, network_family, chain_id, is_testnet
            FROM supported_networks AS n
            WHERE n.id = NEW.network_id;

            IF NOT is_testnet
               OR NOT (
                   (network_key = 'ethereum'
                    AND network_family = 'evm'
                    AND chain_id = 11155111)
                   OR
                   (network_key = 'solana'
                    AND network_family = 'solana'
                    AND chain_id = 103)
               ) THEN
                RAISE EXCEPTION
                    'Treasury custody is restricted to Ethereum Sepolia and Solana Devnet';
            END IF;
            RETURN NEW;
        END;
        $$;

        CREATE TRIGGER trg_treasury_custody_testnet
        BEFORE INSERT OR UPDATE ON treasury_custody_records
        FOR EACH ROW EXECUTE FUNCTION validate_treasury_testnet_identity();

        CREATE TRIGGER trg_treasury_address_testnet
        BEFORE INSERT OR UPDATE ON treasury_address_verifications
        FOR EACH ROW EXECUTE FUNCTION validate_treasury_testnet_identity();

        CREATE TRIGGER trg_treasury_approval_testnet
        BEFORE INSERT OR UPDATE ON treasury_approval_policies
        FOR EACH ROW EXECUTE FUNCTION validate_treasury_testnet_identity();

        CREATE FUNCTION guard_treasury_custody_record() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'Treasury custody records cannot be deleted';
            END IF;
            IF (to_jsonb(NEW) - 'status' - 'last_rotation_at'
                - 'next_rotation_at' - 'updated_at')
               IS DISTINCT FROM
               (to_jsonb(OLD) - 'status' - 'last_rotation_at'
                - 'next_rotation_at' - 'updated_at') THEN
                RAISE EXCEPTION 'Treasury custody identity is immutable';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_treasury_custody_guard
        BEFORE UPDATE OR DELETE ON treasury_custody_records
        FOR EACH ROW EXECUTE FUNCTION guard_treasury_custody_record();

        CREATE FUNCTION guard_treasury_signer_identity() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'Treasury signer identities cannot be deleted';
            END IF;
            IF (to_jsonb(NEW) - 'status' - 'rotated_at')
               IS DISTINCT FROM
               (to_jsonb(OLD) - 'status' - 'rotated_at') THEN
                RAISE EXCEPTION 'Treasury signer identity is immutable';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_treasury_signer_guard
        BEFORE UPDATE OR DELETE ON treasury_signer_identities
        FOR EACH ROW EXECUTE FUNCTION guard_treasury_signer_identity();

        CREATE FUNCTION guard_treasury_address_verification() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'Treasury address verification records cannot be deleted';
            END IF;
            IF (to_jsonb(NEW) - 'status' - 'evidence_hash' - 'verified_at')
               IS DISTINCT FROM
               (to_jsonb(OLD) - 'status' - 'evidence_hash' - 'verified_at') THEN
                RAISE EXCEPTION 'Treasury address verification identity is immutable';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_treasury_address_guard
        BEFORE UPDATE OR DELETE ON treasury_address_verifications
        FOR EACH ROW EXECUTE FUNCTION guard_treasury_address_verification();

        CREATE FUNCTION require_verified_treasury_activation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.status = 'active' THEN
                IF NOT EXISTS (
                    SELECT 1
                    FROM treasury_accounts AS account
                    JOIN treasury_address_verifications AS address
                      ON address.treasury_account_id = account.id
                     AND address.status = 'verified'
                    JOIN treasury_signer_identities AS signer
                      ON signer.treasury_account_id = account.id
                     AND signer.status = 'active'
                     AND signer.public_key_fingerprint = address.public_key_fingerprint
                    WHERE account.id = NEW.treasury_account_id
                      AND account.status = 'active'
                      AND account.address = address.address
                ) THEN
                    RAISE EXCEPTION
                        'Active Treasury custody requires a verified address '
                        'and active matching signer';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_treasury_custody_activation
        BEFORE INSERT OR UPDATE ON treasury_custody_records
        FOR EACH ROW EXECUTE FUNCTION require_verified_treasury_activation();
        """
    )


def downgrade() -> None:
    bind = op.get_bind()
    row_count = bind.execute(
        sa.text(
            """
            SELECT
                (SELECT count(*) FROM treasury_custody_records)
                + (SELECT count(*) FROM treasury_signer_identities)
                + (SELECT count(*) FROM treasury_address_verifications)
                + (SELECT count(*) FROM treasury_approval_policies)
            """
        )
    ).scalar()
    if row_count:
        raise RuntimeError(
            "Cannot downgrade Treasury custody foundation while custody records are in use"
        )

    op.execute(
        """
        DROP TRIGGER IF EXISTS trg_treasury_custody_activation ON treasury_custody_records;
        DROP TRIGGER IF EXISTS trg_treasury_custody_guard ON treasury_custody_records;
        DROP TRIGGER IF EXISTS trg_treasury_signer_guard ON treasury_signer_identities;
        DROP TRIGGER IF EXISTS trg_treasury_address_guard ON treasury_address_verifications;
        DROP TRIGGER IF EXISTS trg_treasury_custody_testnet ON treasury_custody_records;
        DROP TRIGGER IF EXISTS trg_treasury_address_testnet ON treasury_address_verifications;
        DROP TRIGGER IF EXISTS trg_treasury_approval_testnet ON treasury_approval_policies;
        DROP FUNCTION IF EXISTS require_verified_treasury_activation();
        DROP FUNCTION IF EXISTS guard_treasury_custody_record();
        DROP FUNCTION IF EXISTS guard_treasury_signer_identity();
        DROP FUNCTION IF EXISTS guard_treasury_address_verification();
        DROP FUNCTION IF EXISTS validate_treasury_testnet_identity();
        """
    )
    op.drop_table("treasury_approval_policies")
    op.drop_table("treasury_address_verifications")
    op.drop_index(
        "uq_treasury_signer_one_active",
        table_name="treasury_signer_identities",
    )
    op.drop_table("treasury_signer_identities")
    op.drop_table("treasury_custody_records")
