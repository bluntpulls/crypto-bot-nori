"""Add canonical in-flight tx statuses and EVM nonce reservations."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0080_ledger_status_nonce_lock"
down_revision = "0079_tron_deposit_activation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE tx_status ADD VALUE IF NOT EXISTS 'created'")
        op.execute("ALTER TYPE tx_status ADD VALUE IF NOT EXISTS 'signed'")
        op.execute("ALTER TYPE tx_status ADD VALUE IF NOT EXISTS 'broadcasted'")

    op.create_table(
        "evm_nonce_reservations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("network_id", sa.Integer(), nullable=False),
        sa.Column("sender_address", sa.String(length=64), nullable=False),
        sa.Column("next_nonce", sa.BigInteger(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint("next_nonce >= 0", name="ck_evm_nonce_reservation_next"),
        sa.ForeignKeyConstraint(
            ["network_id"],
            ["supported_networks.id"],
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "network_id",
            "sender_address",
            name="uq_evm_nonce_reservation_network_sender",
        ),
    )
    op.create_index(
        "ix_evm_nonce_reservation_sender",
        "evm_nonce_reservations",
        ["sender_address"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_evm_nonce_reservation_sender",
        table_name="evm_nonce_reservations",
    )
    op.drop_table("evm_nonce_reservations")
    # PostgreSQL cannot drop enum values safely; leave added tx_status values.
