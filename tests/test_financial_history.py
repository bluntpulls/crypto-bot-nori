from __future__ import annotations

import pytest

from app.services.financial_history import (
    deposit_display_status,
    reviewed_withdrawal_display_status,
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
