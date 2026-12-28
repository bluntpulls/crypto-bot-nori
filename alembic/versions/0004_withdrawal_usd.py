"""Persist normalized USD values for withdrawal limit enforcement.

Revision ID: 0004_withdrawal_usd
Revises: 0003_powerhouse
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004_withdrawal_usd"
down_revision = "0003_powerhouse"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "transactions",
        sa.Column("amount_usd", sa.Numeric(36, 18), nullable=True),
    )
    op.add_column(
        "withdrawal_requests",
        sa.Column("amount_usd", sa.Numeric(36, 18), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("withdrawal_requests", "amount_usd")
    op.drop_column("transactions", "amount_usd")
