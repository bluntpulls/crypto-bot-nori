"""Align the database payout guard with the current USDT fee policy version."""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "0052_fee_payout_policy_alignment"
down_revision = "0051_schema_drift_alignment"
branch_labels = None
depends_on = None

_PREVIOUS_POLICY_VERSION = "stage2.5.2-usdt20-min40-v1"
_CURRENT_POLICY_VERSION = "stage2.5.2-usdt20-min40usdt-v2"


def _replace_policy_version(old: str, new: str) -> None:
    connection = op.get_bind()
    definition = connection.execute(
        text(
            "SELECT pg_get_functiondef("
            "'public.guard_fee_payout_eligibility()'::regprocedure)"
        )
    ).scalar_one()
    if definition.count(old) != 1:
        raise RuntimeError(
            "Fee payout eligibility guard does not contain exactly one "
            f"occurrence of policy version {old!r}"
        )
    connection.exec_driver_sql(definition.replace(old, new))


def _replace_policy_constraint(old: str, new: str) -> None:
    connection = op.get_bind()
    definition = connection.execute(
        text(
            "SELECT pg_get_constraintdef(oid) "
            "FROM pg_constraint "
            "WHERE conrelid = 'public.fee_payouts'::regclass "
            "AND conname = 'ck_fee_payout_policy_version'"
        )
    ).scalar_one()
    if definition.count(old) != 1:
        raise RuntimeError(
            "Fee payout policy constraint does not contain exactly one "
            f"occurrence of policy version {old!r}"
        )
    op.drop_constraint(
        "ck_fee_payout_policy_version",
        "fee_payouts",
        type_="check",
    )
    op.create_check_constraint(
        "ck_fee_payout_policy_version",
        "fee_payouts",
        f"fee_policy_version = '{new}'",
    )


def upgrade() -> None:
    _replace_policy_version(_PREVIOUS_POLICY_VERSION, _CURRENT_POLICY_VERSION)
    _replace_policy_constraint(_PREVIOUS_POLICY_VERSION, _CURRENT_POLICY_VERSION)


def downgrade() -> None:
    connection = op.get_bind()
    has_current_policy_payouts = connection.execute(
        text(
            "SELECT EXISTS ("
            "SELECT 1 FROM public.fee_payouts "
            "WHERE fee_policy_version = :policy_version)"
        ),
        {"policy_version": _CURRENT_POLICY_VERSION},
    ).scalar_one()
    if has_current_policy_payouts:
        raise RuntimeError(
            "Cannot downgrade while fee payouts use policy version "
            f"{_CURRENT_POLICY_VERSION}"
        )
    _replace_policy_version(_CURRENT_POLICY_VERSION, _PREVIOUS_POLICY_VERSION)
    _replace_policy_constraint(_CURRENT_POLICY_VERSION, _PREVIOUS_POLICY_VERSION)
