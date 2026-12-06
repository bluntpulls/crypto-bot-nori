from __future__ import annotations

import hashlib
import hmac
from dataclasses import replace
from decimal import Decimal
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlencode

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.services.bingx_deposit_history import (
    BingxDepositConflict,
    BingxDepositHistoryQuery,
    BingxDepositHistoryUnavailable,
    BingxDepositStatus,
    LiveBingxDepositHistoryProvider,
    MockBingxDepositHistoryProvider,
    match_bingx_deposit,
    parse_bingx_deposit_record,
    parse_bingx_deposit_response,
)
from app.services.treasury_bingx_reconciliation import (
    TreasuryBingxReconciliationWorker,
)


def _record(status: int = 6) -> dict[str, object]:
    return {
        "coin": "USDT",
        "network": "TRC20",
        "amount": "20.000000",
        "txId": "0x" + "a" * 64,
        "status": status,
        "address": "TTqbzF5tbKFpWCedtzWkpFnKgKUtVCysjx",
        "insertTime": 1_700_000_000_000,
    }


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (0, BingxDepositStatus.IN_PROGRESS),
        (1, BingxDepositStatus.DEPOSIT_COMPLETED),
        (2, BingxDepositStatus.UNKNOWN),
        (6, BingxDepositStatus.CHAIN_CONFIRMED),
        (99, BingxDepositStatus.UNKNOWN),
    ],
)
def test_parses_documented_deposit_statuses(
    status_code: int,
    expected: BingxDepositStatus,
) -> None:
    record = parse_bingx_deposit_record(_record(status_code))

    assert record.status is expected
    assert record.status_code == status_code
    assert record.network == "TRC20"
    assert record.amount == Decimal("20.000000")
    assert record.transaction_id == "0x" + "a" * 64


@pytest.mark.asyncio
async def test_mock_provider_preserves_duplicate_history_records() -> None:
    record = parse_bingx_deposit_record(_record())
    provider = MockBingxDepositHistoryProvider((record, record))

    matches = await provider.find_by_transaction_id(record.transaction_id)

    assert len(matches) == 2


@pytest.mark.asyncio
async def test_mock_provider_obeys_pagination_and_time_windows() -> None:
    first = parse_bingx_deposit_record(_record())
    second_payload = _record()
    second_payload["txId"] = "0x" + "b" * 64
    second_payload["insertTime"] = 1_800_000_000_000
    second = parse_bingx_deposit_record(second_payload)
    provider = MockBingxDepositHistoryProvider((first, second))

    page = await provider.query_deposits(
        BingxDepositHistoryQuery(
            start_time_ms=1_750_000_000_000,
            end_time_ms=1_850_000_000_000,
            offset=0,
            limit=1,
        )
    )

    assert page == (second,)


@pytest.mark.asyncio
async def test_live_provider_is_disabled_and_requires_no_credentials() -> None:
    provider = LiveBingxDepositHistoryProvider()

    assert provider.live_enabled is False
    assert provider.required_permission == "Read"
    with pytest.raises(BingxDepositHistoryUnavailable):
        await provider.find_by_transaction_id("tx")


@pytest.mark.asyncio
async def test_live_provider_signs_read_only_request_with_sorted_parameters() -> None:
    record = _record()
    request_data: dict[str, object] = {}

    async def handle(request: httpx.Request) -> httpx.Response:
        request_data["path"] = request.url.path
        request_data["method"] = request.method
        request_data["api_key"] = request.headers.get("X-BX-APIKEY")
        query = parse_qs(request.url.query.decode())
        signature = query.pop("signature")[0]
        normalized = {key: values[0] for key, values in query.items()}
        signed_query = urlencode(sorted(normalized.items()))
        expected = hmac.new(
            b"test-secret",
            signed_query.encode("ascii"),
            hashlib.sha256,
        ).hexdigest()
        request_data["signature_valid"] = hmac.compare_digest(signature, expected)
        request_data["query"] = normalized
        return httpx.Response(200, json=[record])

    provider = LiveBingxDepositHistoryProvider(
        enabled=True,
        api_key="read-only-key",
        api_secret="test-secret",
        transport=httpx.MockTransport(handle),
    )
    results = await provider.query_deposits(
        BingxDepositHistoryQuery(
            transaction_id=record["txId"],
            start_time_ms=1_699_000_000_000,
            end_time_ms=1_701_000_000_000,
            offset=100,
            limit=100,
        )
    )

    assert len(results) == 1
    assert request_data["path"] == "/openApi/api/v3/capital/deposit/hisrec"
    assert request_data["method"] == "GET"
    assert request_data["api_key"] == "read-only-key"
    assert request_data["signature_valid"] is True
    query = request_data["query"]
    assert isinstance(query, dict)
    assert query["txId"] == record["txId"]
    assert query["offset"] == "100"
    assert query["limit"] == "100"
    assert query["recvWindow"] == "5000"


