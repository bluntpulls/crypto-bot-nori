"""Support explicitly configured Solana SPL assets."""

from __future__ import annotations

from alembic import op

revision = "0069_solana_spl_assets"
down_revision = "0068_tron_withdrawal_rejection"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE asset_kind ADD VALUE IF NOT EXISTS 'spl'")
    op.create_check_constraint(
        "ck_spl_mint_required",
        "supported_tokens",
        "CAST(kind AS VARCHAR) <> 'spl' OR "
        "(contract_address IS NOT NULL AND length(trim(contract_address)) > 0)",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_spl_mint_required",
        "supported_tokens",
        type_="check",
    )
