"""Allow expired quote idempotency keys to be reused without mutating quotes."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0049_quote_key_reuse"
down_revision = "0048_reviewed_withdrawals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index(
        "uq_transfer_quote_user_idempotency",
        table_name="transfer_quotes",
    )
    op.create_index(
        "uq_transfer_quote_user_idempotency",
        "transfer_quotes",
        ["user_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text(
            "idempotency_key IS NOT NULL AND status NOT IN ('expired', 'cancelled')"
        ),
    )


def downgrade() -> None:
    has_reused_keys = op.get_bind().execute(
        sa.text(
            """
            SELECT EXISTS (
                SELECT user_id, idempotency_key
                FROM transfer_quotes
                WHERE idempotency_key IS NOT NULL
                GROUP BY user_id, idempotency_key
                HAVING count(*) > 1
            )
            """
        )
    ).scalar()
    if has_reused_keys:
        raise RuntimeError(
            "Cannot restore quote idempotency uniqueness while expired keys are reused"
        )

    op.drop_index(
        "uq_transfer_quote_user_idempotency",
        table_name="transfer_quotes",
    )
    op.create_index(
        "uq_transfer_quote_user_idempotency",
        "transfer_quotes",
        ["user_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