@pytest.mark.asyncio
async def test_live_provider_refuses_missing_credentials_without_request() -> None:
    calls = 0

    async def handle(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=[])

    provider = LiveBingxDepositHistoryProvider(
        enabled=True,
        transport=httpx.MockTransport(handle),
    )
    with pytest.raises(BingxDepositHistoryUnavailable, match="credentials"):
        await provider.query_deposits(BingxDepositHistoryQuery())
    assert calls == 0


def test_bingx_live_settings_require_credentials_and_worker_provider_gate() -> None:
    with pytest.raises(ValueError, match="BINGX_API_KEY and BINGX_API_SECRET"):
        Settings(
            _env_file=None,
            TELEGRAM_BOT_TOKEN="123456789:test-token",
            BINGX_DEPOSIT_HISTORY_ENABLED=True,
        )
    with pytest.raises(ValueError, match="BINGX_DEPOSIT_HISTORY_ENABLED"):
        Settings(
            _env_file=None,
            TELEGRAM_BOT_TOKEN="123456789:test-token",
            TREASURY_BINGX_RECONCILIATION_ENABLED=True,
        )


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        {"coin": "USDT", "network": "TRC20", "amount": "20"},
    ],
)
def test_rejects_malformed_deposit_records(payload: object) -> None:
    with pytest.raises(ValueError):
        parse_bingx_deposit_record(payload)


def test_response_must_be_a_bare_array_and_match_query_filters() -> None:
    record = _record()
    query = BingxDepositHistoryQuery(transaction_id="different")
    with pytest.raises(ValueError, match="bare JSON array"):
        parse_bingx_deposit_response({"data": [record]}, query=query)
    with pytest.raises(ValueError, match="contradicts"):
        parse_bingx_deposit_response([record], query=query)


def test_response_deduplicates_exact_records_and_rejects_contradictions() -> None:
    record = _record()
    query = BingxDepositHistoryQuery()

    assert parse_bingx_deposit_response(
        [record, record],
        query=query,
    ) == (parse_bingx_deposit_record(record),)

    contradictory = dict(record)
    contradictory["amount"] = "21.000000"
    with pytest.raises(ValueError, match="contradictory"):
        parse_bingx_deposit_response([record, contradictory], query=query)


def test_response_cannot_exceed_requested_page_size() -> None:
    record = _record()
    query = BingxDepositHistoryQuery(limit=1)

    with pytest.raises(ValueError, match="page size"):
        parse_bingx_deposit_response([record, record], query=query)


@pytest.mark.parametrize(
    "query",
    [
        {"limit": 1001},
        {"offset": -1},
        {"start_time_ms": 2, "end_time_ms": 1},
        {"transaction_id": " "},
    ],
)
def test_rejects_invalid_history_queries(query: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        BingxDepositHistoryQuery(**query)


@pytest.mark.parametrize("amount", ["0", "-1", "NaN", "not-a-number"])
def test_rejects_non_positive_or_non_finite_amounts(amount: str) -> None:
    payload = _record()
    payload["amount"] = amount

    with pytest.raises(ValueError):
        parse_bingx_deposit_record(payload)


def test_payout_match_deduplicates_exact_records_and_keeps_status_6_chain_only() -> None:
    record = parse_bingx_deposit_record(_record(status=6))

    match = match_bingx_deposit(
        (record, record),
        transaction_id="a" * 64,
        amount=Decimal("20.000000"),
        destination_address=record.address,
    )

    assert match is record
    assert match.status is BingxDepositStatus.CHAIN_CONFIRMED


def test_payout_match_rejects_wrong_asset_network_amount_or_destination() -> None:
    record = parse_bingx_deposit_record(_record())
    altered_records = (
        replace(record, asset="BTC"),
        replace(record, amount=Decimal("19.000000")),
        replace(record, network="ERC20"),
        replace(record, address="different-address"),
    )

    for altered in altered_records:
        with pytest.raises(BingxDepositConflict):
            match_bingx_deposit(
                (altered,),
                transaction_id=record.transaction_id,
                amount=Decimal("20.000000"),
                destination_address=record.address,
            )


def test_payout_match_rejects_contradictory_duplicate_records() -> None:
    record = parse_bingx_deposit_record(_record())
    contradictory = replace(
        record,
        status_code=0,
        status=BingxDepositStatus.IN_PROGRESS,
    )

    with pytest.raises(BingxDepositConflict):
        match_bingx_deposit(
            (record, contradictory),
            transaction_id=record.transaction_id,
            amount=record.amount,
            destination_address=record.address,
        )


@pytest.mark.asyncio
async def test_bingx_reconciliation_worker_is_disabled_by_default() -> None:
    worker = TreasuryBingxReconciliationWorker(
        AsyncMock(spec=AsyncSession),
        MockBingxDepositHistoryProvider(),
    )

    assert await worker.run_once() == 0
    assert worker.health.enabled is False
    assert worker.health.last_success_at is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("coin", 1),
        ("network", None),
        ("amount", 20.0),
        ("txId", 1),
        ("address", True),
        ("insertTime", "1700000000000"),
        ("insertTime", 1.5),
    ],
)
def test_rejects_wrong_deposit_field_types(field: str, value: object) -> None:
    payload = _record()
    payload[field] = value

    with pytest.raises(ValueError):
        parse_bingx_deposit_record(payload)
