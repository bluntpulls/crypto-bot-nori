"""Powerhouse: check restrictions, ledger, invoices.

Revision ID: 0003_powerhouse
Revises: 0002_checks
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003_powerhouse"
down_revision = "0002_checks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "payment_checks",
        sa.Column("max_activations", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column(
        "payment_checks",
        sa.Column("activations_used", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "payment_checks",
        sa.Column("allowed_username", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "payment_checks",
        sa.Column("required_chat_id", sa.BigInteger(), nullable=True),
    )
    op.add_column(
        "payment_checks",
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.execute(
        "DO $$ BEGIN CREATE TYPE ledger_kind AS ENUM "
        "('transfer','check_claim','invoice_pay','adjust'); "
        "EXCEPTION WHEN duplicate_object THEN NULL; END $$;"
    )
    op.create_table(
        "ledger_entries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False, index=True),
        sa.Column("counterparty_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("network_id", sa.Integer(), sa.ForeignKey("supported_networks.id"), nullable=False),
        sa.Column("asset_symbol", sa.String(32), nullable=False),
        sa.Column("amount", sa.Numeric(36, 18), nullable=False),
        sa.Column(
            "kind",
            postgresql.ENUM(
                "transfer",
                "check_claim",
                "invoice_pay",
                "adjust",
                name="ledger_kind",
                create_type=False,
            ),
            nullable=False,
        ),
        sa.Column("ref", sa.String(128), nullable=True),
        sa.Column("note", sa.String(255), nullable=True),
    )
    op.create_index("ix_ledger_entries_user_asset", "ledger_entries", ["user_id", "network_id", "asset_symbol"])

    op.execute(
        "DO $$ BEGIN CREATE TYPE invoice_status AS ENUM "
        "('active','paid','cancelled','expired'); "
        "EXCEPTION WHEN duplicate_object THEN NULL; END $$;"
    )
    op.create_table(
        "payment_invoices",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("code", sa.String(32), nullable=False),
        sa.Column("creator_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False, index=True),
        sa.Column("network_id", sa.Integer(), sa.ForeignKey("supported_networks.id"), nullable=False),
        sa.Column("token_id", sa.Integer(), sa.ForeignKey("supported_tokens.id"), nullable=True),
        sa.Column("asset_symbol", sa.String(32), nullable=False),
        sa.Column("amount", sa.Numeric(36, 18), nullable=False),
        sa.Column(
            "status",
            postgresql.ENUM(
                "active",
                "paid",
                "cancelled",
                "expired",
                name="invoice_status",
                create_type=False,
            ),
            nullable=False,
            server_default="active",
        ),
        sa.Column("payer_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("note", sa.String(255), nullable=True),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_payment_invoices_code", "payment_invoices", ["code"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_payment_invoices_code", table_name="payment_invoices")
    op.drop_table("payment_invoices")
    op.execute("DROP TYPE IF EXISTS invoice_status")
    op.drop_index("ix_ledger_entries_user_asset", table_name="ledger_entries")
    op.drop_table("ledger_entries")
    op.execute("DROP TYPE IF EXISTS ledger_kind")
    op.drop_column("payment_checks", "expires_at")
    op.drop_column("payment_checks", "required_chat_id")
    op.drop_column("payment_checks", "allowed_username")
    op.drop_column("payment_checks", "activations_used")
    op.drop_column("payment_checks", "max_activations")
