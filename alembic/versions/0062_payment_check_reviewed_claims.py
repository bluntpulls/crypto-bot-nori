"""Persist payment-check claims against reviewed financial operations."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0062_check_reviewed_claims"
down_revision = "0061_review_guard"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "payment_check_claims",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "payment_check_id",
            sa.Integer(),
            sa.ForeignKey("payment_checks.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "claimant_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "quote_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "transfer_quotes.id",
                name="fk_payment_check_claim_quote",
                ondelete="RESTRICT",
            ),
            nullable=False,
        ),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("terminal_reason", sa.String(length=16), nullable=True),
        sa.Column("terminal_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "length(trim(idempotency_key)) > 0",
            name="ck_payment_check_claim_idempotency_key",
        ),
        sa.CheckConstraint(
            "(terminal_reason IS NULL AND terminal_at IS NULL) OR "
            "(terminal_reason IN ('expired', 'cancelled') AND terminal_at IS NOT NULL)",
            name="ck_payment_check_claim_terminal_state",
        ),
        sa.CheckConstraint(
            "completed_at IS NULL OR terminal_reason IS NULL",
            name="ck_payment_check_claim_completion_state",
        ),
        sa.UniqueConstraint("quote_id", name="uq_payment_check_claim_quote"),
        sa.UniqueConstraint(
            "idempotency_key",
            name="uq_payment_check_claim_idempotency",
        ),
    )
    op.create_index(
        "ix_payment_check_claims_check_created",
        "payment_check_claims",
        ["payment_check_id", "created_at"],
    )
    op.create_index(
        "ix_payment_check_claims_claimant_created",
        "payment_check_claims",
        ["claimant_user_id", "created_at"],
    )
    op.execute(
        sa.text(
            """
            CREATE FUNCTION guard_payment_check_claim_history() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'DELETE' THEN
                    RAISE EXCEPTION 'payment check claims cannot be deleted';
                END IF;
                IF OLD.terminal_reason IS NOT NULL
                   AND (NEW.terminal_reason IS DISTINCT FROM OLD.terminal_reason
                        OR NEW.terminal_at IS DISTINCT FROM OLD.terminal_at) THEN
                    RAISE EXCEPTION 'payment check claim terminal state is immutable';
                END IF;
                IF OLD.completed_at IS NOT NULL
                   AND NEW.completed_at IS DISTINCT FROM OLD.completed_at THEN
                    RAISE EXCEPTION 'payment check claim completion is immutable';
                END IF;
                IF NEW.completed_at IS NOT NULL AND NEW.terminal_reason IS NOT NULL THEN
                    RAISE EXCEPTION 'completed payment check claim cannot be terminalized';
                END IF;
                RETURN NEW;
            END;
            $$
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TRIGGER payment_check_claim_history_guard
            BEFORE UPDATE OR DELETE ON payment_check_claims
            FOR EACH ROW EXECUTE FUNCTION guard_payment_check_claim_history()
            """
        )
    )


def downgrade() -> None:
    has_claim_history = op.get_bind().execute(
        sa.text("SELECT EXISTS (SELECT 1 FROM payment_check_claims)")
    ).scalar_one()
    if has_claim_history:
        raise RuntimeError(
            "Cannot drop payment-check claims while payout or review history exists"
        )
    op.execute(
        sa.text("DROP TRIGGER payment_check_claim_history_guard ON payment_check_claims")
    )
    op.execute(sa.text("DROP FUNCTION guard_payment_check_claim_history()"))
    op.drop_index(
        "ix_payment_check_claims_claimant_created",
        table_name="payment_check_claims",
    )
    op.drop_index(
        "ix_payment_check_claims_check_created",
        table_name="payment_check_claims",
    )
    op.drop_table("payment_check_claims")
