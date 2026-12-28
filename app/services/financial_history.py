from __future__ import annotations


def _state(value: object | None) -> str:
    if value is None:
        return ""
    return str(getattr(value, "value", value))


def reviewed_withdrawal_display_status(
    review_status: object | None,
    operation_status: object | None,
    transaction_status: object | None = None,
    execution_status: object | None = None,
) -> str:
    review = _state(review_status)
    operation = _state(operation_status)
    transaction = _state(transaction_status)
    execution = _state(execution_status)

    if review == "pending_review":
        return "pending_review"
    if review == "rejected":
        return "rejected"
    if execution in {
        "broadcast_uncertain",
        "dropped",
        "manual_review",
    }:
        return "uncertain"
    if execution == "failed":
        return "failed"
    if operation == "succeeded":
        return "completed"
    if execution == "confirmed":
        return "confirmed"
    if transaction == "confirmed":
        return "completed"
    if operation == "failed" or transaction == "failed":
        return "failed"
    if operation == "cancelled" or transaction == "cancelled":
        return "cancelled"
    if transaction == "confirming":
        return "confirming"
    if execution in {"awaiting_signature", "signing", "prepared"}:
        return "signing"
    if execution in {"pending", "replaced"}:
        return "broadcast"
    if operation == "uncertain":
        return "uncertain"
    if transaction in {"pending", "confirming"} and review in {
        "approved",
        "legacy_confirmed",
    }:
        return "processing"
    if review in {"approved", "legacy_confirmed"}:
        return "approved"
    return operation or transaction or "unknown"


def tron_withdrawal_execution_status(status: object | None) -> str | None:
    value = _state(status).upper()
    return {
        "RESERVED": "pending_review",
        "APPROVED": "approved",
        "SIGNING": "signing",
        "SIGNED": "signed",
        "SUBMITTED": "broadcast",
        "CONFIRMING": "confirming",
        "COMPLETED": "completed",
        "REJECTED": "rejected",
        "FAILED": "failed",
        "UNCERTAIN": "manual_review",
        "MANUAL_REVIEW": "manual_review",
        "CANCELLED": "cancelled",
        "EXPIRED": "expired",
    }.get(value)


def tron_withdrawal_display_status(status: object | None) -> str:
    value = _state(status).upper()
    return {
        "AWAITING_CONFIRMATION": "awaiting_confirmation",
        "RESERVED": "pending_review",
        "APPROVED": "approved",
        "SIGNING": "signing",
        "SIGNED": "signed",
        "SUBMITTED": "broadcast",
        "CONFIRMING": "confirming",
        "COMPLETED": "completed",
        "REJECTED": "rejected",
        "FAILED": "failed",
        "UNCERTAIN": "uncertain",
        "MANUAL_REVIEW": "uncertain",
        "CANCELLED": "cancelled",
        "EXPIRED": "expired",
    }.get(value, "unknown")


def deposit_display_status(
    transaction_status: object | None,
    ledger_status: object | None,
) -> str:
    transaction = _state(transaction_status)
    ledger = _state(ledger_status)

    if ledger == "credited":
        return "completed"
    if ledger == "review_required":
        return "review_required"
    if ledger in {"reversed", "reorged"}:
        return "reversed"
    if transaction == "confirmed" and ledger == "pending":
        return "awaiting_credit"
    return transaction or ledger or "unknown"


def tron_deposit_display_status(state: object | None) -> str:
    value = _state(state)
    if value in {"OBSERVED", "PENDING_CONFIRMATIONS"}:
        return "pending"
    if value in {"CONFIRMED", "CREDIT_PENDING"}:
        return "awaiting_credit"
    if value == "CREDITED":
        return "completed"
    if value == "CREDIT_REJECTED":
        return "rejected"
    if value in {
        "CREDIT_REVIEW_REQUIRED",
        "REORG_DETECTED",
        "MANUALLY_REVIEWED",
    }:
        return "review_required"
    if value == "REVERSED":
        return "reversed"
    return "unknown"
