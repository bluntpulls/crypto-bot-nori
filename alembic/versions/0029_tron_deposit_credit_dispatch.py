"""Add a durable confirmed-deposit credit handoff.

Revision ID: 0029_tron_deposit_credit_dispatch
Revises: 0028_tron_deposit_worker_status
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0029_tron_deposit_credit"
down_revision = "0028_tron_deposit_worker_status"
branch_labels = None
depends_on = None

_STATE_REPLACEMENTS = (
    (
        "        OR (OLD.state = 'CONFIRMED' AND NEW.state IN ('CONFIRMED', 'CREDITED',\n"
        "            'REORG_DETECTED'))",
        "        OR (OLD.state = 'CONFIRMED' AND NEW.state IN "
        "('CONFIRMED', 'CREDIT_PENDING', 'CREDIT_REJECTED', "
        "'CREDIT_REVIEW_REQUIRED', 'REORG_DETECTED'))\n"
        "        OR (OLD.state = 'CREDIT_PENDING' AND NEW.state IN "
        "('CREDIT_PENDING', 'CREDITED', 'CREDIT_REJECTED', "
        "'CREDIT_REVIEW_REQUIRED', 'REORG_DETECTED'))\n"
        "        OR (OLD.state = 'CREDIT_REVIEW_REQUIRED' AND NEW.state IN "
        "('CREDIT_REVIEW_REQUIRED', 'REORG_DETECTED'))",
    ),
    (
        "    IF NEW.state = 'CREDITED' THEN",
        "    IF NEW.state = 'CREDIT_PENDING'\n"
        "       AND (NEW.solidified_block_number < NEW.block_number\n"
        "            OR NOT NEW.provider_agreement\n"
        "            OR NEW.evidence_hash IS NULL\n"
        "            OR NEW.confirmed_at IS NULL\n"
        "            OR NEW.credit_error_code IS NOT NULL) THEN\n"
        "        RAISE EXCEPTION 'Credit handoff requires confirmed provider evidence';\n"
        "    END IF;\n"
        "    IF NEW.state IN ('CREDIT_REJECTED', 'CREDIT_REVIEW_REQUIRED')\n"
        "       AND NEW.credit_error_code IS NULL THEN\n"
        "        RAISE EXCEPTION 'Credit rejection or review requires an error code';\n"
        "    END IF;\n"
        "    IF NEW.state IN ('CREDIT_PENDING', 'CREDITED', 'CREDIT_REJECTED', "
        "'CREDIT_REVIEW_REQUIRED')\n"
        "       AND NOT EXISTS (\n"
        "           SELECT 1 FROM tron_deposit_audit_events AS audit\n"
        "           WHERE audit.observation_id = NEW.id\n"
        "             AND audit.from_state IS NOT DISTINCT FROM OLD.state\n"
        "             AND audit.to_state = NEW.state\n"
        "       ) THEN\n"
        "        RAISE EXCEPTION 'Credit state transition requires its immutable audit event';\n"
        "    END IF;\n"
        "    IF NEW.state = 'CREDITED' THEN",
    ),
    (
        "IF observation.state <> 'CONFIRMED' OR NEW.reversal_of_id IS NOT NULL THEN",
        "IF observation.state <> 'CREDIT_PENDING' OR NEW.reversal_of_id IS NOT NULL THEN",
    ),
)

_STATE_REPLACEMENTS_DOWN = (
    (
        "        OR (OLD.state = 'CONFIRMED' AND NEW.state IN "
        "('CONFIRMED', 'CREDIT_PENDING', 'CREDIT_REJECTED', "
        "'CREDIT_REVIEW_REQUIRED', 'REORG_DETECTED'))\n"
        "        OR (OLD.state = 'CREDIT_PENDING' AND NEW.state IN "
        "('CREDIT_PENDING', 'CREDITED', 'CREDIT_REJECTED', "
        "'CREDIT_REVIEW_REQUIRED', 'REORG_DETECTED'))\n"
        "        OR (OLD.state = 'CREDIT_REVIEW_REQUIRED' AND NEW.state IN "
        "('CREDIT_REVIEW_REQUIRED', 'REORG_DETECTED'))",
        "        OR (OLD.state = 'CONFIRMED' AND NEW.state IN ('CONFIRMED', 'CREDITED',\n"
        "            'REORG_DETECTED'))",
    ),
    (
        "    IF NEW.state = 'CREDIT_PENDING'\n"
        "       AND (NEW.solidified_block_number < NEW.block_number\n"
        "            OR NOT NEW.provider_agreement\n"
        "            OR NEW.evidence_hash IS NULL\n"
        "            OR NEW.confirmed_at IS NULL\n"
        "            OR NEW.credit_error_code IS NOT NULL) THEN\n"
        "        RAISE EXCEPTION 'Credit handoff requires confirmed provider evidence';\n"
        "    END IF;\n"
        "    IF NEW.state IN ('CREDIT_REJECTED', 'CREDIT_REVIEW_REQUIRED')\n"
        "       AND NEW.credit_error_code IS NULL THEN\n"
        "        RAISE EXCEPTION 'Credit rejection or review requires an error code';\n"
        "    END IF;\n"
        "    IF NEW.state IN ('CREDIT_PENDING', 'CREDITED', 'CREDIT_REJECTED', "
        "'CREDIT_REVIEW_REQUIRED')\n"
        "       AND NOT EXISTS (\n"
        "           SELECT 1 FROM tron_deposit_audit_events AS audit\n"
        "           WHERE audit.observation_id = NEW.id\n"
        "             AND audit.from_state IS NOT DISTINCT FROM OLD.state\n"
        "             AND audit.to_state = NEW.state\n"
        "       ) THEN\n"
        "        RAISE EXCEPTION 'Credit state transition requires its immutable audit event';\n"
        "    END IF;\n"
        "    IF NEW.state = 'CREDITED' THEN",
        "    IF NEW.state = 'CREDITED' THEN",
    ),
    (
        "IF observation.state <> 'CREDIT_PENDING' OR NEW.reversal_of_id IS NOT NULL THEN",
        "IF observation.state <> 'CONFIRMED' OR NEW.reversal_of_id IS NOT NULL THEN",
    ),
)


def _rewrite_function(name: str, replacements: tuple[tuple[str, str], ...]) -> None:
    if name not in {
        "guard_tron_deposit_observation",
        "guard_tron_deposit_journal",
    }:
        raise ValueError(f"Unexpected function name: {name}")
    bind = op.get_bind()
    definition = bind.exec_driver_sql(
        f"SELECT pg_get_functiondef('public.{name}()'::regprocedure)"
    ).scalar_one()
    for old, new in replacements:
        if definition.count(old) != 1:
            raise RuntimeError(f"Could not safely update database function {name}")
        definition = definition.replace(old, new, 1)
    op.execute(definition)


def upgrade() -> None:
    op.add_column(
        "tron_deposit_worker_status",
        sa.Column("deposits_queued", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "tron_deposit_worker_status",
        sa.Column("deposits_credited", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "tron_deposit_worker_status",
        sa.Column("credit_blocked", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "tron_deposit_worker_status",
        sa.Column("credit_failures", sa.Integer(), server_default="0", nullable=False),
    )
    op.drop_constraint(
        "ck_tron_deposit_worker_status_counts",
        "tron_deposit_worker_status",
        type_="check",
    )
    op.create_check_constraint(
        "ck_tron_deposit_worker_status_counts",
        "tron_deposit_worker_status",
        "consecutive_failures >= 0 AND addresses_processed >= 0 "
        "AND ranges_processed >= 0 AND deposits_queued >= 0 "
        "AND deposits_credited >= 0 AND credit_blocked >= 0 AND credit_failures >= 0",
    )
    op.add_column(
        "tron_deposit_observations",
        sa.Column("credit_error_code", sa.String(length=64), nullable=True),
    )
    op.drop_constraint(
        "ck_tron_deposit_state",
        "tron_deposit_observations",
        type_="check",
    )
    op.create_check_constraint(
        "ck_tron_deposit_state",
        "tron_deposit_observations",
        "state IN ('OBSERVED', 'PENDING_CONFIRMATIONS', 'CONFIRMED', 'CREDITED', "
        "'CREDIT_PENDING', 'CREDIT_REJECTED', 'CREDIT_REVIEW_REQUIRED', "
        "'REORG_DETECTED', 'REVERSED', 'MANUALLY_REVIEWED')",
    )
    op.drop_constraint(
        "ck_tron_deposit_audit_from_state",
        "tron_deposit_audit_events",
        type_="check",
    )
    op.create_check_constraint(
        "ck_tron_deposit_audit_from_state",
        "tron_deposit_audit_events",
        "from_state IS NULL OR from_state IN ('OBSERVED', 'PENDING_CONFIRMATIONS', "
        "'CONFIRMED', 'CREDIT_PENDING', 'CREDITED', 'CREDIT_REJECTED', "
        "'CREDIT_REVIEW_REQUIRED', 'REORG_DETECTED', 'REVERSED', 'MANUALLY_REVIEWED')",
    )
    op.drop_constraint(
        "ck_tron_deposit_audit_to_state",
        "tron_deposit_audit_events",
        type_="check",
    )
    op.create_check_constraint(
        "ck_tron_deposit_audit_to_state",
        "tron_deposit_audit_events",
        "to_state IN ('OBSERVED', 'PENDING_CONFIRMATIONS', 'CONFIRMED', 'CREDITED', "
        "'CREDIT_PENDING', 'CREDIT_REJECTED', 'CREDIT_REVIEW_REQUIRED', "
        "'REORG_DETECTED', 'REVERSED', 'MANUALLY_REVIEWED')",
    )
    op.drop_index("ix_tron_deposit_pending", table_name="tron_deposit_observations")
    op.create_index(
        "ix_tron_deposit_pending",
        "tron_deposit_observations",
        ["state", "block_number"],
        postgresql_where=sa.text(
            "state IN ('OBSERVED', 'PENDING_CONFIRMATIONS', 'CONFIRMED', "
            "'CREDIT_PENDING', 'CREDIT_REVIEW_REQUIRED')"
        ),
    )
    _rewrite_function(
        "guard_tron_deposit_observation",
        _STATE_REPLACEMENTS[:2],
    )
    _rewrite_function("guard_tron_deposit_journal", _STATE_REPLACEMENTS[2:])


def downgrade() -> None:
    bind = op.get_bind()
    has_new_states = bind.scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM tron_deposit_observations "
            "WHERE state IN ('CREDIT_PENDING', 'CREDIT_REJECTED', "
            "'CREDIT_REVIEW_REQUIRED') OR credit_error_code IS NOT NULL) "
            "OR EXISTS (SELECT 1 FROM tron_deposit_audit_events "
            "WHERE from_state IN ('CREDIT_PENDING', 'CREDIT_REJECTED', "
            "'CREDIT_REVIEW_REQUIRED') OR to_state IN ('CREDIT_PENDING', "
            "'CREDIT_REJECTED', 'CREDIT_REVIEW_REQUIRED'))"
        )
    )
    if has_new_states:
        raise RuntimeError(
            "Cannot downgrade TRON deposit credit dispatch while credit state exists"
        )

    _rewrite_function("guard_tron_deposit_observation", _STATE_REPLACEMENTS_DOWN[:2])
    _rewrite_function("guard_tron_deposit_journal", _STATE_REPLACEMENTS_DOWN[2:])
    op.drop_index("ix_tron_deposit_pending", table_name="tron_deposit_observations")
    op.create_index(
        "ix_tron_deposit_pending",
        "tron_deposit_observations",
        ["state", "block_number"],
        postgresql_where=sa.text(
            "state IN ('OBSERVED', 'PENDING_CONFIRMATIONS', 'CONFIRMED')"
        ),
    )
    op.drop_constraint(
        "ck_tron_deposit_audit_to_state",
        "tron_deposit_audit_events",
        type_="check",
    )
    op.create_check_constraint(
        "ck_tron_deposit_audit_to_state",
        "tron_deposit_audit_events",
        "to_state IN ('OBSERVED', 'PENDING_CONFIRMATIONS', 'CONFIRMED', 'CREDITED', "
        "'REORG_DETECTED', 'REVERSED', 'MANUALLY_REVIEWED')",
    )
    op.drop_constraint(
        "ck_tron_deposit_audit_from_state",
        "tron_deposit_audit_events",
        type_="check",
    )
    op.create_check_constraint(
        "ck_tron_deposit_audit_from_state",
        "tron_deposit_audit_events",
        "from_state IS NULL OR from_state IN ('OBSERVED', 'PENDING_CONFIRMATIONS', "
        "'CONFIRMED', 'CREDITED', 'REORG_DETECTED', 'REVERSED', 'MANUALLY_REVIEWED')",
    )
    op.drop_constraint(
        "ck_tron_deposit_state",
        "tron_deposit_observations",
        type_="check",
    )
    op.create_check_constraint(
        "ck_tron_deposit_state",
        "tron_deposit_observations",
        "state IN ('OBSERVED', 'PENDING_CONFIRMATIONS', 'CONFIRMED', 'CREDITED', "
        "'REORG_DETECTED', 'REVERSED', 'MANUALLY_REVIEWED')",
    )
    op.drop_column("tron_deposit_observations", "credit_error_code")
    op.drop_constraint(
        "ck_tron_deposit_worker_status_counts",
        "tron_deposit_worker_status",
        type_="check",
    )
    op.create_check_constraint(
        "ck_tron_deposit_worker_status_counts",
        "tron_deposit_worker_status",
        "consecutive_failures >= 0 AND addresses_processed >= 0 "
        "AND ranges_processed >= 0",
    )
    op.drop_column("tron_deposit_worker_status", "credit_failures")
    op.drop_column("tron_deposit_worker_status", "credit_blocked")
    op.drop_column("tron_deposit_worker_status", "deposits_credited")
    op.drop_column("tron_deposit_worker_status", "deposits_queued")
