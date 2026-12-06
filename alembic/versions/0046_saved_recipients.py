"""Add persistent owner-scoped saved recipients."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0046_saved_recipients"
down_revision = "0045_telegram_user_access"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "saved_recipients",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("network_id", sa.Integer(), nullable=False),
        sa.Column("token_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("address", sa.String(length=255), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "length(trim(name)) BETWEEN 1 AND 64",
            name="ck_saved_recipient_name_length",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], ondelete="CASCADE",
            name="fk_saved_recipients_user_id_users",
        ),
        sa.ForeignKeyConstraint(
            ["network_id"], ["supported_networks.id"], ondelete="RESTRICT",
            name="fk_saved_recipients_network_id_supported_networks",
        ),
        sa.ForeignKeyConstraint(
            ["token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            ondelete="RESTRICT",
            name="fk_saved_recipient_token_network",
        ),
    )
    op.create_index(
        "ix_saved_recipients_user_id",
        "saved_recipients",
        ["user_id"],
    )
    op.create_index(
        "uq_saved_recipient_owner_network_token_name",
        "saved_recipients",
        ["user_id", "network_id", "token_id", sa.text("lower(name)")],
        unique=True,
    )
    op.create_index(
        "ix_saved_recipients_user_name",
        "saved_recipients",
        ["user_id", "name"],
    )


def downgrade() -> None:
    op.drop_index("ix_saved_recipients_user_name", table_name="saved_recipients")
    op.drop_index(
        "uq_saved_recipient_owner_network_token_name",
        table_name="saved_recipients",
    )
    op.drop_index("ix_saved_recipients_user_id", table_name="saved_recipients")
    op.drop_table("saved_recipients")
