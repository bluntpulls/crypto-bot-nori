"""Persist TRON deposit worker health and scan progress.

Revision ID: 0028_tron_deposit_worker_status
Revises: 0027_tron_deposit_accounting
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0028_tron_deposit_worker_status"
down_revision = "0027_tron_deposit_accounting"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "tron_deposit_worker_status",
        sa.Column("worker_name", sa.String(length=64), primary_key=True),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("last_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_successful_scan_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_wallet_address_id", sa.Integer(), nullable=True),
        sa.Column("addresses_processed", sa.Integer(), server_default="0", nullable=False),
        sa.Column("ranges_processed", sa.Integer(), server_default="0", nullable=False),
        sa.Column("consecutive_failures", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_error_code", sa.String(length=64), nullable=True),
        sa.CheckConstraint(
            "state IN ('starting', 'healthy', 'degraded', 'stopping', 'stopped')",
            name="ck_tron_deposit_worker_status_state",
        ),
        sa.CheckConstraint(
            "consecutive_failures >= 0 AND addresses_processed >= 0 "
            "AND ranges_processed >= 0",
            name="ck_tron_deposit_worker_status_counts",
        ),
    )


def downgrade() -> None:
    op.drop_table("tron_deposit_worker_status")
