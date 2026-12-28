"""Add encrypted Solana wallet key storage.

Revision ID: 0007_wallet_solana_key
Revises: 0006_wallet_integrity
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007_wallet_solana_key"
down_revision = "0006_wallet_integrity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "wallets",
        sa.Column("encrypted_solana_key", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    has_encrypted_keys = op.get_bind().execute(
        sa.text(
            "SELECT EXISTS ("
            "SELECT 1 FROM wallets WHERE encrypted_solana_key IS NOT NULL"
            ")"
        )
    ).scalar()
    if has_encrypted_keys:
        raise RuntimeError(
            "Cannot drop encrypted_solana_key while wallet ciphertext exists"
        )
    op.drop_column("wallets", "encrypted_solana_key")
