"""Persist Treasury worker health across restarts.

Revision ID: 0039_treasury_worker_health
Revises: 0038_treasury_liquidity
"""

from __future__ import annotations

from alembic import op

revision = "0039_treasury_worker_health"
down_revision = "0038_treasury_liquidity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE treasury_worker_status (
            worker_name varchar(64) PRIMARY KEY,
            state varchar(16) NOT NULL
                CHECK (state IN (
                    'starting', 'healthy', 'degraded', 'stopped', 'disabled'
                )),
            last_started_at timestamptz,
            last_heartbeat_at timestamptz NOT NULL,
            last_successful_run_at timestamptz,
            consecutive_failures integer NOT NULL DEFAULT 0
                CHECK (consecutive_failures >= 0),
            processed_count integer NOT NULL DEFAULT 0
                CHECK (processed_count >= 0),
            last_error_code varchar(64)
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE treasury_worker_status")
