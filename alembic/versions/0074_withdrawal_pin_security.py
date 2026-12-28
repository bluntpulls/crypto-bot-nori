"""Add personal withdrawal PIN security fields."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0074_withdrawal_pin_security"
down_revision = "0073_ethereum_mainnet_usdt_identity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("withdrawal_pin_hash", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column(
            "withdrawal_pin_failed_attempts",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "users",
        sa.Column("withdrawal_pin_locked_until", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column("withdrawal_pin_updated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint(
        "ck_users_withdrawal_pin_failed_attempts",
        "users",
        "withdrawal_pin_failed_attempts >= 0 "
        "AND withdrawal_pin_failed_attempts <= 5",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_users_withdrawal_pin_failed_attempts",
        "users",
        type_="check",
    )
    op.drop_column("users", "withdrawal_pin_updated_at")
    op.drop_column("users", "withdrawal_pin_locked_until")
    op.drop_column("users", "withdrawal_pin_failed_attempts")
    op.drop_column("users", "withdrawal_pin_hash")
