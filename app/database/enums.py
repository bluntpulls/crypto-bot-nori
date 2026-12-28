"""Shared enums."""

from __future__ import annotations

import enum


class UserStatus(str, enum.Enum):
    ACTIVE = "active"
    BLOCKED = "blocked"


class WalletMode(str, enum.Enum):
    CUSTODIAL = "custodial"
    WATCH_ONLY = "watch_only"


class TxDirection(str, enum.Enum):
    DEPOSIT = "deposit"
    WITHDRAWAL = "withdrawal"


class TxStatus(str, enum.Enum):
    CREATED = "created"
    PENDING = "pending"
    SIGNED = "signed"
    BROADCASTED = "broadcasted"
    CONFIRMING = "confirming"
    CONFIRMED = "confirmed"
    FAILED = "failed"
    CANCELLED = "cancelled"


IN_FLIGHT_TX_STATUSES = (
    TxStatus.CREATED,
    TxStatus.PENDING,
    TxStatus.SIGNED,
    TxStatus.BROADCASTED,
    TxStatus.CONFIRMING,
)


class AssetKind(str, enum.Enum):
    NATIVE = "native"
    ERC20 = "erc20"
    TRC20 = "trc20"
    SPL = "spl"


class CheckStatus(str, enum.Enum):
    ACTIVE = "active"
    CLAIMED = "claimed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    FAILED = "failed"


class LedgerKind(str, enum.Enum):
    TRANSFER = "transfer"
    CHECK_CLAIM = "check_claim"
    INVOICE_PAY = "invoice_pay"
    FEE = "fee"
    ADJUST = "adjust"


class InvoiceStatus(str, enum.Enum):
    ACTIVE = "active"
    PAID = "paid"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
