"""Add personal withdrawal PIN security fields."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0077_withdrawal_pin_security"
down_revision = "0075_tron_pin_authorized_withdrawals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    columns = {
        row[0]
        for row in bind.execute(
            sa.text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'users'"
            )
        )
    }
    if {
        "withdrawal_pin_hash",
        "withdrawal_pin_failed_attempts",
        "withdrawal_pin_locked_until",
        "withdrawal_pin_updated_at",
    }.issubset(columns):
        return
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
    # PIN security columns are owned by the 0074/0075 legacy lineage.
    # This compatibility revision intentionally leaves them in place.
    return
