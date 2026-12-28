"""Canonical ledger status vocabulary for API and Telegram surfaces."""

from __future__ import annotations

from app.database.enums import TxStatus

CANONICAL_LEDGER_STATUSES = (
    "CREATED",
    "PENDING",
    "SIGNED",
    "BROADCASTED",
    "CONFIRMED",
    "FAILED",
    "CANCELLED",
)

_STATUS_MAP = {
    TxStatus.CREATED: "CREATED",
    TxStatus.PENDING: "PENDING",
    TxStatus.SIGNED: "SIGNED",
    TxStatus.BROADCASTED: "BROADCASTED",
    TxStatus.CONFIRMING: "BROADCASTED",
    TxStatus.CONFIRMED: "CONFIRMED",
    TxStatus.FAILED: "FAILED",
    TxStatus.CANCELLED: "CANCELLED",
}


def canonical_ledger_status(status: TxStatus | str) -> str:
    if isinstance(status, str):
        try:
            status = TxStatus(status)
        except ValueError:
            upper = status.upper()
            if upper in CANONICAL_LEDGER_STATUSES:
                return upper
            if status.lower() == "confirming":
                return "BROADCASTED"
            raise ValueError(f"Unsupported ledger status: {status}") from None
    return _STATUS_MAP[status]
