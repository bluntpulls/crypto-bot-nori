"""Add an admin review gate for quote-bound EVM and Solana withdrawals."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0060_admin_withdrawal_review"
down_revision = "0059_wallet_scan_bootstrap"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "financial_operations",
        sa.Column(
            "review_status",
            sa.String(length=24),
            server_default="not_required",
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "ck_financial_operation_review_status",
        "financial_operations",
        "review_status IN "
        "('not_required', 'pending_review', 'approved', 'rejected', 'legacy_confirmed')",
    )
    # Existing rows need a migration-only transition from the default state.
    op.execute(
        "ALTER TABLE financial_operations "
        "DISABLE TRIGGER trg_financial_operation_guard"
    )
    op.execute(
        sa.text(
            """
            CREATE OR REPLACE FUNCTION guard_financial_operation() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'DELETE' THEN
                    RAISE EXCEPTION 'financial operations cannot be deleted';
                END IF;
                IF TG_OP = 'INSERT' THEN
                    IF NEW.status <> 'reserved' THEN
                        RAISE EXCEPTION 'financial operations must start reserved';
                    END IF;
                    RETURN NEW;
                END IF;
                IF (to_jsonb(NEW) - 'status' - 'updated_at' - 'review_status')
                   IS DISTINCT FROM
                   (to_jsonb(OLD) - 'status' - 'updated_at' - 'review_status') THEN
                    RAISE EXCEPTION 'financial operation identity is immutable';
                END IF;
                IF OLD.review_status IS DISTINCT FROM NEW.review_status THEN
                    IF OLD.review_status <> 'pending_review'
                       OR NEW.review_status NOT IN ('approved', 'rejected') THEN
                        RAISE EXCEPTION 'invalid financial operation review transition';
                    END IF;
                    NEW.updated_at = now();
                END IF;
                IF OLD.status = NEW.status THEN
                    RETURN NEW;
                END IF;
                IF NOT (
                    (OLD.status = 'reserved'
                     AND NEW.status IN ('uncertain', 'succeeded', 'failed', 'cancelled'))
                    OR (OLD.status = 'uncertain' AND NEW.status IN ('succeeded', 'failed'))
                ) THEN
                    RAISE EXCEPTION 'invalid financial operation status transition';
                END IF;
                NEW.updated_at = now();
                RETURN NEW;
            END;
            $$;
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE financial_operations AS fo
            SET review_status = 'legacy_confirmed'
            FROM transfer_quotes AS tq
            JOIN supported_networks AS sn
              ON sn.id = tq.network_id
            WHERE fo.quote_id = tq.id
              AND fo.operation_type = 'withdrawal'
              AND tq.operation_type = 'withdrawal'
              AND sn.network_family IN ('evm', 'solana')
              AND EXISTS (
                  SELECT 1
                  FROM transactions AS tx
                  WHERE tx.transfer_quote_id = tq.id
              )
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE financial_operations AS fo
            SET review_status = 'pending_review'
            FROM transfer_quotes AS tq
            JOIN supported_networks AS sn
              ON sn.id = tq.network_id
            WHERE fo.quote_id = tq.id
              AND fo.operation_type = 'withdrawal'
              AND tq.operation_type = 'withdrawal'
              AND fo.status IN ('reserved', 'uncertain')
              AND sn.network_family IN ('evm', 'solana')
              AND NOT EXISTS (
                  SELECT 1
                  FROM transactions AS tx
                  WHERE tx.transfer_quote_id = tq.id
              )
            """
        )
    )
    op.execute(
        "ALTER TABLE financial_operations "
        "ENABLE TRIGGER trg_financial_operation_guard"
    )

    op.create_table(
        "withdrawal_review_decisions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("operation_id", sa.Uuid(), nullable=False),
        sa.Column("action", sa.String(length=16), nullable=False),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("reason", sa.String(length=512), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "action IN ('approved', 'rejected')",
            name="ck_withdrawal_review_decision_action",
        ),
        sa.CheckConstraint(
            "length(trim(actor)) > 0",
            name="ck_withdrawal_review_decision_actor",
        ),
        sa.ForeignKeyConstraint(
            ["operation_id"],
            ["financial_operations.id"],
            name="fk_withdrawal_review_decision_operation",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "operation_id",
            name="uq_withdrawal_review_decision_operation",
        ),
        sa.UniqueConstraint(
            "operation_id",
            "idempotency_key",
            name="uq_withdrawal_review_decision_idempotency",
        ),
    )
    op.create_index(
        "ix_withdrawal_review_decisions_created",
        "withdrawal_review_decisions",
        ["created_at"],
    )


def downgrade() -> None:
    has_decisions = op.get_bind().execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM withdrawal_review_decisions)"
        )
    ).scalar_one()
    has_review_state = op.get_bind().execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM financial_operations "
            "WHERE review_status <> 'not_required')"
        )
    ).scalar_one()
    if has_decisions or has_review_state:
        raise RuntimeError(
            "Cannot remove withdrawal review state while it is in use"
        )

    op.drop_index(
        "ix_withdrawal_review_decisions_created",
        table_name="withdrawal_review_decisions",
    )
    op.drop_table("withdrawal_review_decisions")
    op.drop_constraint(
        "ck_financial_operation_review_status",
        "financial_operations",
        type_="check",
    )
    op.drop_column("financial_operations", "review_status")
