"""Add audited administrator fee rules for compatible withdrawal quotes."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0047_admin_fee_rules"
down_revision = "0046_saved_recipients"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "fee_rules",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("network_id", sa.Integer(), nullable=False),
        sa.Column("asset_token_id", sa.Integer(), nullable=False),
        sa.Column("transaction_type", sa.String(length=24), nullable=False),
        sa.Column(
            "percentage_rate",
            sa.Numeric(precision=12, scale=6),
            nullable=False,
            server_default="0",
        ),
        sa.Column(
            "fixed_service_fee_usd",
            sa.Numeric(precision=36, scale=18),
            nullable=False,
            server_default="0",
        ),
        sa.Column(
            "minimum_service_fee_usd",
            sa.Numeric(precision=36, scale=18),
            nullable=False,
            server_default="0",
        ),
        sa.Column(
            "maximum_service_fee_usd",
            sa.Numeric(precision=36, scale=18),
            nullable=False,
        ),
        sa.Column(
            "enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("updated_by", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "transaction_type IN ('withdrawal', 'ledger_transfer')",
            name="ck_fee_rule_transaction_type",
        ),
        sa.CheckConstraint(
            "percentage_rate >= 0 AND percentage_rate <= 2",
            name="ck_fee_rule_percentage_limit",
        ),
        sa.CheckConstraint(
            "fixed_service_fee_usd >= 0 AND fixed_service_fee_usd <= 25 "
            "AND minimum_service_fee_usd >= 0 "
            "AND minimum_service_fee_usd <= 25 "
            "AND maximum_service_fee_usd >= 0 "
            "AND maximum_service_fee_usd <= 25 "
            "AND fixed_service_fee_usd <= maximum_service_fee_usd "
            "AND minimum_service_fee_usd <= maximum_service_fee_usd",
            name="ck_fee_rule_usd_limits",
        ),
        sa.CheckConstraint("version >= 1", name="ck_fee_rule_version"),
        sa.ForeignKeyConstraint(
            ["asset_token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_fee_rule_asset_network",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "network_id",
            "asset_token_id",
            "transaction_type",
            name="uq_fee_rule_route",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_fee_rules_network_id", "fee_rules", ["network_id"])
    op.create_index("ix_fee_rules_asset_token_id", "fee_rules", ["asset_token_id"])
    op.create_table(
        "fee_rule_audit_events",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("fee_rule_id", sa.Integer(), nullable=False),
        sa.Column("network_id", sa.Integer(), nullable=False),
        sa.Column("asset_token_id", sa.Integer(), nullable=False),
        sa.Column("transaction_type", sa.String(length=24), nullable=False),
        sa.Column("admin_telegram_id", sa.BigInteger(), nullable=False),
        sa.Column("action", sa.String(length=16), nullable=False),
        sa.Column("old_configuration", sa.JSON(), nullable=True),
        sa.Column("new_configuration", sa.JSON(), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "action IN ('created', 'updated', 'deactivated')",
            name="ck_fee_rule_audit_action",
        ),
        sa.CheckConstraint(
            "reason IS NULL OR length(reason) <= 500",
            name="ck_fee_rule_audit_reason_length",
        ),
        sa.ForeignKeyConstraint(
            ["fee_rule_id"],
            ["fee_rules.id"],
            name="fk_fee_rule_audit_rule",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["asset_token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_fee_rule_audit_asset_network",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_fee_rule_audit_created_at",
        "fee_rule_audit_events",
        ["created_at"],
    )
    op.drop_constraint(
        "ck_transfer_quote_positive_amounts",
        "transfer_quotes",
        type_="check",
    )
    op.create_check_constraint(
        "ck_transfer_quote_positive_amounts",
        "transfer_quotes",
        "amount > 0 AND recipient_amount > 0 AND amount_usd > 0 "
        "AND platform_fee_amount >= 0 AND platform_fee_usd >= 0 "
        "AND ((platform_fee_amount = 0 AND platform_fee_usd = 0) OR "
        "(platform_fee_amount > 0 AND platform_fee_usd > 0)) "
        "AND estimated_network_fee >= 0 AND estimated_network_fee_usd >= 0",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_transfer_quote_positive_amounts",
        "transfer_quotes",
        type_="check",
    )
    op.create_check_constraint(
        "ck_transfer_quote_positive_amounts",
        "transfer_quotes",
        "amount > 0 AND recipient_amount > 0 AND amount_usd > 0 "
        "AND platform_fee_amount > 0 AND platform_fee_usd > 0 "
        "AND estimated_network_fee >= 0 AND estimated_network_fee_usd >= 0",
    )
    op.drop_index(
        "ix_fee_rule_audit_created_at",
        table_name="fee_rule_audit_events",
    )
    op.drop_table("fee_rule_audit_events")
    op.drop_index("ix_fee_rules_asset_token_id", table_name="fee_rules")
    op.drop_index("ix_fee_rules_network_id", table_name="fee_rules")
    op.drop_table("fee_rules")
