"""Allow only authorized review-state transitions on financial operations."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0061_review_guard"
down_revision = "0060_admin_withdrawal_review"
branch_labels = None
depends_on = None


def _replace_guard(*, allow_review_transition: bool) -> None:
    if allow_review_transition:
        identity_fields = "'status' - 'updated_at' - 'review_status'"
        review_transition = """
                IF OLD.review_status IS DISTINCT FROM NEW.review_status THEN
                    IF OLD.review_status <> 'pending_review'
                       OR NEW.review_status NOT IN ('approved', 'rejected') THEN
                        RAISE EXCEPTION 'invalid financial operation review transition';
                    END IF;
                    NEW.updated_at = now();
                END IF;
        """
    else:
        identity_fields = "'status' - 'updated_at'"
        review_transition = ""

    op.execute(
        sa.text(
            f"""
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
                IF (to_jsonb(NEW) - {identity_fields})
                   IS DISTINCT FROM
                   (to_jsonb(OLD) - {identity_fields}) THEN
                    RAISE EXCEPTION 'financial operation identity is immutable';
                END IF;
                {review_transition}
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
            $$
            """
        )
    )


def upgrade() -> None:
    _replace_guard(allow_review_transition=True)


def downgrade() -> None:
    has_review_state = op.get_bind().execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM financial_operations "
            "WHERE review_status <> 'not_required') "
            "OR EXISTS (SELECT 1 FROM withdrawal_review_decisions)"
        )
    ).scalar_one()
    if has_review_state:
        raise RuntimeError(
            "Cannot restore the immutable review guard while review state is in use"
        )
    _replace_guard(allow_review_transition=False)
