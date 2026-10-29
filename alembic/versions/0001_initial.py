"""Initial schema."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("telegram_id", sa.BigInteger(), nullable=False),
        sa.Column("username", sa.String(255)),
        sa.Column("language", sa.String(16), nullable=False),
        sa.Column("status", sa.Enum("active", "blocked", name="user_status"), nullable=False),
        sa.Column("last_activity", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_users_telegram_id", "users", ["telegram_id"], unique=True)

    op.create_table(
        "supported_networks",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("key", sa.String(32), nullable=False, unique=True),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("chain_id", sa.Integer(), nullable=False),
        sa.Column("is_testnet", sa.Boolean(), nullable=False),
        sa.Column("native_symbol", sa.String(16), nullable=False),
        sa.Column("explorer_url", sa.String(255), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("confirmations", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

    op.create_table(
        "supported_tokens",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("network_id", sa.Integer(), sa.ForeignKey("supported_networks.id", ondelete="CASCADE")),
        sa.Column("symbol", sa.String(32), nullable=False),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("kind", sa.Enum("native", "erc20", name="asset_kind"), nullable=False),
        sa.Column("contract_address", sa.String(64)),
        sa.Column("decimals", sa.Integer(), nullable=False),
        sa.Column("coingecko_id", sa.String(64)),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("network_id", "symbol", name="uq_token_network_symbol"),
    )

    op.create_table(
        "wallets",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE")),
        sa.Column("mode", sa.Enum("custodial", "watch_only", name="wallet_mode"), nullable=False),
        sa.Column("encrypted_private_key", sa.Text()),
        sa.Column("label", sa.String(64), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_wallets_user_id", "wallets", ["user_id"])

    op.create_table(
        "wallet_addresses",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("wallet_id", sa.Integer(), sa.ForeignKey("wallets.id", ondelete="CASCADE")),
        sa.Column("network_id", sa.Integer(), sa.ForeignKey("supported_networks.id")),
        sa.Column("address", sa.String(128), nullable=False),
        sa.Column("last_scanned_block", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("wallet_id", "network_id", name="uq_wallet_network"),
        sa.UniqueConstraint("network_id", "address", name="uq_network_address"),
    )
    op.create_index("ix_wallet_addresses_address", "wallet_addresses", ["address"])

    op.create_table(
        "withdrawal_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id")),
        sa.Column("wallet_id", sa.Integer(), sa.ForeignKey("wallets.id")),
        sa.Column("network_id", sa.Integer(), sa.ForeignKey("supported_networks.id")),
        sa.Column("token_id", sa.Integer(), sa.ForeignKey("supported_tokens.id")),
        sa.Column("to_address", sa.String(128), nullable=False),
        sa.Column("amount", sa.Numeric(36, 18), nullable=False),
        sa.Column(
            "status",
            sa.Enum("pending", "confirming", "confirmed", "failed", "cancelled", name="withdrawal_request_status"),
            nullable=False,
        ),
        sa.Column("idempotency_key", sa.String(128), nullable=False, unique=True),
        sa.Column("estimated_fee", sa.Numeric(36, 18)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

    op.create_table(
        "transactions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id")),
        sa.Column("wallet_id", sa.Integer(), sa.ForeignKey("wallets.id")),
        sa.Column("network_id", sa.Integer(), sa.ForeignKey("supported_networks.id")),
        sa.Column("token_id", sa.Integer(), sa.ForeignKey("supported_tokens.id")),
        sa.Column("direction", sa.Enum("deposit", "withdrawal", name="tx_direction"), nullable=False),
        sa.Column(
            "status",
            sa.Enum("pending", "confirming", "confirmed", "failed", "cancelled", name="tx_status"),
            nullable=False,
        ),
        sa.Column("amount", sa.Numeric(36, 18), nullable=False),
        sa.Column("fee_amount", sa.Numeric(36, 18)),
        sa.Column("asset_symbol", sa.String(32), nullable=False),
        sa.Column("from_address", sa.String(128)),
        sa.Column("to_address", sa.String(128)),
        sa.Column("tx_hash", sa.String(128)),
        sa.Column("block_number", sa.Integer()),
        sa.Column("confirmations", sa.Integer(), nullable=False),
        sa.Column("idempotency_key", sa.String(128), unique=True),
        sa.Column("error_message", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("network_id", "tx_hash", name="uq_network_tx_hash"),
    )

    op.create_table(
        "deposits",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("transaction_id", sa.Integer(), sa.ForeignKey("transactions.id"), unique=True),
        sa.Column("detected_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("notified", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

    op.create_table(
        "withdrawals",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("transaction_id", sa.Integer(), sa.ForeignKey("transactions.id"), unique=True),
        sa.Column("request_id", sa.Integer(), sa.ForeignKey("withdrawal_requests.id")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

    op.create_table(
        "audit_logs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id")),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("details", sa.Text()),
        sa.Column("ip_or_source", sa.String(64)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

    op.create_table(
        "address_denylist",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("address", sa.String(128), nullable=False, unique=True),
        sa.Column("reason", sa.String(255)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade() -> None:
    for table in (
        "address_denylist",
        "audit_logs",
        "withdrawals",
        "deposits",
        "transactions",
        "withdrawal_requests",
        "wallet_addresses",
        "wallets",
        "supported_tokens",
        "supported_networks",
        "users",
    ):
        op.drop_table(table)
    for enum_name in (
        "user_status",
        "wallet_mode",
        "asset_kind",
        "tx_direction",
        "tx_status",
        "withdrawal_request_status",
    ):
        sa.Enum(name=enum_name).drop(op.get_bind(), checkfirst=True)
