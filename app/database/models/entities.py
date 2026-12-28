from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import Enum as PyEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, TimestampMixin
from app.database.enums import (
    AssetKind,
    CheckStatus,
    InvoiceStatus,
    LedgerKind,
    TxDirection,
    TxStatus,
    UserStatus,
    WalletMode,
)


def _pg_enum_values(enum_cls: type[PyEnum], name: str) -> Enum:
    """Persist/read enum .value — for types created as lowercase in migrations."""
    return Enum(
        enum_cls,
        name=name,
        values_callable=lambda members: [item.value for item in members],
    )


class User(Base, TimestampMixin):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True, nullable=False)
    username: Mapped[str | None] = mapped_column(String(255), nullable=True)
    language: Mapped[str] = mapped_column(String(16), default="ru", nullable=False)
    status: Mapped[UserStatus] = mapped_column(
        _pg_enum_values(UserStatus, "user_status"),
        default=UserStatus.ACTIVE,
        nullable=False,
    )
    last_activity: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    withdrawal_pin_hash: Mapped[str | None] = mapped_column(
        String(128), nullable=True
    )
    withdrawal_pin_failed_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    withdrawal_pin_locked_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    withdrawal_pin_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    wallets: Mapped[list[Wallet]] = relationship(back_populates="user")


