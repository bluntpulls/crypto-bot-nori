"""Persist worker instances, lifecycle events, and singleton leases.

Revision ID: 0044_worker_instance_monitoring
Revises: 0043_operational_monitoring
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0044_worker_instance_monitoring"
down_revision = "0043_operational_monitoring"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint(
        "treasury_worker_status_state_check",
        "treasury_worker_status",
        type_="check",
    )
    op.create_check_constraint(
        "ck_treasury_worker_status_state",
        "treasury_worker_status",
        "state IN ('starting', 'healthy', 'degraded', 'stopping', 'stopped', 'disabled')",
    )
    op.create_table(
        "operational_worker_instances",
        sa.Column("instance_id", sa.Uuid(), primary_key=True),
        sa.Column("worker_name", sa.String(length=64), nullable=False),
        sa.Column("process_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("host_identity", sa.String(length=255), nullable=False),
        sa.Column("process_id", sa.Integer(), nullable=False),
        sa.Column("application_version", sa.String(length=64), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_attempted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_successful_run_at", sa.DateTime(timezone=True)),
        sa.Column(
            "consecutive_failures",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
        sa.Column("last_error_code", sa.String(length=64)),
        sa.Column("stopped_at", sa.DateTime(timezone=True)),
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
            "state IN ('starting', 'healthy', 'degraded', 'stopping', 'stopped')",
            name="ck_operational_worker_instance_state",
        ),
        sa.CheckConstraint(
            "process_id > 0 AND consecutive_failures >= 0",
            name="ck_operational_worker_instance_counts",
        ),
    )
    op.create_index(
        "ix_operational_worker_instances_worker_heartbeat",
        "operational_worker_instances",
        ["worker_name", "last_heartbeat_at"],
    )
    op.create_table(
        "operational_worker_instance_events",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "instance_id",
            sa.Uuid(),
            sa.ForeignKey(
                "operational_worker_instances.instance_id",
                ondelete="RESTRICT",
            ),
            nullable=False,
        ),
        sa.Column("event_type", sa.String(length=24), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("error_category", sa.String(length=64)),
        sa.CheckConstraint(
            "event_type IN ('registered', 'heartbeat', 'failure', 'stopping', "
            "'stopped', 'lease_acquired', 'lease_renewed', 'lease_released', "
            "'lease_lost')",
            name="ck_operational_worker_instance_event_type",
        ),
    )
    op.create_index(
        "ix_operational_worker_instance_events_instance_time",
        "operational_worker_instance_events",
        ["instance_id", "occurred_at"],
    )
    op.create_table(
        "operational_worker_leases",
        sa.Column("worker_name", sa.String(length=64), primary_key=True),
        sa.Column(
            "instance_id",
            sa.Uuid(),
            sa.ForeignKey(
                "operational_worker_instances.instance_id",
                ondelete="RESTRICT",
            ),
            nullable=False,
        ),
        sa.Column("acquired_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("renewed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("released_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("expires_at > acquired_at", name="ck_operational_worker_lease_expiry"),
    )
    op.create_index(
        "ix_operational_worker_leases_expiry",
        "operational_worker_leases",
        ["expires_at"],
    )
    op.drop_constraint(
        "ck_operational_alert_type",
        "operational_alerts",
        type_="check",
    )
    op.create_check_constraint(
        "ck_operational_alert_type",
        "operational_alerts",
        "alert_type IN ('worker_stale', 'database_unavailable', "
        "'provider_disagreement', 'liquidity_evidence_stale', "
        "'payout_reconciliation_uncertain', 'execution_gate_unexpected', "
        "'migration_mismatch', 'repeated_worker_failures', "
        "'duplicate_worker_instance', 'worker_lease_lost', "
        "'worker_restart_loop', 'worker_shutdown_failed')",
    )


def downgrade() -> None:
    connection = op.get_bind()
    has_evidence = connection.execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM operational_worker_instances) "
            "OR EXISTS (SELECT 1 FROM operational_worker_instance_events) "
            "OR EXISTS (SELECT 1 FROM operational_worker_leases) "
            "OR EXISTS (SELECT 1 FROM treasury_worker_status "
            "WHERE state = 'stopping')"
        )
    ).scalar_one()
    if has_evidence:
        raise RuntimeError(
            "Cannot downgrade while worker instance, lease, or lifecycle "
            "evidence would be discarded"
        )
    op.drop_index(
        "ix_operational_worker_leases_expiry",
        table_name="operational_worker_leases",
    )
    op.drop_table("operational_worker_leases")
    op.drop_index(
        "ix_operational_worker_instance_events_instance_time",
        table_name="operational_worker_instance_events",
    )
    op.drop_table("operational_worker_instance_events")
    op.drop_index(
        "ix_operational_worker_instances_worker_heartbeat",
        table_name="operational_worker_instances",
    )
    op.drop_table("operational_worker_instances")
    op.drop_constraint(
        "ck_operational_alert_type",
        "operational_alerts",
        type_="check",
    )
    op.create_check_constraint(
        "ck_operational_alert_type",
        "operational_alerts",
        "alert_type IN ('worker_stale', 'database_unavailable', "
        "'provider_disagreement', 'liquidity_evidence_stale', "
        "'payout_reconciliation_uncertain', 'execution_gate_unexpected', "
        "'migration_mismatch', 'repeated_worker_failures')",
    )
    op.drop_constraint(
        "ck_treasury_worker_status_state",
        "treasury_worker_status",
        type_="check",
    )
    op.create_check_constraint(
        "treasury_worker_status_state_check",
        "treasury_worker_status",
        "state IN ('starting', 'healthy', 'degraded', 'stopped', 'disabled')",
    )
