"""Add independent encrypted TRON wallet key storage.

Revision ID: 0010_tron_wallet_key
Revises: 0009_tron_shasta_schema
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0010_tron_wallet_key"
down_revision = "0009_tron_shasta_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "wallets",
        sa.Column("encrypted_tron_key", sa.Text(), nullable=True),
    )
    op.create_check_constraint(
        "ck_watch_only_tron_keyless",
        "wallets",
        "wallet_type <> 'watch_only' OR encrypted_tron_key IS NULL",
    )


def downgrade() -> None:
    bind = op.get_bind()
    has_encrypted_keys = bind.execute(
        sa.text("SELECT EXISTS (SELECT 1 FROM wallets WHERE encrypted_tron_key IS NOT NULL)")
    ).scalar()
    has_tron_addresses = bind.execute(
        sa.text(
            "SELECT EXISTS ("
            "SELECT 1 FROM wallet_addresses AS addresses "
            "JOIN supported_networks AS networks "
            "ON networks.id = addresses.network_id "
            "WHERE networks.network_family = 'tron'"
            ")"
        )
    ).scalar()
    if has_encrypted_keys or has_tron_addresses:
        raise RuntimeError(
            "Cannot drop TRON key storage while TRON key material or addresses exist"
        )

    op.drop_constraint("ck_watch_only_tron_keyless", "wallets", type_="check")
    op.drop_column("wallets", "encrypted_tron_key")
