"""Add immutable transfer quote snapshots.

Revision ID: 0013_transfer_quotes
Revises: 0012_tron_transaction_expiration
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0013_transfer_quotes"
down_revision = "0012_tron_transaction_expiration"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_wallet_id_user_id",
        "wallets",
        ["id", "user_id"],
    )
    op.create_unique_constraint(
        "uq_supported_token_id_network",
        "supported_tokens",
        ["id", "network_id"],
    )
    op.create_table(
        "transfer_quotes",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("wallet_id", sa.Integer(), nullable=False),
        sa.Column("operation_type", sa.String(length=24), nullable=False),
        sa.Column("network_id", sa.Integer(), nullable=False),
        sa.Column("asset_token_id", sa.Integer(), nullable=False),
        sa.Column("recipient_address", sa.String(length=128), nullable=True),
        sa.Column("recipient_user_id", sa.Integer(), nullable=True),
        sa.Column("amount", sa.Numeric(36, 18), nullable=False),
        sa.Column("recipient_amount", sa.Numeric(36, 18), nullable=False),
        sa.Column("amount_usd", sa.Numeric(36, 18), nullable=False),
        sa.Column("fee_token_id", sa.Integer(), nullable=False),
        sa.Column("platform_fee_amount", sa.Numeric(36, 18), nullable=False),
        sa.Column("platform_fee_usd", sa.Numeric(36, 18), nullable=False),
        sa.Column("network_fee_token_id", sa.Integer(), nullable=True),
        sa.Column("estimated_network_fee", sa.Numeric(36, 18), nullable=False),
        sa.Column("estimated_network_fee_usd", sa.Numeric(36, 18), nullable=False),
        sa.Column("maximum_network_fee", sa.Numeric(36, 18), nullable=True),
        sa.Column("maximum_network_fee_usd", sa.Numeric(36, 18), nullable=True),
        sa.Column("price_provenance", sa.JSON(), nullable=False),
        sa.Column("policy_version", sa.String(length=32), nullable=False),
        sa.Column("request_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="quoted", nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_transfer_quotes_user_id_users",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["wallet_id", "user_id"],
            ["wallets.id", "wallets.user_id"],
            name="fk_transfer_quote_wallet_owner",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["network_id"],
            ["supported_networks.id"],
            name="fk_transfer_quotes_network_id_supported_networks",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["asset_token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_transfer_quote_asset_network",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["fee_token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_transfer_quote_fee_asset_network",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["network_fee_token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_transfer_quote_network_fee_asset_network",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["recipient_user_id"],
            ["users.id"],
            name="fk_transfer_quotes_recipient_user_id_users",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("id", "operation_type", name="uq_transfer_quote_id_type"),
        sa.CheckConstraint(
            "operation_type IN ('withdrawal', 'ledger_transfer')",
            name="ck_transfer_quote_operation_type",
        ),
        sa.CheckConstraint(
            "status IN ('quoted', 'confirmed', 'expired', 'cancelled')",
            name="ck_transfer_quote_status",
        ),
        sa.CheckConstraint(
            "(operation_type = 'withdrawal' AND recipient_address IS NOT NULL "
            "AND length(trim(recipient_address)) > 0 AND recipient_user_id IS NULL "
            "AND network_fee_token_id IS NOT NULL) OR "
            "(operation_type = 'ledger_transfer' AND recipient_address IS NULL "
            "AND recipient_user_id IS NOT NULL AND recipient_user_id <> user_id "
            "AND network_fee_token_id IS NULL AND estimated_network_fee = 0 "
            "AND estimated_network_fee_usd = 0 AND maximum_network_fee IS NULL "
            "AND maximum_network_fee_usd IS NULL)",
            name="ck_transfer_quote_recipient_and_network_fee",
        ),
        sa.CheckConstraint(
            "amount > 0 AND recipient_amount > 0 AND amount_usd > 0 "
            "AND platform_fee_amount > 0 AND platform_fee_usd > 0 "
            "AND estimated_network_fee >= 0 AND estimated_network_fee_usd >= 0",
            name="ck_transfer_quote_positive_amounts",
        ),
        sa.CheckConstraint(
            "(maximum_network_fee IS NULL AND maximum_network_fee_usd IS NULL) OR "
            "(maximum_network_fee IS NOT NULL AND maximum_network_fee_usd IS NOT NULL "
            "AND maximum_network_fee >= estimated_network_fee "
            "AND maximum_network_fee_usd >= estimated_network_fee_usd)",
            name="ck_transfer_quote_network_fee_cap",
        ),
        sa.CheckConstraint(
            "expires_at > created_at",
            name="ck_transfer_quote_expiry",
        ),
    )
    op.create_index(
        "ix_transfer_quotes_user_expiry",
        "transfer_quotes",
        ["user_id", "expires_at"],
    )
    op.create_index(
        "ix_transfer_quotes_wallet_created",
        "transfer_quotes",
        ["wallet_id", "created_at"],
    )
    op.execute(
        """
        CREATE FUNCTION guard_transfer_quote_snapshot() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'transfer quote snapshots cannot be deleted';
            END IF;
            IF (to_jsonb(NEW) - 'status' - 'confirmed_at')
               IS DISTINCT FROM
               (to_jsonb(OLD) - 'status' - 'confirmed_at') THEN
                RAISE EXCEPTION 'transfer quote snapshot fields are immutable';
            END IF;
            IF OLD.status <> NEW.status THEN
                IF OLD.status <> 'quoted'
                   OR NEW.status NOT IN ('confirmed', 'expired', 'cancelled') THEN
                    RAISE EXCEPTION 'invalid transfer quote status transition';
                END IF;
                IF NEW.status = 'confirmed' AND NEW.confirmed_at IS NULL THEN
                    RAISE EXCEPTION 'confirmed quote requires confirmed_at';
                END IF;
                IF NEW.status = 'confirmed'
                   AND (NEW.confirmed_at < OLD.created_at
                        OR NEW.confirmed_at > OLD.expires_at
                        OR NEW.confirmed_at > statement_timestamp()
                        OR OLD.expires_at <= statement_timestamp()) THEN
                    RAISE EXCEPTION 'quote cannot be confirmed outside its validity window';
                END IF;
                IF NEW.status = 'expired'
                   AND OLD.expires_at > statement_timestamp() THEN
                    RAISE EXCEPTION 'quote cannot expire before its expiration time';
                END IF;
                IF NEW.status <> 'confirmed' AND NEW.confirmed_at IS NOT NULL THEN
                    RAISE EXCEPTION 'only a confirmed quote may have confirmed_at';
                END IF;
            ELSIF NEW.confirmed_at IS DISTINCT FROM OLD.confirmed_at THEN
                RAISE EXCEPTION 'quote confirmation timestamp is immutable';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_transfer_quote_snapshot_immutable
        BEFORE UPDATE OR DELETE ON transfer_quotes
        FOR EACH ROW EXECUTE FUNCTION guard_transfer_quote_snapshot();
        """
    )


def downgrade() -> None:
    has_quotes = op.get_bind().execute(
        sa.text("SELECT EXISTS (SELECT 1 FROM transfer_quotes)")
    ).scalar()
    if has_quotes:
        raise RuntimeError("Cannot drop transfer quotes while quote records exist")

    op.execute(
        "DROP TRIGGER trg_transfer_quote_snapshot_immutable ON transfer_quotes"
    )
    op.execute("DROP FUNCTION guard_transfer_quote_snapshot()")
    op.drop_index("ix_transfer_quotes_wallet_created", table_name="transfer_quotes")
    op.drop_index("ix_transfer_quotes_user_expiry", table_name="transfer_quotes")
    op.drop_table("transfer_quotes")
    op.drop_constraint("uq_supported_token_id_network", "supported_tokens", type_="unique")
    op.drop_constraint("uq_wallet_id_user_id", "wallets", type_="unique")