class TelegramUserAccess(Base, TimestampMixin):
    __tablename__ = "telegram_user_access"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'approved', 'blocked')",
            name="ck_telegram_user_access_status",
        ),
        Index(
            "ix_telegram_user_access_status_requested_at",
            "status",
            "requested_at",
        ),
    )

    telegram_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False
    )
    username: Mapped[str | None] = mapped_column(String(255), nullable=True)
    language: Mapped[str] = mapped_column(
        String(16), nullable=False, default="ru", server_default=text("'ru'")
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default=text("'pending'")
    )
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    reviewed_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class TelegramUserAccessEvent(Base):
    __tablename__ = "telegram_user_access_events"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ('approved', 'blocked')",
            name="ck_telegram_user_access_event_type",
        ),
        Index(
            "ix_telegram_user_access_events_telegram_id",
            "telegram_id",
            "id",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    event_type: Mapped[str] = mapped_column(String(16), nullable=False)
    admin_telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Wallet(Base, TimestampMixin):
    __tablename__ = "wallets"
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'archived')",
            name="ck_wallet_status",
        ),
        CheckConstraint(
            "wallet_type IN ('custodial', 'watch_only')",
            name="ck_wallet_type",
        ),
        CheckConstraint(
            "NOT (is_selected AND (NOT is_active OR status != 'active'))",
            name="ck_wallet_selected_active",
        ),
        CheckConstraint(
            "wallet_type <> 'watch_only' OR encrypted_tron_key IS NULL",
            name="ck_watch_only_tron_keyless",
        ),
        CheckConstraint(
            "(network_id IS NULL AND asset_token_id IS NULL) OR "
            "(network_id IS NOT NULL AND asset_token_id IS NOT NULL)",
            name="ck_wallet_asset_network_pair",
        ),
        ForeignKeyConstraint(
            ["asset_token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_wallet_asset_network",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("id", "user_id", name="uq_wallet_id_user_id"),
        Index("ix_wallets_user_status", "user_id", "status", "is_active"),
        Index(
            "ix_wallets_user_network_asset",
            "user_id",
            "network_id",
            "asset_token_id",
        ),
        Index(
            "uq_one_selected_active_wallet_per_user",
            "user_id",
            unique=True,
            postgresql_where=text(
                "is_selected = true AND is_active = true AND status = 'active'"
            ),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    network_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    asset_token_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mode: Mapped[WalletMode] = mapped_column(
        _pg_enum_values(WalletMode, "wallet_mode"),
        nullable=False,
    )
    # Encrypted private key for custodial wallets only. Never log this field.
    encrypted_private_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Separate Solana key material (base58 secret). Never log this field.
    encrypted_solana_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Independent TRON key material. Never log this field.
    encrypted_tron_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    label: Mapped[str] = mapped_column(String(64), default="primary", nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    wallet_type: Mapped[str] = mapped_column(String(16), default="custodial", nullable=False)
    is_selected: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    creation_idempotency_key: Mapped[str | None] = mapped_column(
        String(128),
        unique=True,
        nullable=True,
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    user: Mapped[User] = relationship(back_populates="wallets")
    addresses: Mapped[list[WalletAddress]] = relationship(back_populates="wallet")


class SupportedNetwork(Base, TimestampMixin):
    __tablename__ = "supported_networks"
    __table_args__ = (
        CheckConstraint(
            "network_family IN ('evm', 'solana', 'tron')",
            name="ck_supported_network_family",
        ),
        CheckConstraint(
            "(network_family = 'tron' AND key = 'tron_shasta' AND chain_id IS NULL "
            "AND is_testnet) OR "
            "(network_family = 'tron' AND key = 'tron_mainnet' AND chain_id IS NULL "
            "AND NOT is_testnet) OR "
            "(network_family IN ('evm', 'solana') "
            "AND key NOT IN ('tron_shasta', 'tron_mainnet') "
            "AND chain_id IS NOT NULL)",
            name="ck_supported_network_identity",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    network_family: Mapped[str] = mapped_column(String(16), nullable=False)
    chain_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_testnet: Mapped[bool] = mapped_column(Boolean, nullable=False)
    native_symbol: Mapped[str] = mapped_column(String(16), nullable=False)
    explorer_url: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    confirmations: Mapped[int] = mapped_column(Integer, default=3, nullable=False)

    tokens: Mapped[list[SupportedToken]] = relationship(back_populates="network")


class SupportedToken(Base, TimestampMixin):
    __tablename__ = "supported_tokens"
    __table_args__ = (
        UniqueConstraint("network_id", "symbol", name="uq_token_network_symbol"),
        CheckConstraint(
            "CAST(kind AS VARCHAR) <> 'trc20' OR "
            "(contract_address IS NOT NULL AND length(trim(contract_address)) > 0)",
            name="ck_trc20_contract_required",
        ),
        CheckConstraint(
            "CAST(kind AS VARCHAR) <> 'spl' OR "
            "(contract_address IS NOT NULL AND length(trim(contract_address)) > 0)",
            name="ck_spl_mint_required",
        ),
        UniqueConstraint("id", "network_id", name="uq_supported_token_id_network"),
        Index(
            "uq_token_network_contract_address",
            "network_id",
            "contract_address",
            unique=True,
            postgresql_where=text("contract_address IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    network_id: Mapped[int] = mapped_column(ForeignKey("supported_networks.id", ondelete="CASCADE"))
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    kind: Mapped[AssetKind] = mapped_column(
        _pg_enum_values(AssetKind, "asset_kind"),
        nullable=False,
    )
    contract_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decimals: Mapped[int] = mapped_column(Integer, nullable=False)
    coingecko_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    network: Mapped[SupportedNetwork] = relationship(back_populates="tokens")


class WalletAddress(Base, TimestampMixin):
    __tablename__ = "wallet_addresses"
    __table_args__ = (
        UniqueConstraint("wallet_id", "network_id", name="uq_wallet_network"),
        UniqueConstraint("id", "network_id", name="uq_wallet_address_id_network"),
        UniqueConstraint("network_id", "address", name="uq_network_address"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    wallet_id: Mapped[int] = mapped_column(ForeignKey("wallets.id", ondelete="CASCADE"))
    network_id: Mapped[int] = mapped_column(ForeignKey("supported_networks.id"))
    address: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    last_scanned_block: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    deposit_scan_state: Mapped[str] = mapped_column(
        String(24), default="legacy", server_default=text("'legacy'"), nullable=False
    )

    wallet: Mapped[Wallet] = relationship(back_populates="addresses")
    network: Mapped[SupportedNetwork] = relationship()


class SavedRecipient(Base, TimestampMixin):
    __tablename__ = "saved_recipients"
    __table_args__ = (
        CheckConstraint(
            "length(trim(name)) BETWEEN 1 AND 64",
            name="ck_saved_recipient_name_length",
        ),
        ForeignKeyConstraint(
            ["token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            ondelete="RESTRICT",
            name="fk_saved_recipient_token_network",
        ),
        Index(
            "uq_saved_recipient_owner_network_token_name",
            "user_id",
            "network_id",
            "token_id",
            func.lower(text("name")),
            unique=True,
        ),
        Index("ix_saved_recipients_user_name", "user_id", "name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    network_id: Mapped[int] = mapped_column(
        ForeignKey("supported_networks.id", ondelete="RESTRICT"),
        nullable=False,
    )
    token_id: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    address: Mapped[str] = mapped_column(String(255), nullable=False)


class Transaction(Base, TimestampMixin):
    __tablename__ = "transactions"
    __table_args__ = (
        CheckConstraint(
            "service_fee_amount >= 0 AND service_fee_usd >= 0",
            name="ck_transactions_nonnegative_service_fee",
        ),
        CheckConstraint(
            "(service_fee_amount = 0 AND service_fee_usd = 0) OR "
            "(service_fee_amount > 0 AND service_fee_usd > 0)",
            name="ck_transactions_service_fee_amount_pair",
        ),
        CheckConstraint(
            "(transfer_quote_id IS NULL AND service_fee_token_id IS NULL "
            "AND service_fee_amount = 0 AND service_fee_usd = 0) OR "
            "(transfer_quote_id IS NOT NULL AND service_fee_token_id IS NOT NULL)",
            name="ck_transactions_reviewed_quote_fee_identity",
        ),
        CheckConstraint(
            "NOT network_fee_is_actual OR fee_amount IS NOT NULL",
            name="ck_transactions_actual_fee_present",
        ),
        CheckConstraint(
            "event_index >= -1",
            name="ck_transactions_event_index",
        ),
        CheckConstraint(
            "block_hash IS NULL OR block_hash ~ '^[0-9a-fA-F]{64}$'",
            name="ck_transactions_block_hash",
        ),
        UniqueConstraint(
            "network_id",
            "tx_hash",
            "event_index",
            "block_hash",
            name="uq_network_tx_hash",
        ),
        UniqueConstraint("transfer_quote_id", name="uq_transaction_transfer_quote"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    wallet_id: Mapped[int] = mapped_column(ForeignKey("wallets.id"), index=True)
    network_id: Mapped[int] = mapped_column(ForeignKey("supported_networks.id"))
    token_id: Mapped[int | None] = mapped_column(ForeignKey("supported_tokens.id"), nullable=True)
    direction: Mapped[TxDirection] = mapped_column(
        _pg_enum_values(TxDirection, "tx_direction")
    )
    status: Mapped[TxStatus] = mapped_column(
        _pg_enum_values(TxStatus, "tx_status"),
        default=TxStatus.PENDING,
    )
    amount: Mapped[object] = mapped_column(Numeric(36, 18), nullable=False)
    amount_usd: Mapped[object | None] = mapped_column(Numeric(36, 18), nullable=True)
    fee_amount: Mapped[object | None] = mapped_column(Numeric(36, 18), nullable=True)
    network_fee_usd: Mapped[object | None] = mapped_column(Numeric(36, 18), nullable=True)
    network_fee_is_actual: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("false"),
        nullable=False,
    )
    transfer_quote_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("transfer_quotes.id", ondelete="RESTRICT"),
        nullable=True,
    )
    service_fee_token_id: Mapped[int | None] = mapped_column(
        ForeignKey("supported_tokens.id", ondelete="RESTRICT"),
        nullable=True,
    )
    service_fee_amount: Mapped[object] = mapped_column(
        Numeric(36, 18),
        default=Decimal("0"),
        server_default="0",
        nullable=False,
    )
    service_fee_usd: Mapped[object] = mapped_column(
        Numeric(36, 18),
        default=Decimal("0"),
        server_default="0",
        nullable=False,
    )
    asset_symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    from_address: Mapped[str | None] = mapped_column(String(128), nullable=True)
    to_address: Mapped[str | None] = mapped_column(String(128), nullable=True)
    tx_hash: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    tx_expiration_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    block_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    block_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    event_index: Mapped[int] = mapped_column(
        Integer,
        default=-1,
        server_default=text("-1"),
        nullable=False,
    )
    confirmations: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), unique=True, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    wallet: Mapped[Wallet] = relationship()
    network: Mapped[SupportedNetwork] = relationship()


class EthereumWithdrawalExecution(Base):
    __tablename__ = "ethereum_withdrawal_executions"
    __table_args__ = (
        CheckConstraint(
            "chain_id IN (1, 56, 137)",
            name="ck_ethereum_withdrawal_execution_chain",
        ),
        CheckConstraint(
            "sender_address ~ '^0x[a-fA-F0-9]{40}$'",
            name="ck_ethereum_withdrawal_execution_sender",
        ),
        CheckConstraint(
            "nonce IS NULL OR nonce >= 0",
            name="ck_ethereum_withdrawal_execution_nonce",
        ),
        CheckConstraint(
            "(nonce IS NULL) = (signed_transaction_hash IS NULL)",
            name="ck_ethereum_withdrawal_execution_signed_identity",
        ),
        CheckConstraint(
            "signed_transaction_hash IS NULL OR "
            "signed_transaction_hash ~ '^0x[a-fA-F0-9]{64}$'",
            name="ck_ethereum_withdrawal_execution_signed_hash",
        ),
        CheckConstraint(
            "(signed_transaction_hash IS NULL AND signer_id IS NULL) OR "
            "(signed_transaction_hash IS NOT NULL AND "
            "length(trim(signer_id)) > 0)",
            name="ck_ethereum_withdrawal_execution_signer_identity",
        ),
        CheckConstraint(
            "broadcast_attempt_count IN (0, 1)",
            name="ck_ethereum_withdrawal_execution_broadcast_once",
        ),
        CheckConstraint(
            "(broadcast_attempt_count = 0 AND broadcast_status IS NULL "
            "AND broadcast_attempted_at IS NULL AND broadcast_finished_at IS NULL "
            "AND broadcast_response_hash IS NULL) OR "
            "(broadcast_attempt_count = 1 AND broadcast_status IN "
            "('started', 'accepted', 'rejected', 'uncertain') "
            "AND broadcast_attempted_at IS NOT NULL "
            "AND ((broadcast_status = 'started' AND broadcast_finished_at IS NULL) "
            "OR (broadcast_status <> 'started' AND broadcast_finished_at IS NOT NULL)))",
            name="ck_ethereum_withdrawal_execution_broadcast_state",
        ),
        CheckConstraint(
            "broadcast_response_hash IS NULL OR "
            "broadcast_response_hash ~ '^0x[a-fA-F0-9]{64}$'",
            name="ck_ethereum_withdrawal_execution_response_hash",
        ),
        CheckConstraint(
            "replacement_tx_hash IS NULL OR "
            "(signed_transaction_hash IS NOT NULL AND "
            "replacement_tx_hash ~ '^0x[a-fA-F0-9]{64}$' AND "
            "replacement_tx_hash <> signed_transaction_hash)",
            name="ck_ethereum_withdrawal_execution_replacement_hash",
        ),
        CheckConstraint(
            "broadcast_start_block IS NULL OR broadcast_start_block >= 0",
            name="ck_ethereum_withdrawal_execution_start_block",
        ),
        CheckConstraint(
            "recovery_status IN ('awaiting_signature', 'prepared', 'signing', "
            "'broadcast_uncertain', 'pending', 'confirmed', 'failed', "
            "'replaced', 'dropped', 'manual_review')",
            name="ck_ethereum_withdrawal_execution_recovery_status",
        ),
        ForeignKeyConstraint(
            ["operation_id"],
            ["financial_operations.id"],
            name="fk_ethereum_withdrawal_execution_operation",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["quote_id"],
            ["transfer_quotes.id"],
            name="fk_ethereum_withdrawal_execution_quote",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["transaction_id"],
            ["transactions.id"],
            name="fk_ethereum_withdrawal_execution_transaction",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["network_id"],
            ["supported_networks.id"],
            name="fk_ethereum_withdrawal_execution_network",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "operation_id",
            name="uq_ethereum_withdrawal_execution_operation",
        ),
        UniqueConstraint(
            "quote_id",
            name="uq_ethereum_withdrawal_execution_quote",
        ),
        UniqueConstraint(
            "transaction_id",
            name="uq_ethereum_withdrawal_execution_transaction",
        ),
        UniqueConstraint(
            "signed_transaction_hash",
            name="uq_ethereum_withdrawal_execution_signed_hash",
        ),
        Index(
            "uq_ethereum_withdrawal_execution_active_nonce",
            "network_id",
            "sender_address",
            "nonce",
            unique=True,
            postgresql_where=text(
                "nonce IS NOT NULL AND recovery_status IN "
                "('prepared', 'broadcast_uncertain', 'pending', 'replaced', "
                "'dropped', 'manual_review')"
            ),
        ),
        Index(
            "ix_ethereum_withdrawal_execution_recovery",
            "recovery_status",
            "broadcast_attempted_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    operation_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    quote_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    transaction_id: Mapped[int] = mapped_column(Integer, nullable=False)
    network_id: Mapped[int] = mapped_column(Integer, nullable=False)
    sender_address: Mapped[str] = mapped_column(String(42), nullable=False)
    chain_id: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    nonce: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    signed_transaction_hash: Mapped[str | None] = mapped_column(
        String(66),
        nullable=True,
    )
    signer_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    broadcast_attempt_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    broadcast_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    broadcast_attempted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    broadcast_finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    broadcast_start_block: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    broadcast_response_hash: Mapped[str | None] = mapped_column(String(66), nullable=True)
    replacement_tx_hash: Mapped[str | None] = mapped_column(String(66), nullable=True)
    recovery_status: Mapped[str] = mapped_column(
        String(24),
        default="awaiting_signature",
        server_default=text("'awaiting_signature'"),
        nullable=False,
    )
    recovery_last_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    recovery_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class Deposit(Base, TimestampMixin):
    __tablename__ = "deposits"
    __table_args__ = (
        CheckConstraint(
            "ledger_state IN ('pending', 'credited', 'reversed', 'reorged', 'review_required')",
            name="ck_deposits_ledger_state",
        ),
        Index(
            "ix_deposits_pending_ledger",
            "ledger_state",
            "detected_at",
            postgresql_where=text("ledger_state = 'pending'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    transaction_id: Mapped[int] = mapped_column(ForeignKey("transactions.id"), unique=True)
    detected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )
    notified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    contract_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    token_account_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ledger_state: Mapped[str] = mapped_column(
        String(24),
        default="pending",
        server_default=text("'pending'"),
        nullable=False,
    )
    credited_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    reversed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    credit_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)


class SolanaTokenAccountObservation(Base, TimestampMixin):
    __tablename__ = "solana_token_account_observations"
    __table_args__ = (
        CheckConstraint(
            "length(trim(token_account_address)) BETWEEN 1 AND 64",
            name="ck_solana_token_observation_account_address",
        ),
        CheckConstraint(
            "length(trim(owner_address)) BETWEEN 1 AND 64",
            name="ck_solana_token_observation_owner_address",
        ),
        CheckConstraint(
            "length(trim(mint_address)) BETWEEN 1 AND 64",
            name="ck_solana_token_observation_mint_address",
        ),
        CheckConstraint(
            "length(trim(token_program_id)) BETWEEN 1 AND 64",
            name="ck_solana_token_observation_program_id",
        ),
        CheckConstraint(
            "first_observed_slot >= 0 AND last_observed_slot >= first_observed_slot",
            name="ck_solana_token_observation_slots",
        ),
        CheckConstraint(
            "closed_slot IS NULL OR closed_slot >= first_observed_slot",
            name="ck_solana_token_observation_closed_slot",
        ),
        UniqueConstraint(
            "network_id",
            "token_account_address",
            name="uq_solana_token_observation_network_account",
        ),
        ForeignKeyConstraint(
            ["token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            ondelete="RESTRICT",
            name="fk_solana_token_observation_asset_network",
        ),
        ForeignKeyConstraint(
            ["wallet_address_id", "network_id"],
            ["wallet_addresses.id", "wallet_addresses.network_id"],
            ondelete="RESTRICT",
            name="fk_solana_token_observation_wallet_network",
        ),
        Index(
            "ix_solana_token_observation_wallet_asset",
            "wallet_address_id",
            "token_id",
            "closed_slot",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    network_id: Mapped[int] = mapped_column(Integer, nullable=False)
    token_id: Mapped[int] = mapped_column(Integer, nullable=False)
    wallet_address_id: Mapped[int] = mapped_column(Integer, nullable=False)
    token_account_address: Mapped[str] = mapped_column(String(64), nullable=False)
    owner_address: Mapped[str] = mapped_column(String(64), nullable=False)
    mint_address: Mapped[str] = mapped_column(String(64), nullable=False)
    token_program_id: Mapped[str] = mapped_column(String(64), nullable=False)
    first_observed_slot: Mapped[int] = mapped_column(BigInteger, nullable=False)
    last_observed_slot: Mapped[int] = mapped_column(BigInteger, nullable=False)
    closed_slot: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class TronDepositObservation(Base, TimestampMixin):
    __tablename__ = "tron_deposit_observations"
    __table_args__ = (
        CheckConstraint(
            "transaction_hash ~ '^[0-9a-f]{64}$'",
            name="ck_tron_deposit_tx_hash",
        ),
        CheckConstraint(
            "block_id ~ '^[0-9a-f]{64}$'",
            name="ck_tron_deposit_block_id",
        ),
        CheckConstraint(
            "event_topic IN ('native-transfer', "
            "'ddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef')",
            name="ck_tron_deposit_transfer_topic",
        ),
        CheckConstraint("event_index >= 0", name="ck_tron_deposit_event_index"),
        CheckConstraint("block_number >= 0", name="ck_tron_deposit_block_number"),
        CheckConstraint("amount_base_units > 0", name="ck_tron_deposit_amount"),
        CheckConstraint("token_decimals = 6", name="ck_tron_deposit_decimals"),
        CheckConstraint("confirmations >= 0", name="ck_tron_deposit_confirmations"),
        CheckConstraint(
            "evidence_hash IS NULL OR evidence_hash ~ '^[0-9a-f]{64}$'",
            name="ck_tron_deposit_evidence_hash",
        ),
        CheckConstraint(
            "state IN ('OBSERVED', 'PENDING_CONFIRMATIONS', 'CONFIRMED', 'CREDITED', "
            "'CREDIT_PENDING', 'CREDIT_REJECTED', 'CREDIT_REVIEW_REQUIRED', "
            "'REORG_DETECTED', 'REVERSED', 'MANUALLY_REVIEWED')",
            name="ck_tron_deposit_state",
        ),
        UniqueConstraint(
            "network_id",
            "transaction_hash",
            "event_index",
            "token_contract_address",
            name="uq_tron_deposit_event_identity",
        ),
        UniqueConstraint("id", "network_id", "token_id", name="uq_tron_deposit_asset_identity"),
        ForeignKeyConstraint(
            ["network_id"],
            ["supported_networks.id"],
            name="fk_tron_deposit_network",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_tron_deposit_asset_network",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["wallet_address_id", "network_id"],
            ["wallet_addresses.id", "wallet_addresses.network_id"],
            name="fk_tron_deposit_wallet_address_network",
            ondelete="RESTRICT",
        ),
        Index(
            "ix_tron_deposit_pending",
            "state",
            "block_number",
            postgresql_where=text(
                "state IN ('OBSERVED', 'PENDING_CONFIRMATIONS', 'CONFIRMED')"
            ),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    network_id: Mapped[int] = mapped_column(Integer, nullable=False)
    token_id: Mapped[int] = mapped_column(Integer, nullable=False)
    wallet_address_id: Mapped[int] = mapped_column(Integer, nullable=False)
    transaction_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    event_index: Mapped[int] = mapped_column(Integer, nullable=False)
    token_contract_address: Mapped[str] = mapped_column(String(64), nullable=False)
    event_topic: Mapped[str] = mapped_column(String(64), nullable=False)
    block_number: Mapped[int] = mapped_column(BigInteger, nullable=False)
    block_id: Mapped[str] = mapped_column(String(64), nullable=False)
    sender_address: Mapped[str] = mapped_column(String(64), nullable=False)
    recipient_address: Mapped[str] = mapped_column(String(64), nullable=False)
    amount_base_units: Mapped[object] = mapped_column(Numeric(78, 0), nullable=False)
    token_decimals: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(
        String(24),
        default="OBSERVED",
        server_default=text("'OBSERVED'"),
        nullable=False,
    )
    confirmations: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    solidified_block_number: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    provider_agreement: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("false"),
        nullable=False,
    )
    evidence_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    credited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reorg_detected_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reversed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    credit_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)


class TronDepositScanCursor(Base):
    __tablename__ = "tron_deposit_scan_cursors"
    __table_args__ = (
        CheckConstraint("next_block_number >= 0", name="ck_tron_deposit_cursor_block"),
        CheckConstraint(
            "last_block_id IS NULL OR last_block_id ~ '^[0-9a-f]{64}$'",
            name="ck_tron_deposit_cursor_block_id",
        ),
    )

    wallet_address_id: Mapped[int] = mapped_column(
        ForeignKey("wallet_addresses.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    next_block_number: Mapped[int] = mapped_column(
        BigInteger,
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    last_block_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    requires_review: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("false"),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class TronDepositWorkerStatus(Base):
    __tablename__ = "tron_deposit_worker_status"
    __table_args__ = (
        CheckConstraint(
            "state IN ('starting', 'healthy', 'degraded', 'stopping', 'stopped')",
            name="ck_tron_deposit_worker_status_state",
        ),
        CheckConstraint(
            "consecutive_failures >= 0 AND addresses_processed >= 0 "
            "AND ranges_processed >= 0 AND deposits_queued >= 0 "
            "AND deposits_credited >= 0 AND credit_blocked >= 0 "
            "AND credit_failures >= 0",
            name="ck_tron_deposit_worker_status_counts",
        ),
    )

    worker_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    worker_version: Mapped[str] = mapped_column(
        String(64),
        default="nori-stage-3.6.8",
        server_default=text("'nori-stage-3.6.8'"),
        nullable=False,
    )
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    last_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_attempted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_successful_scan_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_wallet_address_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    addresses_processed: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    ranges_processed: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    deposits_queued: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    deposits_credited: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    credit_blocked: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    credit_failures: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    consecutive_failures: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)


class TreasuryWorkerStatus(Base):
    __tablename__ = "treasury_worker_status"
    __table_args__ = (
        CheckConstraint(
            "state IN ('starting', 'healthy', 'degraded', 'stopping', 'stopped', 'disabled')",
            name="ck_treasury_worker_status_state",
        ),
        CheckConstraint(
            "consecutive_failures >= 0 AND processed_count >= 0",
            name="ck_treasury_worker_status_counts",
        ),
    )

    worker_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    worker_version: Mapped[str] = mapped_column(
        String(64),
        default="nori-stage-3.6.8",
        server_default=text("'nori-stage-3.6.8'"),
        nullable=False,
    )
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    last_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_heartbeat_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    last_attempted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_successful_run_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    consecutive_failures: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    processed_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)


class OperationalAlert(Base):
    __tablename__ = "operational_alerts"
    __table_args__ = (
        CheckConstraint(
            "alert_type IN ('worker_stale', 'database_unavailable', "
            "'provider_disagreement', 'liquidity_evidence_stale', "
            "'payout_reconciliation_uncertain', 'execution_gate_unexpected', "
            "'migration_mismatch', 'repeated_worker_failures')",
            name="ck_operational_alert_type",
        ),
        CheckConstraint(
            "severity IN ('low', 'medium', 'high', 'critical')",
            name="ck_operational_alert_severity",
        ),
        CheckConstraint(
            "delivery_state IN ('open', 'delivered', 'delivery_failed')",
            name="ck_operational_alert_delivery_state",
        ),
        CheckConstraint(
            "occurrence_count >= 1",
            name="ck_operational_alert_occurrence_count",
        ),
        Index("ix_operational_alerts_last_seen_at", "last_seen_at"),
        UniqueConstraint(
            "deduplication_key",
            name="uq_operational_alert_deduplication_key",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    deduplication_key: Mapped[str] = mapped_column(String(64), nullable=False)
    alert_type: Mapped[str] = mapped_column(String(64), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    delivery_state: Mapped[str] = mapped_column(String(16), nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    occurrence_count: Mapped[int] = mapped_column(
        Integer, default=1, server_default=text("1"), nullable=False
    )
    last_delivery_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_delivered_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class OperationalWorkerInstance(Base):
    __tablename__ = "operational_worker_instances"
    __table_args__ = (
        CheckConstraint(
            "state IN ('starting', 'healthy', 'degraded', 'stopping', 'stopped')",
            name="ck_operational_worker_instance_state",
        ),
        CheckConstraint(
            "process_id > 0 AND consecutive_failures >= 0",
            name="ck_operational_worker_instance_counts",
        ),
        Index(
            "ix_operational_worker_instances_worker_heartbeat",
            "worker_name",
            "last_heartbeat_at",
        ),
    )

    instance_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    worker_name: Mapped[str] = mapped_column(String(64), nullable=False)
    process_started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    host_identity: Mapped[str] = mapped_column(String(255), nullable=False)
    process_id: Mapped[int] = mapped_column(Integer, nullable=False)
    application_version: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    last_heartbeat_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    last_attempted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    last_successful_run_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    consecutive_failures: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    stopped_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class OperationalWorkerInstanceEvent(Base):
    __tablename__ = "operational_worker_instance_events"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ('registered', 'heartbeat', 'failure', 'stopping', "
            "'stopped', 'lease_acquired', 'lease_renewed', 'lease_released', "
            "'lease_lost')",
            name="ck_operational_worker_instance_event_type",
        ),
        Index(
            "ix_operational_worker_instance_events_instance_time",
            "instance_id",
            "occurred_at",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    instance_id: Mapped[UUID] = mapped_column(
        ForeignKey(
            "operational_worker_instances.instance_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    event_type: Mapped[str] = mapped_column(String(24), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    error_category: Mapped[str | None] = mapped_column(String(64), nullable=True)


class OperationalWorkerLease(Base):
    __tablename__ = "operational_worker_leases"
    __table_args__ = (
        CheckConstraint(
            "expires_at > acquired_at",
            name="ck_operational_worker_lease_expiry",
        ),
        Index("ix_operational_worker_leases_expiry", "expires_at"),
    )

    worker_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    instance_id: Mapped[UUID] = mapped_column(
        ForeignKey(
            "operational_worker_instances.instance_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    acquired_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    renewed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    released_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class TronDepositAuditEvent(Base):
    __tablename__ = "tron_deposit_audit_events"
    __table_args__ = (
        CheckConstraint(
            "from_state IS NULL OR from_state IN ('OBSERVED', 'PENDING_CONFIRMATIONS', "
            "'CONFIRMED', 'CREDIT_PENDING', 'CREDITED', 'CREDIT_REJECTED', "
            "'CREDIT_REVIEW_REQUIRED', 'REORG_DETECTED', 'REVERSED', 'MANUALLY_REVIEWED')",
            name="ck_tron_deposit_audit_from_state",
        ),
        CheckConstraint(
            "to_state IN ('OBSERVED', 'PENDING_CONFIRMATIONS', 'CONFIRMED', 'CREDITED', "
            "'CREDIT_PENDING', 'CREDIT_REJECTED', 'CREDIT_REVIEW_REQUIRED', "
            "'REORG_DETECTED', 'REVERSED', 'MANUALLY_REVIEWED')",
            name="ck_tron_deposit_audit_to_state",
        ),
        CheckConstraint(
            "evidence_hash ~ '^[0-9a-f]{64}$'",
            name="ck_tron_deposit_audit_evidence_hash",
        ),
        ForeignKeyConstraint(
            ["observation_id"],
            ["tron_deposit_observations.id"],
            name="fk_tron_deposit_audit_observation",
            ondelete="RESTRICT",
        ),
        Index(
            "ix_tron_deposit_audit_observation",
            "observation_id",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    observation_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    from_state: Mapped[str | None] = mapped_column(String(24), nullable=True)
    to_state: Mapped[str] = mapped_column(String(24), nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    evidence_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    primary_provider_id: Mapped[str] = mapped_column(String(64), nullable=False)
    secondary_provider_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class Withdrawal(Base, TimestampMixin):
    __tablename__ = "withdrawals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    transaction_id: Mapped[int] = mapped_column(ForeignKey("transactions.id"), unique=True)
    request_id: Mapped[int | None] = mapped_column(
        ForeignKey("withdrawal_requests.id"),
        nullable=True,
    )


class WithdrawalRequest(Base, TimestampMixin):
    __tablename__ = "withdrawal_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    wallet_id: Mapped[int] = mapped_column(ForeignKey("wallets.id"))
    network_id: Mapped[int] = mapped_column(ForeignKey("supported_networks.id"))
    token_id: Mapped[int | None] = mapped_column(ForeignKey("supported_tokens.id"), nullable=True)
    to_address: Mapped[str] = mapped_column(String(128), nullable=False)
    amount: Mapped[object] = mapped_column(Numeric(36, 18), nullable=False)
    amount_usd: Mapped[object | None] = mapped_column(Numeric(36, 18), nullable=True)
    status: Mapped[TxStatus] = mapped_column(
        _pg_enum_values(TxStatus, "withdrawal_request_status")
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    estimated_fee: Mapped[object | None] = mapped_column(Numeric(36, 18), nullable=True)


class MiniAppOperation(Base, TimestampMixin):
    __tablename__ = "miniapp_operations"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_miniapp_operation_idempotency_key"),
        CheckConstraint(
            "operation_type IN ('withdrawal', 'ledger_transfer')",
            name="ck_miniapp_operation_type",
        ),
        CheckConstraint(
            "status IN ('pending', 'completed', 'failed')",
            name="ck_miniapp_operation_status",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    operation_type: Mapped[str] = mapped_column(String(24), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        default="pending",
        server_default="pending",
        nullable=False,
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    wallet_id: Mapped[int] = mapped_column(
        ForeignKey("wallets.id", ondelete="RESTRICT"),
        index=True,
        nullable=False,
    )
    transaction_id: Mapped[int | None] = mapped_column(
        ForeignKey("transactions.id", ondelete="RESTRICT"),
        unique=True,
        nullable=True,
    )
    ledger_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    platform_fee_amount: Mapped[object | None] = mapped_column(
        Numeric(36, 18),
        nullable=True,
    )
    platform_fee_usd: Mapped[object | None] = mapped_column(
        Numeric(36, 18),
        nullable=True,
    )
    fee_collector_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )


class AuditLog(Base, TimestampMixin):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    details: Mapped[str | None] = mapped_column(Text, nullable=True)
    ip_or_source: Mapped[str | None] = mapped_column(String(64), nullable=True)


class AddressDenylist(Base, TimestampMixin):
    __tablename__ = "address_denylist"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    address: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)


class PaymentCheck(Base, TimestampMixin):
    """xRocket / CryptoBot-style transferable check."""

    __tablename__ = "payment_checks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(32), unique=True, index=True, nullable=False)
    creator_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    creator_wallet_id: Mapped[int] = mapped_column(ForeignKey("wallets.id"), index=True)
    network_id: Mapped[int] = mapped_column(ForeignKey("supported_networks.id"))
    token_id: Mapped[int | None] = mapped_column(ForeignKey("supported_tokens.id"), nullable=True)
    asset_symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    amount: Mapped[object] = mapped_column(Numeric(36, 18), nullable=False)
    status: Mapped[CheckStatus] = mapped_column(
        _pg_enum_values(CheckStatus, "check_status"), default=CheckStatus.ACTIVE, nullable=False
    )
    claimer_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    claim_tx_id: Mapped[int | None] = mapped_column(ForeignKey("transactions.id"), nullable=True)
    password: Mapped[str | None] = mapped_column(String(128), nullable=True)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    max_activations: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    activations_used: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    allowed_username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    required_chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PaymentCheckClaim(Base, TimestampMixin):
    __tablename__ = "payment_check_claims"
    __table_args__ = (
        CheckConstraint(
            "length(trim(idempotency_key)) > 0",
            name="ck_payment_check_claim_idempotency_key",
        ),
        CheckConstraint(
            "(terminal_reason IS NULL AND terminal_at IS NULL) OR "
            "(terminal_reason IN ('expired', 'cancelled') AND terminal_at IS NOT NULL)",
            name="ck_payment_check_claim_terminal_state",
        ),
        CheckConstraint(
            "completed_at IS NULL OR terminal_reason IS NULL",
            name="ck_payment_check_claim_completion_state",
        ),
        ForeignKeyConstraint(
            ["quote_id"],
            ["transfer_quotes.id"],
            name="fk_payment_check_claim_quote",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("quote_id", name="uq_payment_check_claim_quote"),
        UniqueConstraint("idempotency_key", name="uq_payment_check_claim_idempotency"),
        Index(
            "ix_payment_check_claims_check_created",
            "payment_check_id",
            "created_at",
        ),
        Index(
            "ix_payment_check_claims_claimant_created",
            "claimant_user_id",
            "created_at",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    payment_check_id: Mapped[int] = mapped_column(
        ForeignKey("payment_checks.id", ondelete="RESTRICT"),
        nullable=False,
    )
    claimant_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    quote_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    terminal_reason: Mapped[str | None] = mapped_column(String(16), nullable=True)
    terminal_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )


class LedgerEntry(Base, TimestampMixin):
    """Internal balance moves (CryptoBot-style instant transfers)."""

    __tablename__ = "ledger_entries"
    __table_args__ = (
        UniqueConstraint("user_id", "ref", "kind", name="uq_ledger_entry_operation"),
        Index(
            "ix_ledger_entries_user_asset",
            "user_id",
            "network_id",
            "asset_symbol",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    counterparty_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    network_id: Mapped[int] = mapped_column(ForeignKey("supported_networks.id"), nullable=False)
    asset_symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    amount: Mapped[object] = mapped_column(Numeric(36, 18), nullable=False)
    kind: Mapped[LedgerKind] = mapped_column(
        _pg_enum_values(LedgerKind, "ledger_kind"), nullable=False
    )
    ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)


class PaymentInvoice(Base, TimestampMixin):
    """Payment request — CryptoBot / xRocket invoice."""

    __tablename__ = "payment_invoices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(32), unique=True, index=True, nullable=False)
    creator_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    network_id: Mapped[int] = mapped_column(ForeignKey("supported_networks.id"))
    token_id: Mapped[int | None] = mapped_column(ForeignKey("supported_tokens.id"), nullable=True)
    asset_symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    amount: Mapped[object] = mapped_column(Numeric(36, 18), nullable=False)
    status: Mapped[InvoiceStatus] = mapped_column(
        _pg_enum_values(InvoiceStatus, "invoice_status"),
        default=InvoiceStatus.ACTIVE,
        nullable=False,
    )
    payer_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TransferQuote(Base):
    __tablename__ = "transfer_quotes"
    __table_args__ = (
        CheckConstraint(
            "operation_type IN ('withdrawal', 'ledger_transfer')",
            name="ck_transfer_quote_operation_type",
        ),
        CheckConstraint(
            "status IN ('quoted', 'confirmed', 'expired', 'cancelled')",
            name="ck_transfer_quote_status",
        ),
        CheckConstraint(
            "(operation_type = 'withdrawal' AND recipient_address IS NOT NULL "
            "AND length(trim(recipient_address)) > 0 AND recipient_user_id IS NULL "
            "AND network_fee_token_id IS NOT NULL) OR "
            "(operation_type = 'ledger_transfer' AND recipient_address IS NULL "
            "AND recipient_user_id IS NOT NULL AND recipient_user_id <> user_id "
            "AND network_fee_token_id IS NULL AND estimated_network_fee = 0 "
            "AND estimated_network_fee_usd = 0 AND maximum_network_fee IS NULL "
            "AND maximum_network_fee_usd IS NULL)",
            name="ck_transfer_quote_recipient_and_network_fee",
        ),
        CheckConstraint(
            "amount > 0 AND recipient_amount > 0 AND amount_usd > 0 "
            "AND platform_fee_amount >= 0 AND platform_fee_usd >= 0 "
            "AND ((platform_fee_amount = 0 AND platform_fee_usd = 0) OR "
            "(platform_fee_amount > 0 AND platform_fee_usd > 0)) "
            "AND estimated_network_fee >= 0 AND estimated_network_fee_usd >= 0",
            name="ck_transfer_quote_positive_amounts",
        ),
        CheckConstraint(
            "(maximum_network_fee IS NULL AND maximum_network_fee_usd IS NULL) OR "
            "(maximum_network_fee IS NOT NULL AND maximum_network_fee_usd IS NOT NULL "
            "AND maximum_network_fee >= estimated_network_fee "
            "AND maximum_network_fee_usd >= estimated_network_fee_usd)",
            name="ck_transfer_quote_network_fee_cap",
        ),
        CheckConstraint(
            "expires_at > created_at",
            name="ck_transfer_quote_expiry",
        ),
        ForeignKeyConstraint(
            ["wallet_id", "user_id"],
            ["wallets.id", "wallets.user_id"],
            name="fk_transfer_quote_wallet_owner",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["recipient_wallet_id", "recipient_user_id"],
            ["wallets.id", "wallets.user_id"],
            name="fk_transfer_quote_recipient_wallet_owner",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["asset_token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_transfer_quote_asset_network",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["fee_token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_transfer_quote_fee_asset_network",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["network_fee_token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_transfer_quote_network_fee_asset_network",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("id", "operation_type", name="uq_transfer_quote_id_type"),
        Index(
            "uq_transfer_quote_user_idempotency",
            "user_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text(
                "idempotency_key IS NOT NULL AND status NOT IN ('expired', 'cancelled')"
            ),
        ),
        Index("ix_transfer_quotes_user_expiry", "user_id", "expires_at"),
        Index("ix_transfer_quotes_wallet_created", "wallet_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    wallet_id: Mapped[int] = mapped_column(Integer, nullable=False)
    operation_type: Mapped[str] = mapped_column(String(24), nullable=False)
    network_id: Mapped[int] = mapped_column(
        ForeignKey("supported_networks.id", ondelete="RESTRICT"),
        nullable=False,
    )
    asset_token_id: Mapped[int] = mapped_column(Integer, nullable=False)
    recipient_address: Mapped[str | None] = mapped_column(String(128), nullable=True)
    recipient_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    recipient_wallet_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    amount: Mapped[object] = mapped_column(Numeric(36, 18), nullable=False)
    recipient_amount: Mapped[object] = mapped_column(Numeric(36, 18), nullable=False)
    amount_usd: Mapped[object] = mapped_column(Numeric(36, 18), nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    fee_token_id: Mapped[int] = mapped_column(Integer, nullable=False)
    platform_fee_amount: Mapped[object] = mapped_column(Numeric(36, 18), nullable=False)
    platform_fee_usd: Mapped[object] = mapped_column(Numeric(36, 18), nullable=False)
    network_fee_token_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    estimated_network_fee: Mapped[object] = mapped_column(Numeric(36, 18), nullable=False)
    estimated_network_fee_usd: Mapped[object] = mapped_column(Numeric(36, 18), nullable=False)
    maximum_network_fee: Mapped[object | None] = mapped_column(Numeric(36, 18), nullable=True)
    maximum_network_fee_usd: Mapped[object | None] = mapped_column(Numeric(36, 18), nullable=True)
    price_provenance: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    policy_version: Mapped[str] = mapped_column(String(32), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        default="quoted",
        server_default=text("'quoted'"),
        nullable=False,
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TronWithdrawalIntent(Base):
    __tablename__ = "tron_withdrawal_intents"
    __table_args__ = (
        CheckConstraint(
            "status IN ('CREATED', 'QUOTED', 'AWAITING_CONFIRMATION', 'RESERVED', "
            "'APPROVED', 'SIGNING', 'SIGNED', 'SUBMITTED', 'CONFIRMING', "
            "'COMPLETED', 'REJECTED', 'EXPIRED', 'CANCELLED', 'FAILED', "
            "'UNCERTAIN', 'MANUAL_REVIEW')",
            name="ck_tron_withdrawal_intent_status",
        ),
        CheckConstraint(
            "intent_fingerprint ~ '^[0-9a-f]{64}$'",
            name="ck_tron_withdrawal_intent_fingerprint",
        ),
        CheckConstraint(
            "unsigned_transaction_hash IS NULL OR "
            "unsigned_transaction_hash ~ '^[0-9a-f]{64}$'",
            name="ck_tron_withdrawal_unsigned_hash",
        ),
        CheckConstraint(
            "transaction_id IS NULL OR transaction_id ~ '^[0-9a-f]{64}$'",
            name="ck_tron_withdrawal_transaction_id",
        ),
        CheckConstraint(
            "signed_transaction_hash IS NULL OR "
            "signed_transaction_hash ~ '^[0-9a-f]{64}$'",
            name="ck_tron_withdrawal_signed_hash",
        ),
        ForeignKeyConstraint(
            ["quote_id"],
            ["transfer_quotes.id"],
            name="fk_tron_withdrawal_intent_quote",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["operation_id"],
            ["financial_operations.id"],
            name="fk_tron_withdrawal_intent_operation",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("quote_id", name="uq_tron_withdrawal_intent_quote"),
        UniqueConstraint("operation_id", name="uq_tron_withdrawal_intent_operation"),
        Index("ix_tron_withdrawal_intents_status_updated", "status", "updated_at"),
        Index(
            "uq_tron_withdrawal_transaction_id",
            "transaction_id",
            unique=True,
            postgresql_where=text("transaction_id IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    quote_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    operation_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    intent_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_estimate: Mapped[dict[str, object] | None] = mapped_column(JSON, nullable=True)
    unsigned_transaction_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    transaction_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    signed_transaction_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class SolanaWithdrawalIntent(Base):
    __tablename__ = "solana_withdrawal_intents"
    __table_args__ = (
        CheckConstraint(
            "status IN ('requested', 'quoted', 'reserved', 'pending_review', "
            "'approved', 'rejected', 'expired', 'signing_pending', 'signed', "
            "'broadcast_pending', 'broadcast_unknown', 'submitted', 'confirmed', "
            "'finalized', 'failed', 'recovery_required')",
            name="ck_solana_withdrawal_intent_status",
        ),
        CheckConstraint(
            "network_key = 'solana_mainnet' AND chain_id = 101 "
            "AND asset_kind IN ('native', 'spl')",
            name="ck_solana_withdrawal_intent_network_asset",
        ),
        CheckConstraint(
            "(asset_kind = 'native' AND mint_address IS NULL "
            "AND token_program_id IS NULL AND destination_token_account IS NULL) OR "
            "(asset_kind = 'spl' AND mint_address IS NOT NULL "
            "AND token_program_id IS NOT NULL "
            "AND destination_token_account IS NOT NULL)",
            name="ck_solana_withdrawal_intent_token_identity",
        ),
        CheckConstraint(
            "amount_base_units > 0 AND base_fee_lamports >= 0 "
            "AND priority_fee_lamports >= 0 AND compute_unit_limit > 0 "
            "AND compute_unit_price_micro_lamports >= 0 "
            "AND rent_reserve_lamports >= 0 "
            "AND required_sol_reserve_lamports >= 0",
            name="ck_solana_withdrawal_intent_amounts",
        ),
        CheckConstraint(
            "required_sol_reserve_lamports = base_fee_lamports "
            "+ priority_fee_lamports + rent_reserve_lamports",
            name="ck_solana_withdrawal_intent_sol_reserve",
        ),
        CheckConstraint(
            "recovery_status IN ('not_required', 'pending', 'recovery_required')",
            name="ck_solana_withdrawal_intent_recovery_status",
        ),
        CheckConstraint(
            "blockhash IS NULL OR length(trim(blockhash)) BETWEEN 1 AND 64",
            name="ck_solana_withdrawal_intent_blockhash",
        ),
        ForeignKeyConstraint(
            ["quote_id"],
            ["transfer_quotes.id"],
            name="fk_solana_withdrawal_intent_quote",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["operation_id"],
            ["financial_operations.id"],
            name="fk_solana_withdrawal_intent_operation",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["network_id"],
            ["supported_networks.id"],
            name="fk_solana_withdrawal_intent_network",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["asset_token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_solana_withdrawal_intent_asset_network",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["wallet_id", "user_id"],
            ["wallets.id", "wallets.user_id"],
            name="fk_solana_withdrawal_intent_wallet_owner",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("quote_id", name="uq_solana_withdrawal_intent_quote"),
        UniqueConstraint("operation_id", name="uq_solana_withdrawal_intent_operation"),
        UniqueConstraint(
            "transaction_signature",
            name="uq_solana_withdrawal_intent_signature",
        ),
        Index(
            "ix_solana_withdrawal_intent_status_updated",
            "status",
            "updated_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    quote_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    operation_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    wallet_id: Mapped[int] = mapped_column(Integer, nullable=False)
    network_id: Mapped[int] = mapped_column(Integer, nullable=False)
    network_key: Mapped[str] = mapped_column(String(32), nullable=False)
    chain_id: Mapped[int] = mapped_column(Integer, nullable=False)
    asset_token_id: Mapped[int] = mapped_column(Integer, nullable=False)
    asset_symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    asset_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    mint_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    token_program_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    destination_address: Mapped[str] = mapped_column(String(64), nullable=False)
    destination_token_account: Mapped[str | None] = mapped_column(String(64), nullable=True)
    amount_base_units: Mapped[object] = mapped_column(Numeric(20, 0), nullable=False)
    base_fee_lamports: Mapped[int] = mapped_column(BigInteger, nullable=False)
    priority_fee_lamports: Mapped[int] = mapped_column(BigInteger, nullable=False)
    compute_unit_limit: Mapped[int] = mapped_column(Integer, nullable=False)
    compute_unit_price_micro_lamports: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
    )
    rent_reserve_lamports: Mapped[int] = mapped_column(
        BigInteger,
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    required_sol_reserve_lamports: Mapped[int] = mapped_column(BigInteger, nullable=False)
    quote_expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(
        String(24),
        default="quoted",
        server_default=text("'quoted'"),
        nullable=False,
    )
    transaction_signature: Mapped[str | None] = mapped_column(String(88), nullable=True)
    blockhash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_valid_block_height: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    confirmation_slot: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    finalized_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    recovery_status: Mapped[str] = mapped_column(
        String(32),
        default="not_required",
        server_default=text("'not_required'"),
        nullable=False,
    )
    recovery_last_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    recovery_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class SolanaWithdrawalAuditEvent(Base):
    __tablename__ = "solana_withdrawal_audit_events"
    __table_args__ = (
        CheckConstraint(
            "from_state IS NULL OR from_state IN ('requested', 'quoted', 'reserved', "
            "'pending_review', 'approved', 'rejected', 'expired', 'signing_pending', "
            "'signed', 'broadcast_pending', 'broadcast_unknown', 'submitted', "
            "'confirmed', 'finalized', 'failed', 'recovery_required')",
            name="ck_solana_withdrawal_audit_from_state",
        ),
        CheckConstraint(
            "to_state IN ('requested', 'quoted', 'reserved', 'pending_review', "
            "'approved', 'rejected', 'expired', 'signing_pending', 'signed', "
            "'broadcast_pending', 'broadcast_unknown', 'submitted', 'confirmed', "
            "'finalized', 'failed', 'recovery_required')",
            name="ck_solana_withdrawal_audit_to_state",
        ),
        CheckConstraint(
            "length(trim(actor)) > 0 AND length(trim(event_key)) > 0",
            name="ck_solana_withdrawal_audit_identity",
        ),
        ForeignKeyConstraint(
            ["intent_id"],
            ["solana_withdrawal_intents.id"],
            name="fk_solana_withdrawal_audit_intent",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "intent_id",
            "event_key",
            name="uq_solana_withdrawal_audit_event_key",
        ),
        Index(
            "ix_solana_withdrawal_audit_intent_created",
            "intent_id",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    intent_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    from_state: Mapped[str | None] = mapped_column(String(24), nullable=True)
    to_state: Mapped[str] = mapped_column(String(24), nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    event_key: Mapped[str] = mapped_column(String(128), nullable=False)
    evidence_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    details: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class TronWithdrawalAuditEvent(Base):
    __tablename__ = "tron_withdrawal_audit_events"
    __table_args__ = (
        CheckConstraint(
            "from_state IS NULL OR from_state IN ('CREATED', 'QUOTED', "
            "'AWAITING_CONFIRMATION', 'RESERVED', 'APPROVED', 'SIGNING', 'SIGNED', "
            "'SUBMITTED', 'CONFIRMING', 'COMPLETED', 'REJECTED', 'EXPIRED', "
            "'CANCELLED', 'FAILED', 'UNCERTAIN', 'MANUAL_REVIEW')",
            name="ck_tron_withdrawal_audit_from_state",
        ),
        CheckConstraint(
            "to_state IN ('CREATED', 'QUOTED', 'AWAITING_CONFIRMATION', 'RESERVED', "
            "'APPROVED', 'SIGNING', 'SIGNED', 'SUBMITTED', 'CONFIRMING', "
            "'COMPLETED', 'REJECTED', 'EXPIRED', 'CANCELLED', 'FAILED', "
            "'UNCERTAIN', 'MANUAL_REVIEW')",
            name="ck_tron_withdrawal_audit_to_state",
        ),
        CheckConstraint(
            "evidence_hash ~ '^[0-9a-f]{64}$'",
            name="ck_tron_withdrawal_audit_evidence_hash",
        ),
        ForeignKeyConstraint(
            ["intent_id"],
            ["tron_withdrawal_intents.id"],
            name="fk_tron_withdrawal_audit_intent",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    intent_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    from_state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    to_state: Mapped[str] = mapped_column(String(32), nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    evidence_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class TronWithdrawalSignedTransaction(Base):
    __tablename__ = "tron_withdrawal_signed_transactions"
    __table_args__ = (
        UniqueConstraint("intent_id", name="uq_tron_withdrawal_signed_intent"),
        UniqueConstraint("transaction_id", name="uq_tron_withdrawal_signed_txid"),
        CheckConstraint(
            "signing_request_fingerprint ~ '^[0-9a-f]{64}$'",
            name="ck_tron_withdrawal_signing_fingerprint",
        ),
        CheckConstraint(
            "unsigned_transaction_hash ~ '^[0-9a-f]{64}$'",
            name="ck_tron_withdrawal_signed_unsigned_hash",
        ),
        CheckConstraint(
            "signed_transaction_hash ~ '^[0-9a-f]{64}$'",
            name="ck_tron_withdrawal_signed_transaction_hash",
        ),
        CheckConstraint(
            "transaction_id ~ '^[0-9a-f]{64}$'",
            name="ck_tron_withdrawal_signed_transaction_id",
        ),
        CheckConstraint("length(trim(signer_id)) > 0", name="ck_tron_withdrawal_signer"),
        CheckConstraint(
            "length(encrypted_signed_transaction) > 0",
            name="ck_tron_withdrawal_signed_ciphertext",
        ),
        ForeignKeyConstraint(
            ["intent_id"],
            ["tron_withdrawal_intents.id"],
            name="fk_tron_withdrawal_signed_intent",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    intent_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    signer_id: Mapped[str] = mapped_column(String(128), nullable=False)
    signing_request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    unsigned_transaction_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    signed_transaction_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    transaction_id: Mapped[str] = mapped_column(String(64), nullable=False)
    encrypted_signed_transaction: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class TronWithdrawalBroadcastAttempt(Base):
    __tablename__ = "tron_withdrawal_broadcast_attempts"
    __table_args__ = (
        UniqueConstraint("intent_id", name="uq_tron_withdrawal_one_broadcast"),
        UniqueConstraint("transaction_id", name="uq_tron_withdrawal_broadcast_txid"),
        CheckConstraint(
            "status IN ('started', 'accepted', 'uncertain', 'rejected')",
            name="ck_tron_withdrawal_broadcast_status",
        ),
        CheckConstraint(
            "request_hash ~ '^[0-9a-f]{64}$'",
            name="ck_tron_withdrawal_broadcast_request_hash",
        ),
        CheckConstraint(
            "response_hash IS NULL OR response_hash ~ '^[0-9a-f]{64}$'",
            name="ck_tron_withdrawal_broadcast_response_hash",
        ),
        CheckConstraint(
            "(status = 'started' AND finished_at IS NULL) OR "
            "(status <> 'started' AND finished_at IS NOT NULL)",
            name="ck_tron_withdrawal_broadcast_completion",
        ),
        ForeignKeyConstraint(
            ["intent_id"],
            ["tron_withdrawal_intents.id"],
            name="fk_tron_withdrawal_broadcast_intent",
            ondelete="RESTRICT",
        ),
        Index(
            "ix_tron_withdrawal_broadcast_status",
            "status",
            "started_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    intent_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    transaction_id: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    response_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class FinancialOperation(Base):
    __tablename__ = "financial_operations"
    __table_args__ = (
        CheckConstraint(
            "status IN ('reserved', 'uncertain', 'succeeded', 'failed', 'cancelled')",
            name="ck_financial_operation_status",
        ),
        CheckConstraint(
            "review_status IN "
            "('not_required', 'pending_review', 'approved', 'rejected', 'legacy_confirmed')",
            name="ck_financial_operation_review_status",
        ),
        UniqueConstraint("quote_id", name="uq_financial_operation_quote"),
        UniqueConstraint("idempotency_key", name="uq_financial_operation_idempotency"),
        CheckConstraint(
            "(recipient_user_id IS NULL AND recipient_wallet_id IS NULL) OR "
            "(recipient_user_id IS NOT NULL AND recipient_wallet_id IS NOT NULL)",
            name="ck_financial_operation_recipient_wallet_pair",
        ),
        Index("ix_financial_operations_status_created", "status", "created_at"),
        ForeignKeyConstraint(
            ["quote_id", "operation_type"],
            ["transfer_quotes.id", "transfer_quotes.operation_type"],
            name="fk_financial_operation_quote_type",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["recipient_wallet_id", "recipient_user_id"],
            ["wallets.id", "wallets.user_id"],
            name="fk_financial_operation_recipient_wallet_owner",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    quote_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    operation_type: Mapped[str] = mapped_column(String(24), nullable=False)
    recipient_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    recipient_wallet_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        default="reserved",
        server_default=text("'reserved'"),
        nullable=False,
    )
    review_status: Mapped[str] = mapped_column(
        String(24),
        default="not_required",
        server_default=text("'not_required'"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class WithdrawalReviewDecision(Base):
    __tablename__ = "withdrawal_review_decisions"
    __table_args__ = (
        CheckConstraint(
            "action IN ('approved', 'rejected')",
            name="ck_withdrawal_review_decision_action",
        ),
        CheckConstraint(
            "length(trim(actor)) > 0",
            name="ck_withdrawal_review_decision_actor",
        ),
        UniqueConstraint("operation_id", name="uq_withdrawal_review_decision_operation"),
        UniqueConstraint(
            "operation_id",
            "idempotency_key",
            name="uq_withdrawal_review_decision_idempotency",
        ),
        ForeignKeyConstraint(
            ["operation_id"],
            ["financial_operations.id"],
            name="fk_withdrawal_review_decision_operation",
            ondelete="RESTRICT",
        ),
        Index("ix_withdrawal_review_decisions_created", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    operation_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class FinancialAccount(Base):
    __tablename__ = "financial_accounts"
    __table_args__ = (
        CheckConstraint(
            "account_type IN "
            "('customer_wallet', 'customer_reserved', 'platform_fee_payable', "
            "'platform_revenue', 'treasury', 'deposit_clearing', "
            "'withdrawal_clearing', 'treasury_bridge_clearing', "
            "'treasury_payout_clearing', 'treasury_actual_asset', "
            "'treasury_funding_clearing', 'treasury_network_expense')",
            name="ck_financial_account_type",
        ),
        CheckConstraint(
            "(account_type IN ('customer_wallet', 'customer_reserved') AND wallet_id IS NOT NULL) "
            "OR (account_type NOT IN ('customer_wallet', 'customer_reserved') "
            "AND wallet_id IS NULL)",
            name="ck_financial_account_wallet_owner",
        ),
        ForeignKeyConstraint(
            ["asset_token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_financial_account_asset_network",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "id",
            "network_id",
            "asset_token_id",
            name="uq_financial_account_identity",
        ),
        Index(
            "uq_financial_customer_wallet_asset",
            "wallet_id",
            "account_type",
            "network_id",
            "asset_token_id",
            unique=True,
            postgresql_where=text(
                "account_type IN ('customer_wallet', 'customer_reserved')"
            ),
        ),
        Index(
            "uq_financial_system_account_asset",
            "account_type",
            "network_id",
            "asset_token_id",
            unique=True,
            postgresql_where=text(
                "account_type NOT IN ('customer_wallet', 'customer_reserved')"
            ),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    account_type: Mapped[str] = mapped_column(String(32), nullable=False)
    wallet_id: Mapped[int | None] = mapped_column(
        ForeignKey("wallets.id", ondelete="RESTRICT"),
        nullable=True,
    )
    network_id: Mapped[int] = mapped_column(
        ForeignKey("supported_networks.id", ondelete="RESTRICT"),
        nullable=False,
    )
    asset_token_id: Mapped[int] = mapped_column(Integer, nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default=text("true"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class FinancialJournal(Base):
    __tablename__ = "financial_journals"
    __table_args__ = (
        CheckConstraint(
            "journal_type IN ('reservation', 'accrual', 'release', 'reversal', "
            "'settlement', 'deposit', 'deposit_reversal', 'internal_transfer', "
            "'withdrawal_reservation', 'withdrawal_release', 'withdrawal_settlement', "
            "'treasury_payout_source', 'treasury_payout_dest', "
            "'treasury_payout_asset', 'treasury_network_fee', "
            "'treasury_liquidity_funding')",
            name="ck_financial_journal_type",
        ),
        CheckConstraint(
            "(journal_type = 'settlement' AND operation_id IS NULL AND settlement_id IS NOT NULL "
            "AND deposit_observation_id IS NULL AND deposit_id IS NULL) "
            "OR (journal_type IN ('deposit', 'deposit_reversal') "
            "AND operation_id IS NULL AND settlement_id IS NULL "
            "AND ((deposit_observation_id IS NOT NULL AND deposit_id IS NULL) OR "
            "(deposit_observation_id IS NULL AND deposit_id IS NOT NULL))) OR "
            "(journal_type IN ('treasury_payout_source', 'treasury_payout_dest', "
            "'treasury_payout_asset', 'treasury_network_fee') "
            "AND operation_id IS NULL AND settlement_id IS NULL "
            "AND deposit_observation_id IS NULL "
            "AND deposit_id IS NULL "
            "AND treasury_payout_execution_id IS NOT NULL "
            "AND treasury_payout_leg IS NOT NULL "
            "AND treasury_payout_network_id IS NOT NULL "
            "AND treasury_payout_asset_token_id IS NOT NULL "
            "AND treasury_liquidity_event_id IS NULL "
            "AND ((journal_type = 'treasury_payout_source' "
            "AND treasury_payout_leg = 'source' "
            "AND treasury_payout_bridge_rate = 1) OR "
            "(journal_type = 'treasury_payout_dest' "
            "AND treasury_payout_leg = 'destination' "
            "AND treasury_payout_bridge_rate = 1) OR "
            "(journal_type = 'treasury_payout_asset' "
            "AND treasury_payout_leg = 'asset' "
            "AND treasury_payout_bridge_rate IS NULL) OR "
            "(journal_type = 'treasury_network_fee' "
            "AND treasury_payout_leg = 'network_fee' "
            "AND treasury_payout_bridge_rate IS NULL))) OR "
            "(journal_type = 'treasury_liquidity_funding' "
            "AND operation_id IS NULL AND settlement_id IS NULL "
            "AND deposit_observation_id IS NULL "
            "AND deposit_id IS NULL "
            "AND treasury_payout_execution_id IS NULL "
            "AND treasury_liquidity_event_id IS NOT NULL) OR "
            "(journal_type NOT IN ('settlement', 'deposit', 'deposit_reversal', "
            "'treasury_liquidity_funding') "
            "AND journal_type NOT IN ('treasury_payout_source', "
            "'treasury_payout_dest', 'treasury_payout_asset', "
            "'treasury_network_fee') "
            "AND operation_id IS NOT NULL AND settlement_id IS NULL "
            "AND deposit_observation_id IS NULL "
            "AND deposit_id IS NULL "
            "AND treasury_payout_execution_id IS NULL "
            "AND treasury_liquidity_event_id IS NULL "
            "AND treasury_payout_leg IS NULL "
            "AND treasury_payout_network_id IS NULL "
            "AND treasury_payout_asset_token_id IS NULL "
            "AND treasury_payout_bridge_rate IS NULL)",
            name="ck_financial_journal_reference",
        ),
        CheckConstraint(
            "(journal_type IN ('reversal', 'deposit_reversal') "
            "AND reversal_of_id IS NOT NULL) OR "
            "(journal_type NOT IN ('reversal', 'deposit_reversal') "
            "AND reversal_of_id IS NULL)",
            name="ck_financial_journal_reversal_reference",
        ),
        CheckConstraint(
            "(status = 'draft' AND posted_at IS NULL) OR "
            "(status = 'posted' AND posted_at IS NOT NULL)",
            name="ck_financial_journal_posted_at",
        ),
        UniqueConstraint("idempotency_key", name="uq_financial_journal_idempotency"),
        UniqueConstraint("reversal_of_id", name="uq_financial_journal_reversal"),
        UniqueConstraint("settlement_id", name="uq_financial_journal_settlement"),
        UniqueConstraint(
            "treasury_payout_execution_id",
            "treasury_payout_leg",
            name="uq_financial_journal_treasury_payout_leg",
        ),
        ForeignKeyConstraint(
            ["deposit_observation_id"],
            ["tron_deposit_observations.id"],
            name="fk_financial_journal_deposit_observation",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["deposit_id"],
            ["deposits.id"],
            name="fk_financial_journal_deposit",
            ondelete="RESTRICT",
        ),
        Index(
            "uq_financial_journal_deposit_id_type",
            "deposit_id",
            "journal_type",
            unique=True,
            postgresql_where=text("deposit_id IS NOT NULL"),
        ),
        Index(
            "uq_financial_journal_deposit_source_type",
            "deposit_observation_id",
            "journal_type",
            unique=True,
            postgresql_where=text("deposit_observation_id IS NOT NULL"),
        ),
        Index(
            "uq_financial_journal_original_accrual",
            "operation_id",
            unique=True,
            postgresql_where=text("journal_type = 'accrual'"),
        ),
        Index(
            "uq_financial_journal_internal_transfer",
            "operation_id",
            unique=True,
            postgresql_where=text("journal_type = 'internal_transfer'"),
        ),
        CheckConstraint(
            "(journal_type = 'settlement' AND settlement_id IS NOT NULL "
            "AND settlement_network_id IS NOT NULL AND settlement_asset_token_id IS NOT NULL) "
            "OR (journal_type <> 'settlement' AND settlement_network_id IS NULL "
            "AND settlement_asset_token_id IS NULL)",
            name="ck_financial_journal_settlement_identity",
        ),
        CheckConstraint(
            "(journal_type IN ('treasury_payout_source', 'treasury_payout_dest', "
            "'treasury_payout_asset', 'treasury_network_fee') "
            "AND treasury_payout_execution_id IS NOT NULL "
            "AND treasury_payout_leg IS NOT NULL "
            "AND treasury_payout_network_id IS NOT NULL "
            "AND treasury_payout_asset_token_id IS NOT NULL "
            "AND ((journal_type IN ('treasury_payout_source', "
            "'treasury_payout_dest') AND treasury_payout_bridge_rate = 1) OR "
            "(journal_type IN ('treasury_payout_asset', "
            "'treasury_network_fee') AND treasury_payout_bridge_rate IS NULL))) OR "
            "(journal_type NOT IN ('treasury_payout_source', 'treasury_payout_dest', "
            "'treasury_payout_asset', 'treasury_network_fee') "
            "AND treasury_payout_execution_id IS NULL "
            "AND treasury_payout_leg IS NULL "
            "AND treasury_payout_network_id IS NULL "
            "AND treasury_payout_asset_token_id IS NULL "
            "AND treasury_payout_bridge_rate IS NULL)",
            name="ck_financial_journal_treasury_payout_identity",
        ),
        CheckConstraint(
            "(journal_type = 'treasury_liquidity_funding' "
            "AND treasury_liquidity_event_id IS NOT NULL) OR "
            "(journal_type <> 'treasury_liquidity_funding' "
            "AND treasury_liquidity_event_id IS NULL)",
            name="ck_financial_journal_treasury_liquidity_event",
        ),
        ForeignKeyConstraint(
            ["operation_id"],
            ["financial_operations.id"],
            name="fk_financial_journals_operation_id",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["settlement_id"],
            ["treasury_settlements.id"],
            name="fk_financial_journals_settlement_id",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["treasury_payout_execution_id"],
            ["treasury_tron_payout_executions.id"],
            name="fk_financial_journal_treasury_payout_execution",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["treasury_payout_asset_token_id", "treasury_payout_network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_financial_journal_treasury_payout_asset",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["treasury_liquidity_event_id"],
            ["treasury_liquidity_events.id"],
            name="fk_financial_journal_treasury_liquidity_event",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["settlement_id", "settlement_network_id", "settlement_asset_token_id"],
            [
                "treasury_settlements.id",
                "treasury_settlements.network_id",
                "treasury_settlements.asset_token_id",
            ],
            name="fk_financial_journal_settlement_asset",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["reversal_of_id"],
            ["financial_journals.id"],
            name="fk_financial_journal_reversal",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    operation_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    settlement_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    deposit_observation_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    deposit_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    settlement_network_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    settlement_asset_token_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    treasury_payout_execution_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        nullable=True,
    )
    treasury_payout_leg: Mapped[str | None] = mapped_column(String(16), nullable=True)
    treasury_payout_network_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    treasury_payout_asset_token_id: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    treasury_liquidity_event_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        nullable=True,
    )
    treasury_payout_bridge_rate: Mapped[Decimal | None] = mapped_column(
        Numeric(18, 9),
        nullable=True,
    )
    journal_type: Mapped[str] = mapped_column(String(32), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(
        String(8),
        default="draft",
        server_default=text("'draft'"),
        nullable=False,
    )
    reversal_of_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class FinancialPosting(Base):
    __tablename__ = "financial_postings"
    __table_args__ = (
        CheckConstraint("side IN ('debit', 'credit')", name="ck_financial_posting_side"),
        CheckConstraint("amount > 0", name="ck_financial_posting_amount"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    journal_id: Mapped[UUID] = mapped_column(
        ForeignKey("financial_journals.id", ondelete="RESTRICT"),
        nullable=False,
    )
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("financial_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    side: Mapped[str] = mapped_column(String(6), nullable=False)
    amount: Mapped[object] = mapped_column(Numeric(36, 18), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class FeeAssessment(Base):
    __tablename__ = "fee_assessments"
    __table_args__ = (
        CheckConstraint(
            "status IN ('reserved', 'accrued', 'released', 'reversed', 'reconciled')",
            name="ck_fee_assessment_status",
        ),
        CheckConstraint(
            "fee_amount > 0 AND fee_usd_amount > 0",
            name="ck_fee_assessment_amount",
        ),
        ForeignKeyConstraint(
            ["fee_token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_fee_assessment_asset_network",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("operation_id", name="uq_fee_assessment_operation"),
        Index("ix_fee_assessments_status_created", "status", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    operation_id: Mapped[UUID] = mapped_column(
        ForeignKey("financial_operations.id", ondelete="RESTRICT"),
        nullable=False,
    )
    network_id: Mapped[int] = mapped_column(
        ForeignKey(
            "supported_networks.id",
            name="fk_fee_assessments_network_id_supported_networks",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    fee_token_id: Mapped[int] = mapped_column(Integer, nullable=False)
    fee_amount: Mapped[object] = mapped_column(Numeric(36, 18), nullable=False)
    fee_usd_amount: Mapped[object] = mapped_column(Numeric(36, 18), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        default="reserved",
        server_default=text("'reserved'"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class FeeRule(Base, TimestampMixin):
    __tablename__ = "fee_rules"
    __table_args__ = (
        Index("ix_fee_rules_network_id", "network_id"),
        Index("ix_fee_rules_asset_token_id", "asset_token_id"),
        CheckConstraint(
            "transaction_type IN ('withdrawal', 'ledger_transfer')",
            name="ck_fee_rule_transaction_type",
        ),
        CheckConstraint(
            "percentage_rate >= 0 AND percentage_rate <= 2",
            name="ck_fee_rule_percentage_limit",
        ),
        CheckConstraint(
            "fixed_service_fee_usd >= 0 AND fixed_service_fee_usd <= 25 "
            "AND minimum_service_fee_usd >= 0 "
            "AND minimum_service_fee_usd <= 25 "
            "AND maximum_service_fee_usd >= 0 "
            "AND maximum_service_fee_usd <= 25 "
            "AND fixed_service_fee_usd <= maximum_service_fee_usd "
            "AND minimum_service_fee_usd <= maximum_service_fee_usd",
            name="ck_fee_rule_usd_limits",
        ),
        CheckConstraint("version >= 1", name="ck_fee_rule_version"),
        ForeignKeyConstraint(
            ["asset_token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_fee_rule_asset_network",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "network_id",
            "asset_token_id",
            "transaction_type",
            name="uq_fee_rule_route",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    network_id: Mapped[int] = mapped_column(Integer, nullable=False)
    asset_token_id: Mapped[int] = mapped_column(Integer, nullable=False)
    transaction_type: Mapped[str] = mapped_column(String(24), nullable=False)
    percentage_rate: Mapped[object] = mapped_column(
        Numeric(12, 6), nullable=False, default=0, server_default=text("0")
    )
    fixed_service_fee_usd: Mapped[object] = mapped_column(
        Numeric(36, 18), nullable=False, default=0, server_default=text("0")
    )
    minimum_service_fee_usd: Mapped[object] = mapped_column(
        Numeric(36, 18), nullable=False, default=0, server_default=text("0")
    )
    maximum_service_fee_usd: Mapped[object] = mapped_column(
        Numeric(36, 18), nullable=False
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    updated_by: Mapped[int] = mapped_column(BigInteger, nullable=False)


class FeeRuleAuditEvent(Base):
    __tablename__ = "fee_rule_audit_events"
    __table_args__ = (
        CheckConstraint(
            "action IN ('created', 'updated', 'deactivated')",
            name="ck_fee_rule_audit_action",
        ),
        CheckConstraint(
            "reason IS NULL OR length(reason) <= 500",
            name="ck_fee_rule_audit_reason_length",
        ),
        ForeignKeyConstraint(
            ["fee_rule_id"],
            ["fee_rules.id"],
            name="fk_fee_rule_audit_rule",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["asset_token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_fee_rule_audit_asset_network",
            ondelete="RESTRICT",
        ),
        Index("ix_fee_rule_audit_created_at", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    fee_rule_id: Mapped[int] = mapped_column(Integer, nullable=False)
    network_id: Mapped[int] = mapped_column(Integer, nullable=False)
    asset_token_id: Mapped[int] = mapped_column(Integer, nullable=False)
    transaction_type: Mapped[str] = mapped_column(String(24), nullable=False)
    admin_telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    old_configuration: Mapped[dict[str, object] | None] = mapped_column(
        JSON, nullable=True
    )
    new_configuration: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class BingxPayoutDestinationVersion(Base):
    __tablename__ = "bingx_payout_destination_versions"
    __table_args__ = (
        CheckConstraint("exchange = 'bingx'", name="ck_bingx_payout_destination_exchange"),
        CheckConstraint(
            "version_number > 0",
            name="ck_bingx_payout_destination_version",
        ),
        CheckConstraint(
            "length(trim(destination_address)) > 0",
            name="ck_bingx_payout_destination_address",
        ),
        CheckConstraint(
            "address_fingerprint ~ '^[0-9a-f]{64}$'",
            name="ck_bingx_payout_destination_address_fingerprint",
        ),
        CheckConstraint(
            "verification_evidence_hash ~ '^[0-9a-f]{64}$'",
            name="ck_bingx_payout_destination_evidence",
        ),
        CheckConstraint(
            "status IN ('pending_approval', 'active', 'suspended', 'retired', 'unverified')",
            name="ck_bingx_payout_destination_status",
        ),
        CheckConstraint(
            "(status = 'retired' AND retired_at IS NOT NULL AND retired_by IS NOT NULL "
            "AND length(trim(retirement_reason)) > 0) OR "
            "(status <> 'retired' AND retired_at IS NULL AND retired_by IS NULL "
            "AND retirement_reason IS NULL)",
            name="ck_bingx_payout_destination_retirement",
        ),
        UniqueConstraint(
            "exchange",
            "network_id",
            "asset_token_id",
            "version_number",
            name="uq_bingx_payout_destination_version",
        ),
        ForeignKeyConstraint(
            ["asset_token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_bingx_payout_destination_asset_network",
            ondelete="RESTRICT",
        ),
        Index(
            "uq_bingx_payout_destination_one_active",
            "exchange",
            "network_id",
            "asset_token_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
        Index(
            "uq_bingx_payout_destination_one_pending",
            "exchange",
            "network_id",
            "asset_token_id",
            unique=True,
            postgresql_where=text("status = 'pending_approval'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    exchange: Mapped[str] = mapped_column(
        String(16),
        default="bingx",
        server_default=text("'bingx'"),
        nullable=False,
    )
    network_id: Mapped[int] = mapped_column(
        ForeignKey("supported_networks.id", ondelete="RESTRICT"),
        nullable=False,
    )
    asset_token_id: Mapped[int] = mapped_column(Integer, nullable=False)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    destination_address: Mapped[str] = mapped_column(String(128), nullable=False)
    address_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    verification_evidence_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    verified_by: Mapped[str] = mapped_column(String(128), nullable=False)
    verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    proposed_by_telegram_id: Mapped[int | None] = mapped_column(
        BigInteger,
        nullable=True,
    )
    proposed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(
        String(16),
        default="pending_approval",
        server_default=text("'pending_approval'"),
        nullable=False,
    )
    registration_idempotency_key: Mapped[str] = mapped_column(
        String(128), unique=True, nullable=False
    )
    retired_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    retired_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    retirement_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class BingxPayoutDestinationAuditEvent(Base):
    __tablename__ = "bingx_payout_destination_audit_events"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ('activated', 'retired', 'proposed', 'approval_granted', "
            "'approval_revoked', 'disputed', 'suspended')",
            name="ck_bingx_payout_destination_audit_type",
        ),
        CheckConstraint(
            "evidence_hash ~ '^[0-9a-f]{64}$'",
            name="ck_bingx_payout_destination_audit_evidence",
        ),
        ForeignKeyConstraint(
            ["destination_version_id"],
            ["bingx_payout_destination_versions.id"],
            name="fk_bingx_payout_destination_audit_version",
            ondelete="RESTRICT",
        ),
    )

    idempotency_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    destination_version_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), nullable=False
    )
    event_type: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_identity: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class BingxPayoutDestinationApproval(Base):
    __tablename__ = "bingx_payout_destination_approvals"
    __table_args__ = (
        CheckConstraint(
            "address_fingerprint ~ '^[0-9a-f]{64}$'",
            name="ck_bingx_destination_approval_fingerprint",
        ),
        CheckConstraint(
            "approver_telegram_id > 0",
            name="ck_bingx_destination_approval_actor",
        ),
        CheckConstraint(
            "approval_role IN ('proposer', 'reviewer')",
            name="ck_bingx_destination_approval_role",
        ),
        CheckConstraint(
            "confirmed_asset = 'USDT' "
            "AND confirmed_network IN ('tron_shasta', 'tron_mainnet')",
            name="ck_bingx_destination_approval_asset_network",
        ),
        CheckConstraint(
            "evidence_source = 'bingx_official_ui'",
            name="ck_bingx_destination_approval_evidence_source",
        ),
        CheckConstraint(
            "length(trim(evidence_reference)) > 0 AND length(trim(reason)) > 0",
            name="ck_bingx_destination_approval_evidence_reason",
        ),
        CheckConstraint(
            "evidence_hash IS NULL OR evidence_hash ~ '^[0-9a-f]{64}$'",
            name="ck_bingx_destination_approval_evidence_hash",
        ),
        CheckConstraint(
            "expires_at > approved_at "
            "AND expires_at <= approved_at + interval '24 hours'",
            name="ck_bingx_destination_approval_expiry",
        ),
        ForeignKeyConstraint(
            ["destination_version_id"],
            ["bingx_payout_destination_versions.id"],
            name="fk_bingx_destination_approval_version",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "destination_version_id",
            "approver_telegram_id",
            name="uq_bingx_destination_approval_actor",
        ),
        UniqueConstraint(
            "destination_version_id",
            "approval_role",
            name="uq_bingx_destination_approval_role",
        ),
        UniqueConstraint(
            "destination_version_id",
            "address_fingerprint",
            "approval_role",
            name="uq_bingx_destination_approval_fingerprint_role",
        ),
        UniqueConstraint(
            "idempotency_key",
            name="uq_bingx_destination_approval_idempotency",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    destination_version_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    address_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    approver_telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    approval_role: Mapped[str] = mapped_column(String(16), nullable=False)
    confirmed_asset: Mapped[str] = mapped_column(String(16), nullable=False)
    confirmed_network: Mapped[str] = mapped_column(String(32), nullable=False)
    evidence_source: Mapped[str] = mapped_column(String(32), nullable=False)
    evidence_reference: Mapped[str] = mapped_column(String(512), nullable=False)
    evidence_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    approved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class BingxPayoutDestinationApprovalEvent(Base):
    __tablename__ = "bingx_payout_destination_approval_events"
    __table_args__ = (
        CheckConstraint(
            "actor_telegram_id > 0",
            name="ck_bingx_destination_approval_event_actor",
        ),
        CheckConstraint(
            "event_type IN ('revoked', 'disputed')",
            name="ck_bingx_destination_approval_event_type",
        ),
        CheckConstraint(
            "length(trim(reason)) > 0",
            name="ck_bingx_destination_approval_event_reason",
        ),
        ForeignKeyConstraint(
            ["approval_id"],
            ["bingx_payout_destination_approvals.id"],
            name="fk_bingx_destination_approval_event_approval",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["destination_version_id"],
            ["bingx_payout_destination_versions.id"],
            name="fk_bingx_destination_approval_event_version",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "approval_id",
            "event_type",
            name="uq_bingx_destination_approval_event",
        ),
    )

    idempotency_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    approval_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    destination_version_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    actor_telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    event_type: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class FeePayout(Base):
    __tablename__ = "fee_payouts"
    __table_args__ = (
        CheckConstraint(
            "amount_base_units = 20000000",
            name="ck_fee_payout_exact_usdt_amount",
        ),
        CheckConstraint(
            "fee_policy_version = 'stage2.5.2-usdt20-min40usdt-v2'",
            name="ck_fee_payout_policy_version",
        ),
        CheckConstraint(
            "intent_fingerprint IS NULL OR intent_fingerprint ~ '^[0-9a-f]{64}$'",
            name="ck_fee_payout_intent_fingerprint",
        ),
        CheckConstraint(
            "status IN ('queued', 'cancelled')",
            name="ck_fee_payout_status",
        ),
        CheckConstraint(
            "(status = 'queued' AND cancelled_at IS NULL AND cancelled_by IS NULL "
            "AND cancellation_reason IS NULL AND cancellation_idempotency_key IS NULL) "
            "OR (status = 'cancelled' AND cancelled_at IS NOT NULL "
            "AND cancelled_by IS NOT NULL AND length(trim(cancellation_reason)) > 0 "
            "AND length(trim(cancellation_idempotency_key)) > 0)",
            name="ck_fee_payout_cancellation",
        ),
        UniqueConstraint("fee_assessment_id", name="uq_fee_payout_assessment"),
        UniqueConstraint("idempotency_key", name="uq_fee_payout_idempotency"),
        ForeignKeyConstraint(
            ["fee_assessment_id"],
            ["fee_assessments.id"],
            name="fk_fee_payout_assessment",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["destination_version_id"],
            ["bingx_payout_destination_versions.id"],
            name="fk_fee_payout_destination_version",
            ondelete="RESTRICT",
        ),
        Index("ix_fee_payout_status_created", "status", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    fee_assessment_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    destination_version_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), nullable=False
    )
    amount_base_units: Mapped[object] = mapped_column(Numeric(78, 0), nullable=False)
    fee_policy_version: Mapped[str] = mapped_column(String(32), nullable=False)
    intent_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        default="queued",
        server_default=text("'queued'"),
        nullable=False,
    )
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    cancellation_idempotency_key: Mapped[str | None] = mapped_column(
        String(128), nullable=True
    )
    cancellation_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    cancelled_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class FeePayoutAuditEvent(Base):
    __tablename__ = "fee_payout_audit_events"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ('queued', 'cancelled')",
            name="ck_fee_payout_audit_type",
        ),
        ForeignKeyConstraint(
            ["payout_id"],
            ["fee_payouts.id"],
            name="fk_fee_payout_audit_payout",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "payout_id",
            "event_type",
            name="uq_fee_payout_audit_transition",
        ),
    )

    idempotency_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    payout_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    event_type: Mapped[str] = mapped_column(String(16), nullable=False)
    previous_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    new_status: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_identity: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class FeePayoutOutbox(Base):
    __tablename__ = "fee_payout_outbox"
    __table_args__ = (
        CheckConstraint(
            "event_type = 'fee_payout_queued'",
            name="ck_fee_payout_outbox_event",
        ),
        CheckConstraint(
            "status IN ('blocked', 'pending', 'processing', 'completed', "
            "'cancelled', 'failed')",
            name="ck_fee_payout_outbox_status",
        ),
        CheckConstraint("attempt_count >= 0", name="ck_fee_payout_outbox_attempts"),
        CheckConstraint(
            "(status IN ('pending', 'processing', 'completed', 'failed') "
            "AND release_evidence_hash IS NOT NULL "
            "AND release_evidence_hash ~ '^[0-9a-f]{64}$') OR "
            "(status IN ('blocked', 'cancelled') "
            "AND release_evidence_hash IS NULL)",
            name="ck_fee_payout_outbox_release_evidence",
        ),
        CheckConstraint(
            "(status = 'blocked' AND block_reason IS NOT NULL "
            "AND lease_owner IS NULL AND lease_expires_at IS NULL "
            "AND completed_at IS NULL) OR "
            "(status = 'pending' AND block_reason IS NULL "
            "AND lease_owner IS NULL AND lease_expires_at IS NULL "
            "AND completed_at IS NULL) OR "
            "(status = 'processing' AND block_reason IS NULL "
            "AND lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL "
            "AND completed_at IS NULL) OR "
            "(status = 'completed' AND block_reason IS NULL "
            "AND lease_owner IS NULL AND lease_expires_at IS NULL "
            "AND completed_at IS NOT NULL) OR "
            "(status = 'cancelled' AND lease_owner IS NULL "
            "AND lease_expires_at IS NULL AND completed_at IS NULL) OR "
            "(status = 'failed' AND block_reason IS NOT NULL "
            "AND lease_owner IS NULL AND lease_expires_at IS NULL "
            "AND completed_at IS NULL)",
            name="ck_fee_payout_outbox_state",
        ),
        UniqueConstraint("idempotency_key", name="uq_fee_payout_outbox_idempotency"),
        ForeignKeyConstraint(
            ["payout_id"],
            ["fee_payouts.id"],
            name="fk_fee_payout_outbox_payout",
            ondelete="RESTRICT",
        ),
        Index("ix_fee_payout_outbox_status_created", "status", "created_at"),
    )

    payout_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    event_type: Mapped[str] = mapped_column(
        String(32),
        default="fee_payout_queued",
        server_default=text("'fee_payout_queued'"),
        nullable=False,
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        default="blocked",
        server_default=text("'blocked'"),
        nullable=False,
    )
    block_reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    release_evidence_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attempt_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class TreasuryTronPayoutExecution(Base):
    __tablename__ = "treasury_tron_payout_executions"
    __table_args__ = (
        CheckConstraint(
            "status IN ('awaiting_approval', 'approved', 'blocked', "
            "'cancelled', 'expired', 'rejected', 'destination_validating', "
            "'signing', 'signed', 'submitted', 'uncertain', 'chain_confirmed', "
            "'exchange_pending', 'exchange_chain_confirmed', 'failed', "
            "'manual_review')",
            name="ck_treasury_tron_payout_execution_status",
        ),
        CheckConstraint(
            "source_fingerprint ~ '^[0-9a-f]{64}$'",
            name="ck_treasury_tron_payout_source_fingerprint",
        ),
        CheckConstraint(
            "unsigned_transaction_hash IS NULL OR "
            "unsigned_transaction_hash ~ '^[0-9a-f]{64}$'",
            name="ck_treasury_tron_payout_unsigned_hash",
        ),
        CheckConstraint(
            "transaction_id IS NULL OR transaction_id ~ '^[0-9a-f]{64}$'",
            name="ck_treasury_tron_payout_transaction_id",
        ),
        CheckConstraint(
            "signed_transaction_hash IS NULL OR "
            "signed_transaction_hash ~ '^[0-9a-f]{64}$'",
            name="ck_treasury_tron_payout_signed_hash",
        ),
        CheckConstraint(
            "(encrypted_signed_transaction IS NULL) = "
            "(signed_transaction_hash IS NULL)",
            name="ck_treasury_tron_payout_signed_ciphertext_pair",
        ),
        CheckConstraint(
            "signing_request_fingerprint IS NULL OR "
            "signing_request_fingerprint ~ '^[0-9a-f]{64}$'",
            name="ck_treasury_tron_payout_signing_fingerprint",
        ),
        CheckConstraint(
            "infrastructure_config_fingerprint IS NULL OR "
            "infrastructure_config_fingerprint ~ '^[0-9a-f]{64}$'",
            name="ck_treasury_tron_payout_infrastructure_fingerprint",
        ),
        CheckConstraint(
            "treasury_sender_address IS NULL OR "
            "length(trim(treasury_sender_address)) > 0",
            name="ck_treasury_tron_payout_sender_address",
        ),
        CheckConstraint(
            "(signed_transaction_hash IS NULL AND signer_id IS NULL "
            "AND signing_request_fingerprint IS NULL) OR "
            "(signed_transaction_hash IS NOT NULL AND signer_id IS NOT NULL "
            "AND treasury_sender_address IS NOT NULL "
            "AND signing_request_fingerprint IS NOT NULL)",
            name="ck_treasury_tron_payout_signed_identity",
        ),
        CheckConstraint(
            "broadcast_attempt_count IN (0, 1)",
            name="ck_treasury_tron_payout_broadcast_once",
        ),
        CheckConstraint(
            "(broadcast_attempt_count = 0 AND broadcast_status IS NULL "
            "AND broadcast_request_hash IS NULL AND broadcast_response_hash IS NULL "
            "AND broadcast_started_at IS NULL AND broadcast_finished_at IS NULL) "
            "OR (broadcast_attempt_count = 1 AND broadcast_status IN "
            "('started', 'accepted', 'rejected', 'uncertain') "
            "AND broadcast_request_hash ~ '^[0-9a-f]{64}$' "
            "AND broadcast_started_at IS NOT NULL "
            "AND ((broadcast_status = 'started' AND broadcast_finished_at IS NULL) "
            "OR (broadcast_status <> 'started' AND broadcast_finished_at IS NOT NULL)))",
            name="ck_treasury_tron_payout_broadcast_state",
        ),
        CheckConstraint(
            "broadcast_response_hash IS NULL OR "
            "broadcast_response_hash ~ '^[0-9a-f]{64}$'",
            name="ck_treasury_tron_payout_broadcast_response_hash",
        ),
        CheckConstraint(
            "bingx_status_code IS NULL OR bingx_status_code >= 0",
            name="ck_treasury_tron_payout_bingx_status",
        ),
        CheckConstraint(
            "status NOT IN ('signed', 'submitted', 'chain_confirmed', "
            "'exchange_pending', 'exchange_chain_confirmed') OR "
            "(transaction_id IS NOT NULL AND unsigned_transaction_hash IS NOT NULL "
            "AND signed_transaction_hash IS NOT NULL "
            "AND treasury_sender_address IS NOT NULL "
            "AND encrypted_signed_transaction IS NOT NULL)",
            name="ck_treasury_tron_payout_execution_identity",
        ),
        CheckConstraint(
            "status <> 'chain_confirmed' OR chain_confirmed_at IS NOT NULL",
            name="ck_treasury_tron_payout_chain_confirmation_time",
        ),
        UniqueConstraint(
            "fee_payout_id",
            name="treasury_tron_payout_executions_fee_payout_id_key",
        ),
        UniqueConstraint(
            "treasury_intent_id",
            name="treasury_tron_payout_executions_treasury_intent_id_key",
        ),
        Index(
            "uq_treasury_tron_payout_txid",
            "transaction_id",
            unique=True,
            postgresql_where=text("transaction_id IS NOT NULL"),
        ),
        Index(
            "ix_treasury_tron_payout_exchange_reconcile",
            "status",
            "bingx_last_checked_at",
            postgresql_where=text(
                "status IN ('chain_confirmed', 'exchange_pending')"
            ),
        ),
        ForeignKeyConstraint(
            ["fee_payout_id"],
            ["fee_payouts.id"],
            name="fk_treasury_tron_payout_fee_payout",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["treasury_intent_id"],
            ["treasury_settlement_intents.id"],
            name="fk_treasury_tron_payout_treasury_intent",
            ondelete="RESTRICT",
        ),
        Index(
            "ix_treasury_tron_payout_execution_status_updated",
            "status",
            "updated_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    fee_payout_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    treasury_intent_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    source_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    treasury_sender_address: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(
        String(24),
        default="awaiting_approval",
        server_default=text("'awaiting_approval'"),
        nullable=False,
    )
    resource_estimate: Mapped[dict[str, object] | None] = mapped_column(
        JSON,
        nullable=True,
    )
    unsigned_transaction_hash: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
    )
    transaction_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    signed_transaction_hash: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
    )
    signing_request_fingerprint: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
    )
    infrastructure_config_fingerprint: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
    )
    signer_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    encrypted_signed_transaction: Mapped[str | None] = mapped_column(Text, nullable=True)
    broadcast_attempt_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    broadcast_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    broadcast_request_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    broadcast_response_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    broadcast_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    broadcast_finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    chain_confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    bingx_status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bingx_last_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class TreasuryCrossNetworkClearing(Base):
    __tablename__ = "treasury_cross_network_clearings"
    __table_args__ = (
        CheckConstraint(
            "reconciliation_status IN ('PENDING', 'BACKED', 'PAYOUT_PENDING', "
            "'SETTLED', 'REVERSED', 'DISPUTED', 'MANUAL_REVIEW')",
            name="ck_treasury_cross_network_clearing_status",
        ),
        CheckConstraint(
            "source_amount_base_units > 0 AND destination_amount_base_units > 0",
            name="ck_treasury_cross_network_clearing_amount",
        ),
        CheckConstraint(
            "evidence_fingerprint ~ '^[0-9a-f]{64}$'",
            name="ck_treasury_cross_network_clearing_fingerprint",
        ),
        CheckConstraint(
            "last_evidence_hash IS NULL OR last_evidence_hash ~ '^[0-9a-f]{64}$'",
            name="ck_treasury_cross_network_clearing_evidence",
        ),
        CheckConstraint(
            "backing_evidence_hash IS NULL OR backing_evidence_hash ~ '^[0-9a-f]{64}$'",
            name="ck_treasury_cross_network_clearing_backing_evidence",
        ),
        CheckConstraint(
            "(backing_position_id IS NULL AND backing_reservation_id IS NULL "
            "AND backing_evidence_hash IS NULL) OR "
            "(backing_position_id IS NOT NULL AND backing_reservation_id IS NOT NULL "
            "AND backing_evidence_hash IS NOT NULL)",
            name="ck_treasury_cross_network_clearing_backing_pair",
        ),
        CheckConstraint(
            "(network_fee_reservation_id IS NULL AND network_fee_evidence_hash IS NULL) "
            "OR (network_fee_reservation_id IS NOT NULL "
            "AND network_fee_evidence_hash IS NOT NULL)",
            name="ck_treasury_cross_network_clearing_network_fee_pair",
        ),
        ForeignKeyConstraint(
            ["source_asset_token_id", "source_network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_treasury_cross_network_clearing_source_asset",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["destination_asset_token_id", "destination_network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_treasury_cross_network_clearing_destination_asset",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            [
                "source_receivable_account_id",
                "source_network_id",
                "source_asset_token_id",
            ],
            [
                "financial_accounts.id",
                "financial_accounts.network_id",
                "financial_accounts.asset_token_id",
            ],
            name="fk_treasury_cross_network_clearing_source_receivable",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            [
                "source_fee_payable_account_id",
                "source_network_id",
                "source_asset_token_id",
            ],
            [
                "financial_accounts.id",
                "financial_accounts.network_id",
                "financial_accounts.asset_token_id",
            ],
            name="fk_treasury_cross_network_clearing_source_fee_payable",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            [
                "destination_clearing_account_id",
                "destination_network_id",
                "destination_asset_token_id",
            ],
            [
                "financial_accounts.id",
                "financial_accounts.network_id",
                "financial_accounts.asset_token_id",
            ],
            name="fk_treasury_cross_network_clearing_destination_account",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            [
                "destination_payable_account_id",
                "destination_network_id",
                "destination_asset_token_id",
            ],
            [
                "financial_accounts.id",
                "financial_accounts.network_id",
                "financial_accounts.asset_token_id",
            ],
            name="fk_treasury_cross_network_clearing_destination_payable",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["source_fee_assessment_id"],
            ["fee_assessments.id"],
            name="fk_treasury_cross_network_clearing_assessment",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["source_accrual_journal_id"],
            ["financial_journals.id"],
            name="fk_treasury_cross_network_clearing_accrual",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["destination_payout_id"],
            ["fee_payouts.id"],
            name="fk_treasury_cross_network_clearing_payout",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["destination_intent_id"],
            ["treasury_settlement_intents.id"],
            name="fk_treasury_cross_network_clearing_intent",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["destination_execution_id"],
            ["treasury_tron_payout_executions.id"],
            name="fk_treasury_cross_network_clearing_execution",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["backing_position_id"],
            ["treasury_liquidity_positions.id"],
            name="fk_treasury_cross_network_clearing_position",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["backing_reservation_id"],
            ["treasury_liquidity_reservations.id"],
            name="fk_treasury_cross_network_clearing_reservation",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["network_fee_reservation_id"],
            ["treasury_trx_fee_reservations.id"],
            name="fk_treasury_cross_network_clearing_network_fee_reservation",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "source_fee_assessment_id",
            name="uq_treasury_cross_network_clearing_assessment",
        ),
        UniqueConstraint(
            "destination_payout_id",
            name="uq_treasury_cross_network_clearing_payout",
        ),
        UniqueConstraint(
            "destination_execution_id",
            name="uq_treasury_cross_network_clearing_execution",
        ),
        UniqueConstraint(
            "backing_reservation_id",
            name="uq_treasury_cross_network_clearing_backing_reservation",
        ),
        UniqueConstraint(
            "network_fee_reservation_id",
            name="uq_treasury_cross_network_clearing_network_fee_reservation",
        ),
        UniqueConstraint(
            "evidence_fingerprint",
            name="uq_treasury_cross_network_clearing_fingerprint",
        ),
        Index(
            "ix_treasury_cross_network_clearing_status_created",
            "reconciliation_status",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    source_fee_assessment_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    source_network_id: Mapped[int] = mapped_column(Integer, nullable=False)
    source_asset_token_id: Mapped[int] = mapped_column(Integer, nullable=False)
    source_amount_base_units: Mapped[object] = mapped_column(Numeric(78, 0), nullable=False)
    source_accrual_journal_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    source_receivable_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    source_fee_payable_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    destination_payout_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    destination_intent_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    destination_execution_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    destination_network_id: Mapped[int] = mapped_column(Integer, nullable=False)
    destination_asset_token_id: Mapped[int] = mapped_column(Integer, nullable=False)
    destination_amount_base_units: Mapped[object] = mapped_column(Numeric(78, 0), nullable=False)
    destination_clearing_account_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), nullable=False
    )
    destination_payable_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    backing_position_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    backing_reservation_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    backing_evidence_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    network_fee_reservation_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )
    network_fee_evidence_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reconciliation_status: Mapped[str] = mapped_column(
        String(24), default="PENDING", server_default=text("'PENDING'"), nullable=False
    )
    evidence_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    last_evidence_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    retry_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class TreasuryCrossNetworkClearingEvent(Base):
    __tablename__ = "treasury_cross_network_clearing_events"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ('created', 'backing_verified', 'payout_pending', "
            "'settled', 'reversed', 'disputed', 'manual_review', "
            "'reconciliation_failed')",
            name="ck_treasury_cross_network_clearing_event_type",
        ),
        CheckConstraint(
            "from_status IS NULL OR from_status IN ('PENDING', 'BACKED', "
            "'PAYOUT_PENDING', 'SETTLED', 'REVERSED', 'DISPUTED', 'MANUAL_REVIEW')",
            name="ck_treasury_cross_network_clearing_event_from_status",
        ),
        CheckConstraint(
            "to_status IN ('PENDING', 'BACKED', 'PAYOUT_PENDING', "
            "'SETTLED', 'REVERSED', 'DISPUTED', 'MANUAL_REVIEW')",
            name="ck_treasury_cross_network_clearing_event_to_status",
        ),
        CheckConstraint(
            "evidence_hash ~ '^[0-9a-f]{64}$'",
            name="ck_treasury_cross_network_clearing_event_evidence",
        ),
        ForeignKeyConstraint(
            ["clearing_id"],
            ["treasury_cross_network_clearings.id"],
            name="fk_treasury_cross_network_clearing_event",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "clearing_id",
            "idempotency_key",
            name="uq_treasury_cross_network_clearing_event_idempotency",
        ),
        Index(
            "ix_treasury_cross_network_clearing_events_created",
            "clearing_id",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    clearing_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    from_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    to_status: Mapped[str] = mapped_column(String(24), nullable=False)
    event_type: Mapped[str] = mapped_column(String(24), nullable=False)
    actor_identity: Mapped[str] = mapped_column(String(128), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    evidence_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    details: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class TreasuryTronPayoutAuditEvent(Base):
    __tablename__ = "treasury_tron_payout_audit_events"
    __table_args__ = (
        CheckConstraint(
            "from_state IS NULL OR from_state IN "
            "('awaiting_approval', 'approved', 'blocked', 'cancelled', "
            "'expired', 'rejected', 'destination_validating', 'signing', "
            "'signed', 'submitted', 'uncertain', 'chain_confirmed', "
            "'exchange_pending', 'exchange_chain_confirmed', 'failed', "
            "'manual_review')",
            name="ck_treasury_tron_payout_audit_from_state",
        ),
        CheckConstraint(
            "to_state IN ('awaiting_approval', 'approved', 'blocked', "
            "'cancelled', 'expired', 'rejected', 'destination_validating', "
            "'signing', 'signed', 'submitted', 'uncertain', 'chain_confirmed', "
            "'exchange_pending', 'exchange_chain_confirmed', 'failed', "
            "'manual_review')",
            name="ck_treasury_tron_payout_audit_to_state",
        ),
        CheckConstraint(
            "event_type IN ('source_registered', 'approval_satisfied', "
            "'approval_revoked', 'approval_expired', 'approval_rejected', "
            "'source_cancelled', 'execution_blocked', "
            "'destination_validation_started', 'destination_validated', "
            "'signing_started', 'signed', 'signing_uncertain', "
            "'broadcast_started', 'broadcast_accepted', 'broadcast_uncertain', "
            "'chain_confirmed', 'exchange_pending', "
            "'exchange_chain_confirmed', 'execution_failed', 'manual_review')",
            name="ck_treasury_tron_payout_audit_type",
        ),
        CheckConstraint(
            "evidence_hash ~ '^[0-9a-f]{64}$'",
            name="ck_treasury_tron_payout_audit_evidence",
        ),
        UniqueConstraint(
            "execution_id",
            "idempotency_key",
            name="uq_treasury_tron_payout_audit_idempotency",
        ),
        ForeignKeyConstraint(
            ["execution_id"],
            ["treasury_tron_payout_executions.id"],
            name="fk_treasury_tron_payout_audit_execution",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    execution_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    from_state: Mapped[str | None] = mapped_column(String(24), nullable=True)
    to_state: Mapped[str] = mapped_column(String(24), nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_identity: Mapped[str] = mapped_column(String(128), nullable=False)
    evidence_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class TreasuryCustodyRecord(Base):
    __tablename__ = "treasury_custody_records"
    __table_args__ = (
        ForeignKeyConstraint(
            ["treasury_account_id", "network_id", "asset_token_id"],
            [
                "treasury_accounts.id",
                "treasury_accounts.network_id",
                "treasury_accounts.asset_token_id",
            ],
            name="fk_treasury_custody_account_asset",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "custody_mode IN ('external_signer', 'hsm', 'kms')",
            name="ck_treasury_custody_mode",
        ),
        CheckConstraint(
            "status IN ('pending', 'active', 'disabled', 'rotating')",
            name="ck_treasury_custody_status",
        ),
        CheckConstraint(
            "key_rotation_interval_days >= 1",
            name="ck_treasury_custody_rotation_interval",
        ),
        CheckConstraint(
            "length(trim(custody_provider)) > 0",
            name="ck_treasury_custody_provider",
        ),
        UniqueConstraint(
            "treasury_account_id",
            name="uq_treasury_custody_account",
        ),
        UniqueConstraint(
            "id",
            "treasury_account_id",
            name="uq_treasury_custody_id_account",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    treasury_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    network_id: Mapped[int] = mapped_column(Integer, nullable=False)
    asset_token_id: Mapped[int] = mapped_column(Integer, nullable=False)
    custody_mode: Mapped[str] = mapped_column(String(32), nullable=False)
    custody_provider: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        default="pending",
        server_default=text("'pending'"),
        nullable=False,
    )
    key_rotation_interval_days: Mapped[int] = mapped_column(
        Integer,
        default=90,
        server_default=text("90"),
        nullable=False,
    )
    last_rotation_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    next_rotation_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class TreasurySignerIdentity(Base):
    __tablename__ = "treasury_signer_identities"
    __table_args__ = (
        ForeignKeyConstraint(
            ["custody_record_id", "treasury_account_id"],
            [
                "treasury_custody_records.id",
                "treasury_custody_records.treasury_account_id",
            ],
            name="fk_treasury_signer_custody_account",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "status IN ('pending', 'active', 'rotated', 'disabled')",
            name="ck_treasury_signer_status",
        ),
        CheckConstraint(
            "length(trim(external_signer_id)) > 0",
            name="ck_treasury_signer_external_id",
        ),
        CheckConstraint(
            "length(trim(public_key_fingerprint)) > 0",
            name="ck_treasury_signer_fingerprint",
        ),
        UniqueConstraint(
            "custody_record_id",
            "external_signer_id",
            name="uq_treasury_signer_external_id",
        ),
        UniqueConstraint(
            "custody_record_id",
            "public_key_fingerprint",
            name="uq_treasury_signer_fingerprint",
        ),
        Index(
            "uq_treasury_signer_one_active",
            "custody_record_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    custody_record_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    treasury_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    external_signer_id: Mapped[str] = mapped_column(String(128), nullable=False)
    public_key_fingerprint: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        default="pending",
        server_default=text("'pending'"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    rotated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )


class TreasuryAddressVerification(Base):
    __tablename__ = "treasury_address_verifications"
    __table_args__ = (
        ForeignKeyConstraint(
            ["treasury_account_id", "network_id", "asset_token_id"],
            [
                "treasury_accounts.id",
                "treasury_accounts.network_id",
                "treasury_accounts.asset_token_id",
            ],
            name="fk_treasury_address_account_asset",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "status IN ('pending', 'verified', 'rejected', 'expired')",
            name="ck_treasury_address_verification_status",
        ),
        CheckConstraint(
            "length(trim(address)) > 0",
            name="ck_treasury_address_verification_address",
        ),
        CheckConstraint(
            "length(trim(public_key_fingerprint)) > 0",
            name="ck_treasury_address_verification_fingerprint",
        ),
        UniqueConstraint(
            "treasury_account_id",
            "address",
            name="uq_treasury_address_account",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    treasury_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    network_id: Mapped[int] = mapped_column(Integer, nullable=False)
    asset_token_id: Mapped[int] = mapped_column(Integer, nullable=False)
    address: Mapped[str] = mapped_column(String(128), nullable=False)
    public_key_fingerprint: Mapped[str] = mapped_column(String(128), nullable=False)
    verification_method: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        default="pending",
        server_default=text("'pending'"),
        nullable=False,
    )
    evidence_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class TreasuryApprovalPolicy(Base):
    __tablename__ = "treasury_approval_policies"
    __table_args__ = (
        ForeignKeyConstraint(
            ["treasury_account_id", "network_id", "asset_token_id"],
            [
                "treasury_accounts.id",
                "treasury_accounts.network_id",
                "treasury_accounts.asset_token_id",
            ],
            name="fk_treasury_approval_account_asset",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "status IN ('active', 'disabled')",
            name="ck_treasury_approval_status",
        ),
        CheckConstraint(
            "per_transaction_limit >= 0",
            name="ck_treasury_approval_per_limit",
        ),
        CheckConstraint(
            "daily_limit >= 0",
            name="ck_treasury_approval_daily_limit",
        ),
        CheckConstraint(
            "network_limit >= 0",
            name="ck_treasury_approval_network_limit",
        ),
        CheckConstraint(
            "asset_limit >= 0",
            name="ck_treasury_approval_asset_limit",
        ),
        UniqueConstraint(
            "treasury_account_id",
            name="uq_treasury_approval_account",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    treasury_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    network_id: Mapped[int] = mapped_column(Integer, nullable=False)
    asset_token_id: Mapped[int] = mapped_column(Integer, nullable=False)
    requires_two_approvers: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("false"),
        nullable=False,
    )
    per_transaction_limit: Mapped[object] = mapped_column(
        Numeric(36, 18),
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    daily_limit: Mapped[object] = mapped_column(
        Numeric(36, 18),
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    network_limit: Mapped[object] = mapped_column(
        Numeric(36, 18),
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    asset_limit: Mapped[object] = mapped_column(
        Numeric(36, 18),
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(
        String(16),
        default="active",
        server_default=text("'active'"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class TreasuryDestinationAllowlist(Base):
    __tablename__ = "treasury_destination_allowlist"
    __table_args__ = (
        ForeignKeyConstraint(
            ["treasury_account_id", "network_id", "asset_token_id"],
            [
                "treasury_accounts.id",
                "treasury_accounts.network_id",
                "treasury_accounts.asset_token_id",
            ],
            name="fk_treasury_allowlist_account_asset",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "status IN ('active', 'disabled')",
            name="ck_treasury_allowlist_status",
        ),
        CheckConstraint(
            "length(trim(destination_address)) > 0",
            name="ck_treasury_allowlist_address",
        ),
        UniqueConstraint(
            "treasury_account_id",
            "destination_address",
            name="uq_treasury_allowlist_address",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    treasury_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    network_id: Mapped[int] = mapped_column(Integer, nullable=False)
    asset_token_id: Mapped[int] = mapped_column(Integer, nullable=False)
    destination_address: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        default="active",
        server_default=text("'active'"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class TreasurySettlementIntent(Base):
    __tablename__ = "treasury_settlement_intents"
    __table_args__ = (
        ForeignKeyConstraint(
            ["treasury_account_id", "network_id", "asset_token_id"],
            [
                "treasury_accounts.id",
                "treasury_accounts.network_id",
                "treasury_accounts.asset_token_id",
            ],
            name="fk_treasury_intent_account_asset",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "amount_base_units > 0",
            name="ck_treasury_intent_amount",
        ),
        CheckConstraint(
            "estimated_network_fee >= 0",
            name="ck_treasury_intent_network_fee",
        ),
        CheckConstraint(
            "length(trim(intent_fingerprint)) = 64",
            name="ck_treasury_intent_fingerprint",
        ),
        CheckConstraint(
            "length(trim(destination_address)) > 0",
            name="ck_treasury_intent_destination",
        ),
        CheckConstraint(
            "status IN ('awaiting_approval', 'approved', 'rejected', 'cancelled', 'expired')",
            name="ck_treasury_intent_status",
        ),
        UniqueConstraint("idempotency_key", name="uq_treasury_intent_idempotency"),
        UniqueConstraint(
            "id",
            "treasury_account_id",
            "network_id",
            "asset_token_id",
            name="uq_treasury_intent_identity",
        ),
        Index(
            "ix_treasury_intent_status_created",
            "status",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    treasury_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    network_id: Mapped[int] = mapped_column(Integer, nullable=False)
    asset_token_id: Mapped[int] = mapped_column(Integer, nullable=False)
    destination_address: Mapped[str] = mapped_column(String(128), nullable=False)
    amount_base_units: Mapped[object] = mapped_column(Numeric(36, 0), nullable=False)
    estimated_network_fee: Mapped[object] = mapped_column(Numeric(36, 18), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    policy_version: Mapped[str] = mapped_column(String(64), nullable=False)
    intent_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    owner_identity: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(
        String(24),
        default="awaiting_approval",
        server_default=text("'awaiting_approval'"),
        nullable=False,
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class TreasurySettlementApproval(Base):
    __tablename__ = "treasury_settlement_approvals"
    __table_args__ = (
        ForeignKeyConstraint(
            [
                "intent_id",
                "treasury_account_id",
                "network_id",
                "asset_token_id",
            ],
            [
                "treasury_settlement_intents.id",
                "treasury_settlement_intents.treasury_account_id",
                "treasury_settlement_intents.network_id",
                "treasury_settlement_intents.asset_token_id",
            ],
            name="fk_treasury_approval_intent_identity",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "status IN ('granted', 'rejected', 'revoked')",
            name="ck_treasury_settlement_approval_status",
        ),
        CheckConstraint(
            "length(trim(intent_fingerprint)) = 64",
            name="ck_treasury_approval_fingerprint",
        ),
        UniqueConstraint(
            "intent_id",
            "actor_identity",
            name="uq_treasury_approval_actor",
        ),
        UniqueConstraint(
            "intent_id",
            "idempotency_key",
            name="uq_treasury_approval_intent_key",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    intent_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    treasury_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    network_id: Mapped[int] = mapped_column(Integer, nullable=False)
    asset_token_id: Mapped[int] = mapped_column(Integer, nullable=False)
    actor_identity: Mapped[str] = mapped_column(String(128), nullable=False)
    intent_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
    )
    approved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    approval_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class TreasurySettlementAuditEvent(Base):
    __tablename__ = "treasury_settlement_audit_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["intent_id"],
            ["treasury_settlement_intents.id"],
            name="fk_treasury_audit_intent",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "length(trim(event_type)) > 0",
            name="ck_treasury_audit_event_type",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    intent_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    actor_identity: Mapped[str] = mapped_column(String(128), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    event_details: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class TreasurySigningAuthorization(Base):
    __tablename__ = "treasury_signing_authorizations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["intent_id"],
            ["treasury_settlement_intents.id"],
            name="fk_treasury_signing_authorization_intent",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "length(signing_request_fingerprint) = 64",
            name="ck_treasury_signing_request_fingerprint",
        ),
        CheckConstraint(
            "length(signer_public_key_fingerprint) = 64",
            name="ck_treasury_signing_public_key_fingerprint",
        ),
        CheckConstraint(
            "length(payload_hash) = 64",
            name="ck_treasury_signing_payload_hash",
        ),
        CheckConstraint(
            "length(trim(replay_key)) > 0",
            name="ck_treasury_signing_replay_key",
        ),
        CheckConstraint(
            "status IN ('active', 'consumed', 'revoked')",
            name="ck_treasury_signing_authorization_status",
        ),
        UniqueConstraint("replay_key", name="uq_treasury_signing_replay_key"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    intent_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    signer_id: Mapped[str] = mapped_column(String(128), nullable=False)
    signer_public_key_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    signing_request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    replay_key: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        default="active",
        server_default=text("'active'"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    consumed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )


class TreasurySignatureRecord(Base):
    __tablename__ = "treasury_signature_records"
    __table_args__ = (
        ForeignKeyConstraint(
            ["intent_id"],
            ["treasury_settlement_intents.id"],
            name="fk_treasury_signature_intent",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["authorization_id"],
            ["treasury_signing_authorizations.id"],
            name="fk_treasury_signature_authorization",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "provider_type IN ('mock_evm', 'mock_solana')",
            name="ck_treasury_signature_provider",
        ),
        CheckConstraint(
            "length(trim(signature_fingerprint)) > 0",
            name="ck_treasury_signature_fingerprint",
        ),
        CheckConstraint(
            "length(trim(public_key_fingerprint)) > 0",
            name="ck_treasury_signature_public_key",
        ),
        UniqueConstraint(
            "authorization_id",
            name="uq_treasury_signature_authorization",
        ),
        UniqueConstraint(
            "intent_id",
            "signature_fingerprint",
            name="uq_treasury_signature_intent",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    intent_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    authorization_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    provider_type: Mapped[str] = mapped_column(String(32), nullable=False)
    signer_id: Mapped[str] = mapped_column(String(128), nullable=False)
    public_key_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    signature_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    signature_format: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class TreasuryAccount(Base):
    __tablename__ = "treasury_accounts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["financial_account_id", "network_id", "asset_token_id"],
            [
                "financial_accounts.id",
                "financial_accounts.network_id",
                "financial_accounts.asset_token_id",
            ],
            name="fk_treasury_account_financial_asset",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["asset_token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_treasury_account_asset_network",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "status IN ('unconfigured', 'active', 'disabled')",
            name="ck_treasury_account_status",
        ),
        CheckConstraint(
            "address IS NULL OR length(trim(address)) > 0",
            name="ck_treasury_account_address",
        ),
        CheckConstraint(
            "status <> 'active' OR address IS NOT NULL",
            name="ck_treasury_account_active_address",
        ),
        UniqueConstraint("financial_account_id", name="uq_treasury_financial_account"),
        UniqueConstraint("network_id", "asset_token_id", name="uq_treasury_network_asset"),
        UniqueConstraint(
            "id",
            "network_id",
            "asset_token_id",
            name="uq_treasury_account_id_network_asset",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    financial_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    network_id: Mapped[int] = mapped_column(
        ForeignKey(
            "supported_networks.id",
            name="fk_treasury_accounts_network_id_supported_networks",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    asset_token_id: Mapped[int] = mapped_column(Integer, nullable=False)
    address: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16),
        default="unconfigured",
        server_default=text("'unconfigured'"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class TreasuryLiquidityPosition(Base):
    __tablename__ = "treasury_liquidity_positions"
    __table_args__ = (
        CheckConstraint(
            "verified_balance_base_units >= 0",
            name="ck_treasury_liquidity_balance_nonnegative",
        ),
        CheckConstraint(
            "observed_block_number >= 0",
            name="ck_treasury_liquidity_block_nonnegative",
        ),
        CheckConstraint(
            "observed_block_id ~ '^[0-9a-f]{64}$'",
            name="ck_treasury_liquidity_block_id",
        ),
        CheckConstraint(
            "evidence_hash ~ '^[0-9a-f]{64}$'",
            name="ck_treasury_liquidity_evidence_hash",
        ),
        ForeignKeyConstraint(
            ["treasury_account_id", "network_id", "asset_token_id"],
            [
                "treasury_accounts.id",
                "treasury_accounts.network_id",
                "treasury_accounts.asset_token_id",
            ],
            name="fk_treasury_liquidity_account_asset",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "treasury_account_id",
            name="treasury_liquidity_positions_treasury_account_id_key",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    treasury_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    network_id: Mapped[int] = mapped_column(Integer, nullable=False)
    asset_token_id: Mapped[int] = mapped_column(Integer, nullable=False)
    verified_balance_base_units: Mapped[object] = mapped_column(
        Numeric(78, 0), nullable=False
    )
    observed_block_number: Mapped[int] = mapped_column(BigInteger, nullable=False)
    observed_block_id: Mapped[str] = mapped_column(String(64), nullable=False)
    evidence_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    requires_refresh: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("false"),
        nullable=False,
    )
    verified_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class TreasuryLiquidityReservation(Base):
    __tablename__ = "treasury_liquidity_reservations"
    __table_args__ = (
        CheckConstraint(
            "amount_base_units > 0",
            name="ck_treasury_liquidity_reservation_amount",
        ),
        CheckConstraint(
            "status IN ('reserved', 'settled', 'released')",
            name="ck_treasury_liquidity_reservation_status",
        ),
        ForeignKeyConstraint(
            ["treasury_account_id", "network_id", "asset_token_id"],
            [
                "treasury_accounts.id",
                "treasury_accounts.network_id",
                "treasury_accounts.asset_token_id",
            ],
            name="fk_treasury_liquidity_reservation_account_asset",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["execution_id"],
            ["treasury_tron_payout_executions.id"],
            name="fk_treasury_liquidity_reservation_execution",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "execution_id",
            name="treasury_liquidity_reservations_execution_id_key",
        ),
        Index(
            "ix_treasury_liquidity_reservations_account_status",
            "treasury_account_id",
            "status",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    execution_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    treasury_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    network_id: Mapped[int] = mapped_column(Integer, nullable=False)
    asset_token_id: Mapped[int] = mapped_column(Integer, nullable=False)
    amount_base_units: Mapped[object] = mapped_column(Numeric(78, 0), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        default="reserved",
        server_default=text("'reserved'"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    settled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    released_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class TreasuryTrxFeeReservation(Base):
    __tablename__ = "treasury_trx_fee_reservations"
    __table_args__ = (
        CheckConstraint(
            "reserved_amount_sun > 0",
            name="ck_treasury_trx_fee_reservation_amount",
        ),
        CheckConstraint(
            "status IN ('reserved', 'settled', 'released')",
            name="ck_treasury_trx_fee_reservation_status",
        ),
        CheckConstraint(
            "actual_fee_sun IS NULL OR "
            "(actual_fee_sun >= 0 AND actual_fee_sun <= reserved_amount_sun)",
            name="ck_treasury_trx_fee_reservation_actual_fee",
        ),
        CheckConstraint(
            "evidence_hash ~ '^[0-9a-f]{64}$' AND "
            "(settlement_evidence_hash IS NULL OR "
            "settlement_evidence_hash ~ '^[0-9a-f]{64}$')",
            name="ck_treasury_trx_fee_reservation_evidence",
        ),
        CheckConstraint(
            "(status = 'reserved' AND actual_fee_sun IS NULL "
            "AND settlement_evidence_hash IS NULL AND settled_at IS NULL "
            "AND released_at IS NULL) OR "
            "(status = 'settled' AND actual_fee_sun IS NOT NULL "
            "AND settlement_evidence_hash IS NOT NULL AND settled_at IS NOT NULL "
            "AND released_at IS NULL) OR "
            "(status = 'released' AND actual_fee_sun IS NULL "
            "AND settlement_evidence_hash IS NULL AND settled_at IS NULL "
            "AND released_at IS NOT NULL)",
            name="ck_treasury_trx_fee_reservation_state",
        ),
        ForeignKeyConstraint(
            ["execution_id"],
            ["treasury_tron_payout_executions.id"],
            name="fk_treasury_trx_fee_reservation_execution",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["treasury_account_id", "network_id", "asset_token_id"],
            [
                "treasury_accounts.id",
                "treasury_accounts.network_id",
                "treasury_accounts.asset_token_id",
            ],
            name="fk_treasury_trx_fee_reservation_account_asset",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["position_id"],
            ["treasury_liquidity_positions.id"],
            name="fk_treasury_trx_fee_reservation_position",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("execution_id", name="uq_treasury_trx_fee_reservation_execution"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    execution_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    treasury_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    network_id: Mapped[int] = mapped_column(Integer, nullable=False)
    asset_token_id: Mapped[int] = mapped_column(Integer, nullable=False)
    position_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    reserved_amount_sun: Mapped[int] = mapped_column(BigInteger, nullable=False)
    actual_fee_sun: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), default="reserved", server_default=text("'reserved'"), nullable=False
    )
    evidence_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    settlement_evidence_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    settled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    released_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class TreasuryLiquidityEvent(Base):
    __tablename__ = "treasury_liquidity_events"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ('balance_verified', 'prefunded', 'balance_adjustment', "
            "'reserved', 'released', 'settled', 'network_fee')",
            name="ck_treasury_liquidity_event_type",
        ),
        CheckConstraint(
            "amount_base_units IS NULL OR amount_base_units > 0",
            name="ck_treasury_liquidity_event_amount",
        ),
        CheckConstraint(
            "direction IS NULL OR direction IN ('in', 'out')",
            name="ck_treasury_liquidity_event_direction",
        ),
        CheckConstraint(
            "evidence_hash IS NULL OR evidence_hash ~ '^[0-9a-f]{64}$'",
            name="ck_treasury_liquidity_event_evidence",
        ),
        ForeignKeyConstraint(
            ["position_id"],
            ["treasury_liquidity_positions.id"],
            name="fk_treasury_liquidity_event_position",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["execution_id"],
            ["treasury_tron_payout_executions.id"],
            name="fk_treasury_liquidity_event_execution",
            ondelete="RESTRICT",
        ),
        Index(
            "ix_treasury_liquidity_events_position_created",
            "position_id",
            "created_at",
        ),
        Index(
            "uq_treasury_liquidity_balance_event_block",
            "position_id",
            "observed_block_number",
            "event_type",
            unique=True,
            postgresql_where=text(
                "observed_block_number IS NOT NULL AND event_type IN "
                "('balance_verified', 'prefunded', 'balance_adjustment')"
            ),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    position_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    execution_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    event_type: Mapped[str] = mapped_column(String(24), nullable=False)
    amount_base_units: Mapped[object | None] = mapped_column(Numeric(78, 0), nullable=True)
    direction: Mapped[str | None] = mapped_column(String(8), nullable=True)
    observed_block_number: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    observed_block_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    evidence_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class TreasurySettlement(Base):
    __tablename__ = "treasury_settlements"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'reconciled', 'exception', 'cancelled')",
            name="ck_treasury_settlement_status",
        ),
        CheckConstraint(
            "expected_amount > 0 AND expected_usd_amount >= 0",
            name="ck_treasury_settlement_expected_amount",
        ),
        CheckConstraint(
            "(status = 'reconciled' AND external_tx_hash IS NOT NULL "
            "AND length(trim(external_tx_hash)) > 0 "
            "AND reconciled_amount IS NOT NULL AND reconciled_amount = expected_amount "
            "AND reconciled_at IS NOT NULL "
            "AND evidence_network_id IS NOT NULL AND evidence_network_id = network_id "
            "AND evidence_asset_token_id IS NOT NULL "
            "AND evidence_asset_token_id = asset_token_id "
            "AND evidence_amount IS NOT NULL AND evidence_amount = expected_amount) "
            "OR (status <> 'reconciled' AND external_tx_hash IS NULL "
            "AND reconciled_amount IS NULL AND reconciled_at IS NULL "
            "AND evidence_network_id IS NULL AND evidence_asset_token_id IS NULL "
            "AND evidence_amount IS NULL)",
            name="ck_treasury_settlement_evidence",
        ),
        UniqueConstraint("idempotency_key", name="uq_treasury_settlement_idempotency"),
        UniqueConstraint(
            "id",
            "network_id",
            "asset_token_id",
            name="uq_treasury_settlement_id_network_asset",
        ),
        ForeignKeyConstraint(
            ["treasury_account_id", "network_id", "asset_token_id"],
            [
                "treasury_accounts.id",
                "treasury_accounts.network_id",
                "treasury_accounts.asset_token_id",
            ],
            name="fk_treasury_settlement_account_asset",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["network_id"],
            ["supported_networks.id"],
            name="fk_treasury_settlement_network",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["asset_token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_treasury_settlement_asset_network",
            ondelete="RESTRICT",
        ),
        Index(
            "uq_treasury_settlement_network_tx_hash",
            "network_id",
            "external_tx_hash",
            unique=True,
            postgresql_where=text(
                "status = 'reconciled' AND external_tx_hash IS NOT NULL"
            ),
        ),
        Index("ix_treasury_settlements_status_created", "status", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    treasury_account_id: Mapped[UUID] = mapped_column(
        ForeignKey(
            "treasury_accounts.id",
            name="fk_treasury_settlements_account_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    network_id: Mapped[int] = mapped_column(Integer, nullable=False)
    asset_token_id: Mapped[int] = mapped_column(Integer, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    expected_amount: Mapped[object] = mapped_column(Numeric(36, 18), nullable=False)
    expected_usd_amount: Mapped[object] = mapped_column(Numeric(36, 18), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        default="queued",
        server_default=text("'queued'"),
        nullable=False,
    )
    external_tx_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reconciled_amount: Mapped[object | None] = mapped_column(Numeric(36, 18), nullable=True)
    reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    evidence_network_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    evidence_asset_token_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    evidence_amount: Mapped[object | None] = mapped_column(Numeric(36, 18), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class EvmNonceReservation(Base):
    __tablename__ = "evm_nonce_reservations"
    __table_args__ = (
        CheckConstraint("next_nonce >= 0", name="ck_evm_nonce_reservation_next"),
        UniqueConstraint(
            "network_id",
            "sender_address",
            name="uq_evm_nonce_reservation_network_sender",
        ),
        Index("ix_evm_nonce_reservation_sender", "sender_address"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    network_id: Mapped[int] = mapped_column(
        ForeignKey("supported_networks.id", ondelete="RESTRICT"),
        nullable=False,
    )
    sender_address: Mapped[str] = mapped_column(String(64), nullable=False)
    next_nonce: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class TreasurySettlementItem(Base):
    __tablename__ = "treasury_settlement_items"
    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_treasury_settlement_item_amount"),
        UniqueConstraint("fee_assessment_id", name="uq_treasury_settlement_fee"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    settlement_id: Mapped[UUID] = mapped_column(
        ForeignKey("treasury_settlements.id", ondelete="RESTRICT"),
        nullable=False,
    )
    fee_assessment_id: Mapped[UUID] = mapped_column(
        ForeignKey("fee_assessments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    amount: Mapped[object] = mapped_column(Numeric(36, 18), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
