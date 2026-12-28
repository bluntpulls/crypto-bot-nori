"""Allow durable TRON deposit observations for explicitly activated routes."""

from __future__ import annotations

import re

import sqlalchemy as sa

from alembic import op

revision = "0079_tron_deposit_activation"
down_revision = "0078_tron_pin_authorized_withdrawals"
branch_labels = None
depends_on = None


def _update_activity_guard(*, upgrade: bool) -> None:
    definition = op.get_bind().execute(
        sa.text(
            "SELECT pg_get_functiondef("
            "'public.guard_tron_deposit_observation()'::regprocedure)"
        )
    ).scalar_one()

    if upgrade:
        if (
            "AND NOT network.is_active" not in definition
            and "AND NOT token.is_active" not in definition
        ):
            return
        definition, network_count = re.subn(
            r"(?m)^[ \t]*AND NOT network\.is_active[ \t]*\r?\n",
            "",
            definition,
            count=1,
        )
        definition, token_count = re.subn(
            r"(?m)^[ \t]*AND NOT token\.is_active[ \t]*\r?\n",
            "",
            definition,
            count=1,
        )
        if network_count != 1 or token_count != 1:
            raise RuntimeError(
                "Installed TRON deposit identity guard does not match the "
                "expected inactive-route definition"
            )
    else:
        definition, network_count = re.subn(
            r"(?m)^([ \t]*)AND token\.id = NEW\.token_id",
            r"\1AND NOT network.is_active\n\1AND token.id = NEW.token_id",
            definition,
            count=1,
        )
        definition, token_count = re.subn(
            r"(?m)^([ \t]*)AND token\.id = NEW\.token_id",
            r"\1AND token.id = NEW.token_id\n\1AND NOT token.is_active",
            definition,
            count=1,
        )
        if network_count != 1 or token_count != 1:
            raise RuntimeError(
                "Installed TRON deposit identity guard does not match the "
                "expected activated-route definition"
            )
    op.execute(definition)


def upgrade() -> None:
    _update_activity_guard(upgrade=True)


def downgrade() -> None:
    _update_activity_guard(upgrade=False)
