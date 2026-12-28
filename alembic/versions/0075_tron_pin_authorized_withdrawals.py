"""Allow customer PIN authorization to start TRON withdrawal signing."""

from __future__ import annotations

from alembic import op

revision = "0075_tron_pin_authorized_withdrawals"
down_revision = "0074_withdrawal_pin_security"
branch_labels = None
depends_on = None


def _replace_transition(*, upgrade: bool) -> None:
    old = (
        "OR (OLD.status = ''RESERVED'' AND NEW.status IN (''APPROVED'', ''REJECTED''))"
        if upgrade
        else "OR (OLD.status = ''RESERVED'' AND NEW.status IN "
        "(''APPROVED'', ''REJECTED'', ''SIGNING''))"
    )
    new = (
        "OR (OLD.status = ''RESERVED'' AND NEW.status IN "
        "(''APPROVED'', ''REJECTED'', ''SIGNING''))"
        if upgrade
        else "OR (OLD.status = ''RESERVED'' AND NEW.status IN (''APPROVED'', ''REJECTED''))"
    )
    op.execute(
        f"""
        DO $migration$
        DECLARE definition text;
        BEGIN
            SELECT pg_get_functiondef(
                'public.guard_tron_withdrawal_intent_transition()'::regprocedure
            ) INTO definition;
            IF position('{old}' IN definition) = 0 THEN
                RAISE EXCEPTION 'Expected TRON withdrawal transition guard was not found';
            END IF;
            EXECUTE replace(definition, '{old}', '{new}');
        END;
        $migration$;
        """
    )


def upgrade() -> None:
    _replace_transition(upgrade=True)


def downgrade() -> None:
    _replace_transition(upgrade=False)
