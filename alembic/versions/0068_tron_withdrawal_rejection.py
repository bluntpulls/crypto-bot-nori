"""Allow audited operator rejection of reserved TRON withdrawals.

Revision ID: 0068_tron_withdrawal_rejection
Revises: 0067_tron_native_deposits
"""

from __future__ import annotations

from alembic import op

revision = "0068_tron_withdrawal_rejection"
down_revision = "0067_tron_native_deposits"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        DO $migration$
        DECLARE
            function_definition text;
            old_transition constant text :=
                'OR (OLD.status = ''RESERVED'' AND NEW.status = ''APPROVED'')';
            new_transition constant text :=
                'OR (OLD.status = ''RESERVED'' AND NEW.status IN (''APPROVED'', ''REJECTED''))';
        BEGIN
            SELECT pg_get_functiondef(
                'public.guard_tron_withdrawal_intent_transition()'::regprocedure
            )
            INTO function_definition;
            IF position(old_transition IN function_definition) = 0 THEN
                RAISE EXCEPTION
                    'Expected TRON withdrawal transition guard was not found';
            END IF;
            function_definition := replace(
                function_definition,
                old_transition,
                new_transition
            );
            EXECUTE function_definition;

            SELECT pg_get_functiondef(
                'public.verify_tron_withdrawal_transition_audit()'::regprocedure
            )
            INTO function_definition;
            IF position('IF NEW.status = ''REJECTED''' IN function_definition) > 0 THEN
                RAISE EXCEPTION
                    'TRON withdrawal rejection audit guard is already installed';
            END IF;
            function_definition := replace(
                function_definition,
                '            RETURN NULL;' || chr(10) || '        END;',
                '            IF NEW.status = ''REJECTED''' || chr(10) ||
                '               AND NOT EXISTS (' || chr(10) ||
                '                   SELECT 1' || chr(10) ||
                '                   FROM financial_operations AS operation' || chr(10) ||
                '                   JOIN financial_journals AS journal' || chr(10) ||
                '                     ON journal.operation_id = operation.id' || chr(10) ||
                '                   WHERE operation.id = NEW.operation_id' || chr(10) ||
                '                     AND operation.status = ''cancelled''' || chr(10) ||
                '                     AND journal.journal_type = ' || chr(10) ||
                '                         ''withdrawal_release''' || chr(10) ||
                '                     AND journal.status = ''posted''' || chr(10) ||
                '               ) THEN' || chr(10) ||
                '                RAISE EXCEPTION ' || chr(10) ||
                '                    ''Rejected withdrawal requires a release'';' || chr(10) ||
                '            END IF;' || chr(10) ||
                '            RETURN NULL;' || chr(10) ||
                '        END;'
            );
            IF position('Rejected withdrawal requires a release'
                        IN function_definition) = 0 THEN
                RAISE EXCEPTION
                    'Could not install TRON withdrawal rejection audit guard';
            END IF;
            EXECUTE function_definition;
        END;
        $migration$;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $migration$
        DECLARE
            function_definition text;
            old_transition constant text :=
                'OR (OLD.status = ''RESERVED'' AND NEW.status IN (''APPROVED'', ''REJECTED''))';
            new_transition constant text :=
                'OR (OLD.status = ''RESERVED'' AND NEW.status = ''APPROVED'')';
        BEGIN
            SELECT pg_get_functiondef(
                'public.guard_tron_withdrawal_intent_transition()'::regprocedure
            )
            INTO function_definition;
            IF position(old_transition IN function_definition) = 0 THEN
                RAISE EXCEPTION
                    'Expected TRON withdrawal rejection transition was not found';
            END IF;
            function_definition := replace(
                function_definition,
                old_transition,
                new_transition
            );
            EXECUTE function_definition;

            SELECT pg_get_functiondef(
                'public.verify_tron_withdrawal_transition_audit()'::regprocedure
            )
            INTO function_definition;
            function_definition := replace(
                function_definition,
                '            IF NEW.status = ''REJECTED''' || chr(10) ||
                '               AND NOT EXISTS (' || chr(10) ||
                '                   SELECT 1' || chr(10) ||
                '                   FROM financial_operations AS operation' || chr(10) ||
                '                   JOIN financial_journals AS journal' || chr(10) ||
                '                     ON journal.operation_id = operation.id' || chr(10) ||
                '                   WHERE operation.id = NEW.operation_id' || chr(10) ||
                '                     AND operation.status = ''cancelled''' || chr(10) ||
                '                     AND journal.journal_type = ' || chr(10) ||
                '                         ''withdrawal_release''' || chr(10) ||
                '                     AND journal.status = ''posted''' || chr(10) ||
                '               ) THEN' || chr(10) ||
                '                RAISE EXCEPTION ' || chr(10) ||
                '                    ''Rejected withdrawal requires a release'';' || chr(10) ||
                '            END IF;' || chr(10),
                ''
            );
            IF position('Rejected withdrawal requires a release'
                        IN function_definition) > 0 THEN
                RAISE EXCEPTION
                    'Could not remove TRON withdrawal rejection audit guard';
            END IF;
            EXECUTE function_definition;
        END;
        $migration$;
        """
    )
