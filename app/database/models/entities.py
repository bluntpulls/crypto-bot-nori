from __future__ import annotations

from datetime import datetime
from enum import Enum as PyEnum

from sqlalchemy import BigInteger, Boolean, DateTime, Enum, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint, func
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
        Enum(UserStatus, name="user_status"), default=UserStatus.ACTIVE, nullable=False
    )
    last_activity: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    wallets: Mapped[list[Wallet]] = relationship(back_populates="user")


class Wallet(Base, TimestampMixin):
    __tablename__ = "wallets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    mode: Mapped[WalletMode] = mapped_column(Enum(WalletMode, name="wallet_mode"), nullable=False)
    # Encrypted private key for custodial wallets only. Never log this field.
    encrypted_private_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Separate Solana key material (base58 secret). Never log this field.
    encrypted_solana_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    label: Mapped[str] = mapped_column(String(64), default="primary", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    user: Mapped[User] = relationship(back_populates="wallets")
    addresses: Mapped[list[WalletAddress]] = relationship(back_populates="wallet")


class SupportedNetwork(Base, TimestampMixin):
    __tablename__ = "supported_networks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    chain_id: Mapped[int] = mapped_column(Integer, nullable=False)
    is_testnet: Mapped[bool] = mapped_column(Boolean, nullable=False)
    native_symbol: Mapped[str] = mapped_column(String(16), nullable=False)
    explorer_url: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    confirmations: Mapped[int] = mapped_column(Integer, default=3, nullable=False)

    tokens: Mapped[list[SupportedToken]] = relationship(back_populates="network")


class SupportedToken(Base, TimestampMixin):
    __tablename__ = "supported_tokens"
    __table_args__ = (UniqueConstraint("network_id", "symbol", name="uq_token_network_symbol"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    network_id: Mapped[int] = mapped_column(ForeignKey("supported_networks.id", ondelete="CASCADE"))
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    kind: Mapped[AssetKind] = mapped_column(Enum(AssetKind, name="asset_kind"), nullable=False)
    contract_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decimals: Mapped[int] = mapped_column(Integer, nullable=False)
    coingecko_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    network: Mapped[SupportedNetwork] = relationship(back_populates="tokens")


class WalletAddress(Base, TimestampMixin):
    __tablename__ = "wallet_addresses"
    __table_args__ = (
        UniqueConstraint("wallet_id", "network_id", name="uq_wallet_network"),
        UniqueConstraint("network_id", "address", name="uq_network_address"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    wallet_id: Mapped[int] = mapped_column(ForeignKey("wallets.id", ondelete="CASCADE"), index=True)
    network_id: Mapped[int] = mapped_column(ForeignKey("supported_networks.id"), index=True)
    address: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    last_scanned_block: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    wallet: Mapped[Wallet] = relationship(back_populates="addresses")
    network: Mapped[SupportedNetwork] = relationship()


class Transaction(Base, TimestampMixin):
    __tablename__ = "transactions"
    __table_args__ = (UniqueConstraint("network_id", "tx_hash", name="uq_network_tx_hash"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    wallet_id: Mapped[int] = mapped_column(ForeignKey("wallets.id"), index=True)
    network_id: Mapped[int] = mapped_column(ForeignKey("supported_networks.id"))
    token_id: Mapped[int | None] = mapped_column(ForeignKey("supported_tokens.id"), nullable=True)
    direction: Mapped[TxDirection] = mapped_column(Enum(TxDirection, name="tx_direction"))
    status: Mapped[TxStatus] = mapped_column(Enum(TxStatus, name="tx_status"), default=TxStatus.PENDING)
    amount: Mapped[object] = mapped_column(Numeric(36, 18), nullable=False)
    fee_amount: Mapped[object | None] = mapped_column(Numeric(36, 18), nullable=True)
    asset_symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    from_address: Mapped[str | None] = mapped_column(String(128), nullable=True)
    to_address: Mapped[str | None] = mapped_column(String(128), nullable=True)
    tx_hash: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    block_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    confirmations: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), unique=True, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)


class Deposit(Base, TimestampMixin):
    __tablename__ = "deposits"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    transaction_id: Mapped[int] = mapped_column(ForeignKey("transactions.id"), unique=True)
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    notified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class Withdrawal(Base, TimestampMixin):
    __tablename__ = "withdrawals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    transaction_id: Mapped[int] = mapped_column(ForeignKey("transactions.id"), unique=True)
    request_id: Mapped[int | None] = mapped_column(ForeignKey("withdrawal_requests.id"), nullable=True)


class WithdrawalRequest(Base, TimestampMixin):
    __tablename__ = "withdrawal_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    wallet_id: Mapped[int] = mapped_column(ForeignKey("wallets.id"))
    network_id: Mapped[int] = mapped_column(ForeignKey("supported_networks.id"))
    token_id: Mapped[int | None] = mapped_column(ForeignKey("supported_tokens.id"), nullable=True)
    to_address: Mapped[str] = mapped_column(String(128), nullable=False)
    amount: Mapped[object] = mapped_column(Numeric(36, 18), nullable=False)
    status: Mapped[TxStatus] = mapped_column(Enum(TxStatus, name="withdrawal_request_status"))
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    estimated_fee: Mapped[object | None] = mapped_column(Numeric(36, 18), nullable=True)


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
    password: Mapped[str | None] = mapped_column(String(64), nullable=True)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    max_activations: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    activations_used: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    allowed_username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    required_chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class LedgerEntry(Base, TimestampMixin):
    """Internal balance moves (CryptoBot-style instant transfers)."""

    __tablename__ = "ledger_entries"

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
