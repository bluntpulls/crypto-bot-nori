"""Persist parameter-bound Mini App financial operation identities.

Revision ID: 0008_miniapp_operation_identity
Revises: 0007_wallet_solana_key
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0008_miniapp_operation_identity"
down_revision = "0007_wallet_solana_key"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "miniapp_operations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("request_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("operation_type", sa.String(length=24), nullable=False),
        sa.Column(
            "status",
            sa.String(length=16),
            server_default="pending",
            nullable=False,
        ),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("wallet_id", sa.Integer(), nullable=False),
        sa.Column("transaction_id", sa.Integer(), nullable=True),
        sa.Column("ledger_ref", sa.String(length=128), nullable=True),
        sa.Column("platform_fee_amount", sa.Numeric(36, 18), nullable=True),
        sa.Column("platform_fee_usd", sa.Numeric(36, 18), nullable=True),
        sa.Column("fee_collector_user_id", sa.Integer(), nullable=True),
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
            ["user_id"],
            ["users.id"],
            name="fk_miniapp_operations_user_id_users",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["wallet_id"],
            ["wallets.id"],
            name="fk_miniapp_operations_wallet_id_wallets",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["transaction_id"],
            ["transactions.id"],
            name="fk_miniapp_operations_transaction_id_transactions",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["fee_collector_user_id"],
            ["users.id"],
            name="fk_miniapp_operations_fee_collector_user_id_users",
            ondelete="SET NULL",
        ),
        sa.UniqueConstraint(
            "idempotency_key",
            name="uq_miniapp_operation_idempotency_key",
        ),
        sa.UniqueConstraint("transaction_id", name="uq_miniapp_operations_transaction_id"),
        sa.CheckConstraint(
            "operation_type IN ('withdrawal', 'ledger_transfer')",
            name="ck_miniapp_operation_type",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'completed', 'failed')",
            name="ck_miniapp_operation_status",
        ),
    )
    op.create_index(
        "ix_miniapp_operations_user_id",
        "miniapp_operations",
        ["user_id"],
    )
    op.create_index(
        "ix_miniapp_operations_wallet_id",
        "miniapp_operations",
        ["wallet_id"],
    )


def downgrade() -> None:
    has_operations = op.get_bind().execute(
        sa.text("SELECT EXISTS (SELECT 1 FROM miniapp_operations)")
    ).scalar()
    if has_operations:
        raise RuntimeError(
            "Cannot drop miniapp_operations while idempotency records exist"
        )
    op.drop_index("ix_miniapp_operations_wallet_id", table_name="miniapp_operations")
    op.drop_index("ix_miniapp_operations_user_id", table_name="miniapp_operations")
    op.drop_table("miniapp_operations")
