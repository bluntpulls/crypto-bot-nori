"""Add persistent Telegram user access approvals.

Existing users without an access row are denied by default and must request
access with /start, then be approved by a configured administrator.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0045_telegram_user_access"
down_revision = "0044_worker_instance_monitoring"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "telegram_user_access",
        sa.Column(
            "telegram_id",
            sa.BigInteger(),
            primary_key=True,
            autoincrement=False,
        ),
        sa.Column("username", sa.String(length=255), nullable=True),
        sa.Column(
            "language",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'ru'"),
        ),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'pending'"),
        ),
        sa.Column(
            "requested_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reviewed_by", sa.BigInteger(), nullable=True),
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
            "status IN ('pending', 'approved', 'blocked')",
            name="ck_telegram_user_access_status",
        ),
    )
    op.create_index(
        "ix_telegram_user_access_status_requested_at",
        "telegram_user_access",
        ["status", "requested_at"],
    )
    op.create_table(
        "telegram_user_access_events",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("telegram_id", sa.BigInteger(), nullable=False),
        sa.Column("event_type", sa.String(length=16), nullable=False),
        sa.Column("admin_telegram_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "event_type IN ('approved', 'blocked')",
            name="ck_telegram_user_access_event_type",
        ),
    )
    op.create_index(
        "ix_telegram_user_access_events_telegram_id",
        "telegram_user_access_events",
        ["telegram_id", "id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_telegram_user_access_events_telegram_id",
        table_name="telegram_user_access_events",
    )
    op.drop_table("telegram_user_access_events")
    op.drop_index(
        "ix_telegram_user_access_status_requested_at",
        table_name="telegram_user_access",
    )
    op.drop_table("telegram_user_access")
