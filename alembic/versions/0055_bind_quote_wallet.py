"""Bind internal transfer quotes to the recipient wallet."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0055_bind_quote_wallet"
down_revision = "0054_hash_check_passwords"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "transfer_quotes",
        sa.Column("recipient_wallet_id", sa.Integer(), nullable=True),
    )
    op.create_foreign_key(
        "fk_transfer_quote_recipient_wallet_owner",
        "transfer_quotes",
        "wallets",
        ["recipient_wallet_id", "recipient_user_id"],
        ["id", "user_id"],
        ondelete="RESTRICT",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_transfer_quote_recipient_wallet_owner",
        "transfer_quotes",
        type_="foreignkey",
    )
    op.drop_column("transfer_quotes", "recipient_wallet_id")
