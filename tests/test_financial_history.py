from __future__ import annotations

import pytest

from app.services.financial_history import (
    deposit_display_status,
    reviewed_withdrawal_display_status,
    tron_deposit_display_status,
    tron_withdrawal_display_status,
    tron_withdrawal_execution_status,
)


@pytest.mark.parametrize(
    ("review", "operation", "transaction", "expected"),
    [
        ("pending_review", "reserved", None, "pending_review"),
        ("approved", "reserved", None, "approved"),
        ("approved", "reserved", "pending", "processing"),
        ("approved", "uncertain", "pending", "uncertain"),
        ("approved", "succeeded", "confirmed", "completed"),
        ("rejected", "cancelled", None, "rejected"),
        ("approved", "failed", "failed", "failed"),
    ],
)
def test_reviewed_withdrawal_status_projection(
    review: str,
    operation: str,
    transaction: str | None,
    expected: str,
) -> None:
    assert reviewed_withdrawal_display_status(review, operation, transaction) == expected


@pytest.mark.parametrize(
    ("operation", "transaction", "execution", "expected"),
    [
        ("reserved", "pending", "signing", "signing"),
        ("uncertain", "pending", "pending", "broadcast"),
        ("reserved", "confirming", "pending", "confirming"),
        ("uncertain", "pending", "broadcast_uncertain", "uncertain"),
        ("reserved", "confirmed", "confirmed", "confirmed"),
        ("succeeded", "confirmed", "confirmed", "completed"),
    ],
)
def test_withdrawal_execution_status_projection(
    operation: str,
    transaction: str,
    execution: str,
    expected: str,
) -> None:
    assert (
        reviewed_withdrawal_display_status(
            "approved",
            operation,
            transaction,
            execution,
        )
        == expected
    )


@pytest.mark.parametrize(
    ("transaction", "ledger", "expected"),
    [
        ("confirmed", "credited", "completed"),
        ("confirmed", "pending", "awaiting_credit"),
        ("confirmed", "review_required", "review_required"),
        ("confirmed", "reversed", "reversed"),
        ("confirming", "pending", "confirming"),
        ("failed", None, "failed"),
    ],
)
def test_deposit_status_projection(
    transaction: str,
    ledger: str | None,
    expected: str,
) -> None:
    assert deposit_display_status(transaction, ledger) == expected


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("OBSERVED", "pending"),
        ("PENDING_CONFIRMATIONS", "pending"),
        ("CONFIRMED", "awaiting_credit"),
        ("CREDIT_PENDING", "awaiting_credit"),
        ("CREDITED", "completed"),
        ("CREDIT_REVIEW_REQUIRED", "review_required"),
        ("REORG_DETECTED", "review_required"),
        ("REVERSED", "reversed"),
    ],
)
def test_tron_deposit_history_status_projection(
    state: str,
    expected: str,
) -> None:
    assert tron_deposit_display_status(state) == expected


@pytest.mark.parametrize(
    ("state", "history_status", "execution_status"),
    [
        ("AWAITING_CONFIRMATION", "awaiting_confirmation", None),
        ("RESERVED", "pending_review", "pending_review"),
        ("APPROVED", "approved", "approved"),
        ("SIGNING", "signing", "signing"),
        ("SIGNED", "signed", "signed"),
        ("SUBMITTED", "broadcast", "broadcast"),
        ("CONFIRMING", "confirming", "confirming"),
        ("COMPLETED", "completed", "completed"),
        ("UNCERTAIN", "uncertain", "manual_review"),
        ("MANUAL_REVIEW", "uncertain", "manual_review"),
        ("REJECTED", "rejected", "rejected"),
        ("FAILED", "failed", "failed"),
    ],
)
def test_tron_withdrawal_status_projection(
    state: str,
    history_status: str,
    execution_status: str | None,
) -> None:
    assert tron_withdrawal_display_status(state) == history_status
    assert tron_withdrawal_execution_status(state) == execution_status
