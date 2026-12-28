"""Add payment_checks table.

Revision ID: 0002_checks
Revises: 0001_initial
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002_checks"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DO $$ BEGIN CREATE TYPE check_status AS ENUM ('active','claimed','cancelled','expired','failed'); EXCEPTION WHEN duplicate_object THEN NULL; END $$;")
    op.create_table(
        "payment_checks",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("code", sa.String(32), nullable=False),
        sa.Column("creator_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("creator_wallet_id", sa.Integer(), sa.ForeignKey("wallets.id"), nullable=False),
        sa.Column("network_id", sa.Integer(), sa.ForeignKey("supported_networks.id"), nullable=False),
        sa.Column("token_id", sa.Integer(), sa.ForeignKey("supported_tokens.id"), nullable=True),
        sa.Column("asset_symbol", sa.String(32), nullable=False),
        sa.Column("amount", sa.Numeric(36, 18), nullable=False),
        sa.Column(
            "status",
            postgresql.ENUM(
                "active",
                "claimed",
                "cancelled",
                "expired",
                "failed",
                name="check_status",
                create_type=False,
            ),
            nullable=False,
            server_default="active",
        ),
        sa.Column("claimer_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("claim_tx_id", sa.Integer(), sa.ForeignKey("transactions.id"), nullable=True),
        sa.Column("password", sa.String(64), nullable=True),
        sa.Column("note", sa.String(255), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_payment_checks_code", "payment_checks", ["code"], unique=True)
    op.create_index("ix_payment_checks_creator_user_id", "payment_checks", ["creator_user_id"])
    op.create_index("ix_payment_checks_creator_wallet_id", "payment_checks", ["creator_wallet_id"])


def downgrade() -> None:
    op.drop_index("ix_payment_checks_creator_wallet_id", table_name="payment_checks")
    op.drop_index("ix_payment_checks_creator_user_id", table_name="payment_checks")
    op.drop_index("ix_payment_checks_code", table_name="payment_checks")
    op.drop_table("payment_checks")
    op.execute("DROP TYPE IF EXISTS check_status")
