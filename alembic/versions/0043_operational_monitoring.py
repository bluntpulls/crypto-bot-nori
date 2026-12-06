"""Add operational heartbeat metadata and durable alerts.

Revision ID: 0043_operational_monitoring
Revises: 0042_treasury_infra
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0043_operational_monitoring"
down_revision = "0042_treasury_infra"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("treasury_worker_status", "tron_deposit_worker_status"):
        op.add_column(
            table,
            sa.Column(
                "worker_version",
                sa.String(length=64),
                nullable=False,
                server_default="legacy",
            ),
        )
        op.add_column(
            table,
            sa.Column("last_attempted_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.execute(
            sa.text(
                f"UPDATE {table} SET last_attempted_at = last_heartbeat_at "
                "WHERE last_attempted_at IS NULL"
            )
        )
        op.alter_column(
            table,
            "worker_version",
            server_default="nori-stage-3.6.8",
        )

    op.create_table(
        "operational_alerts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("deduplication_key", sa.String(length=64), nullable=False),
        sa.Column("alert_type", sa.String(length=64), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False),
        sa.Column("delivery_state", sa.String(length=16), nullable=False),
        sa.Column(
            "first_seen_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "last_seen_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "occurrence_count",
            sa.Integer(),
            nullable=False,
            server_default="1",
        ),
        sa.Column("last_delivery_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("last_delivered_at", sa.DateTime(timezone=True)),
        sa.Column("last_error_category", sa.String(length=64)),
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
            "alert_type IN ('worker_stale', 'database_unavailable', "
            "'provider_disagreement', 'liquidity_evidence_stale', "
            "'payout_reconciliation_uncertain', 'execution_gate_unexpected', "
            "'migration_mismatch', 'repeated_worker_failures')",
            name="ck_operational_alert_type",
        ),
        sa.CheckConstraint(
            "severity IN ('low', 'medium', 'high', 'critical')",
            name="ck_operational_alert_severity",
        ),
        sa.CheckConstraint(
            "delivery_state IN ('open', 'delivered', 'delivery_failed')",
            name="ck_operational_alert_delivery_state",
        ),
        sa.CheckConstraint(
            "occurrence_count >= 1",
            name="ck_operational_alert_occurrence_count",
        ),
        sa.UniqueConstraint(
            "deduplication_key",
            name="uq_operational_alert_deduplication_key",
        ),
    )
    op.create_index(
        "ix_operational_alerts_last_seen_at",
        "operational_alerts",
        ["last_seen_at"],
    )


def downgrade() -> None:
    connection = op.get_bind()
    alerts_exist = connection.execute(
        sa.text("SELECT EXISTS (SELECT 1 FROM operational_alerts)")
    ).scalar_one()
    worker_history_exists = connection.execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM treasury_worker_status "
            "WHERE worker_version <> 'legacy') OR EXISTS "
            "(SELECT 1 FROM tron_deposit_worker_status "
            "WHERE worker_version <> 'legacy')"
        )
    ).scalar_one()
    if alerts_exist or worker_history_exists:
        raise RuntimeError(
            "Cannot downgrade while operational alerts or post-migration "
            "worker heartbeat metadata would be discarded"
        )

    op.drop_index(
        "ix_operational_alerts_last_seen_at",
        table_name="operational_alerts",
    )
    op.drop_table("operational_alerts")
    for table in ("tron_deposit_worker_status", "treasury_worker_status"):
        op.drop_column(table, "last_attempted_at")
        op.drop_column(table, "worker_version")
