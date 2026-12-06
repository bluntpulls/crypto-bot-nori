from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Protocol
from urllib.parse import urlencode

import httpx
from pydantic import SecretStr


class BingxDepositStatus(str, Enum):
    IN_PROGRESS = "in_progress"
    CHAIN_CONFIRMED = "chain_confirmed"
    DEPOSIT_COMPLETED = "deposit_completed"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class BingxDepositRecord:
    asset: str
    network: str
    amount: Decimal
    transaction_id: str
    status_code: int
    status: BingxDepositStatus
    address: str
    insert_time_ms: int


@dataclass(frozen=True)
class BingxDepositHistoryQuery:
    transaction_id: str | None = None
    start_time_ms: int | None = None
    end_time_ms: int | None = None
    offset: int = 0
    limit: int = 1000

    def __post_init__(self) -> None:
        if self.transaction_id is not None and not self.transaction_id.strip():
            raise ValueError("Transaction ID filter cannot be empty")
        for value in (self.start_time_ms, self.end_time_ms):
            if value is not None and (isinstance(value, bool) or value < 0):
                raise ValueError("BingX history timestamps must be non-negative integers")
        if (
            self.start_time_ms is not None
            and self.end_time_ms is not None
            and self.start_time_ms > self.end_time_ms
        ):
            raise ValueError("BingX history start time must not exceed end time")
        if isinstance(self.offset, bool) or self.offset < 0:
            raise ValueError("BingX history offset must be non-negative")
        if isinstance(self.limit, bool) or not 1 <= self.limit <= 1000:
            raise ValueError("BingX history page size must be from 1 through 1000")


class BingxDepositHistoryProvider(Protocol):
    async def query_deposits(
        self, query: BingxDepositHistoryQuery
    ) -> tuple[BingxDepositRecord, ...]: ...

    async def find_by_transaction_id(
        self, transaction_id: str
    ) -> tuple[BingxDepositRecord, ...]: ...


class BingxDepositHistoryUnavailable(RuntimeError):
    pass


class BingxDepositConflict(RuntimeError):
    pass


class LiveBingxDepositHistoryProvider:
    """Signed read-only BingX deposit-history client; disabled unless explicitly enabled."""

    endpoint = "/openApi/api/v3/capital/deposit/hisrec"
    required_permission = "Read"
    _base_url = "https://open-api.bingx.com"

    def __init__(
        self,
        *,
        enabled: bool = False,
        api_key: str = "",
        api_secret: str | SecretStr = "",
        recv_window_ms: int = 5000,
        timeout_seconds: float = 10.0,
        max_retries: int = 2,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if type(enabled) is not bool:
            raise ValueError("BingX history enabled flag must be boolean")
        if type(recv_window_ms) is not int or not 1 <= recv_window_ms <= 60000:
            raise ValueError("BingX receive window must be between 1 and 60000 ms")
        if not 0.5 <= timeout_seconds <= 30:
            raise ValueError("BingX request timeout must be between 0.5 and 30 seconds")
        if type(max_retries) is not int or not 0 <= max_retries <= 3:
            raise ValueError("BingX retries must be between 0 and 3")
        self.live_enabled = enabled
        self.api_key = api_key.strip()
        self.api_secret = (
            api_secret.get_secret_value()
            if isinstance(api_secret, SecretStr)
            else api_secret
        )
        self.recv_window_ms = recv_window_ms
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.transport = transport
        self._request_lock = asyncio.Lock()
        self._last_request_at = 0.0

    async def query_deposits(
        self, query: BingxDepositHistoryQuery
    ) -> tuple[BingxDepositRecord, ...]:
        if not self.live_enabled:
            raise BingxDepositHistoryUnavailable(
                "Live BingX deposit-history access is disabled"
            )
        if not self.api_key or not self.api_secret:
            raise BingxDepositHistoryUnavailable(
                "BingX read-only credentials are not configured"
            )

        params: dict[str, str] = {
            "limit": str(query.limit),
            "offset": str(query.offset),
            "recvWindow": str(self.recv_window_ms),
            "timestamp": str(time.time_ns() // 1_000_000),
        }
        if query.transaction_id is not None:
            params["txId"] = query.transaction_id
        if query.start_time_ms is not None:
            params["startTime"] = str(query.start_time_ms)
        if query.end_time_ms is not None:
            params["endTime"] = str(query.end_time_ms)
        encoded = urlencode(sorted(params.items()))
        signature = hmac.new(
            self.api_secret.encode("utf-8"),
            encoded.encode("ascii"),
            hashlib.sha256,
        ).hexdigest()
        url = f"{self._base_url}{self.endpoint}?{encoded}&signature={signature}"
        headers = {"X-BX-APIKEY": self.api_key}

        async with httpx.AsyncClient(
            timeout=httpx.Timeout(self.timeout_seconds),
            transport=self.transport,
        ) as client:
            for attempt in range(self.max_retries + 1):
                try:
                    await self._respect_rate_limit()
                    response = await client.get(url, headers=headers)
                except (httpx.TimeoutException, httpx.TransportError):
                    if attempt == self.max_retries:
                        raise BingxDepositHistoryUnavailable(
                            "BingX deposit-history request failed"
                        ) from None
                    await asyncio.sleep(min(0.25 * (2**attempt), 2.0))
                    continue
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt == self.max_retries:
                        raise BingxDepositHistoryUnavailable(
                            "BingX deposit-history service is temporarily unavailable"
                        )
                    await asyncio.sleep(min(0.25 * (2**attempt), 2.0))
                    continue
                if response.is_error:
                    raise BingxDepositHistoryUnavailable(
                        "BingX rejected the read-only deposit-history request"
                    )
                try:
                    payload = response.json()
                    return parse_bingx_deposit_response(payload, query=query)
                except (ValueError, InvalidOperation):
                    raise BingxDepositHistoryUnavailable(
                        "BingX deposit-history response is malformed"
                    ) from None
        raise BingxDepositHistoryUnavailable(
            "BingX deposit-history request failed"
        )

    async def _respect_rate_limit(self) -> None:
        async with self._request_lock:
            now = time.monotonic()
            wait = 0.5 - (now - self._last_request_at)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_request_at = time.monotonic()

    async def find_by_transaction_id(
        self, transaction_id: str
    ) -> tuple[BingxDepositRecord, ...]:
        return await self.query_deposits(
            BingxDepositHistoryQuery(transaction_id=transaction_id)
        )


class MockBingxDepositHistoryProvider:
    def __init__(
        self,
        records: tuple[BingxDepositRecord, ...] = (),
    ) -> None:
        self._records = records

    async def query_deposits(
        self, query: BingxDepositHistoryQuery
    ) -> tuple[BingxDepositRecord, ...]:
        records = tuple(
            record
            for record in self._records
            if (query.transaction_id is None
                or record.transaction_id == query.transaction_id)
            and (query.start_time_ms is None
                 or record.insert_time_ms >= query.start_time_ms)
            and (query.end_time_ms is None
                 or record.insert_time_ms <= query.end_time_ms)
        )
        return records[query.offset : query.offset + query.limit]

    async def find_by_transaction_id(
        self, transaction_id: str
    ) -> tuple[BingxDepositRecord, ...]:
        return await self.query_deposits(
            BingxDepositHistoryQuery(transaction_id=transaction_id)
        )


def parse_bingx_deposit_record(payload: object) -> BingxDepositRecord:
    if not isinstance(payload, dict):
        raise ValueError("BingX deposit record must be an object")

    try:
        status_value = payload["status"]
        if isinstance(status_value, bool) or not isinstance(status_value, int):
            raise ValueError("Deposit status must be an integer")
        status_code = status_value
        asset_value = payload["coin"]
        network_value = payload["network"]
        amount_value = payload["amount"]
        transaction_id_value = payload["txId"]
        address_value = payload["address"]
        insert_time_value = payload["insertTime"]
        if not isinstance(asset_value, str):
            raise ValueError("Deposit asset must be a string")
        if not isinstance(network_value, str):
            raise ValueError("Deposit network must be a string")
        if not isinstance(amount_value, str):
            raise ValueError("Deposit amount must be a decimal string")
        if not isinstance(transaction_id_value, str):
            raise ValueError("Deposit transaction ID must be a string")
        if not isinstance(address_value, str):
            raise ValueError("Deposit address must be a string")
        if isinstance(insert_time_value, bool) or not isinstance(insert_time_value, int):
            raise ValueError("Deposit timestamp must be an integer")
        asset = asset_value.strip()
        network = network_value.strip()
        amount = Decimal(amount_value.strip())
        transaction_id = transaction_id_value.strip()
        address = address_value.strip()
        insert_time_ms = insert_time_value
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        raise ValueError("BingX deposit record is missing required fields") from exc

    if (
        not asset
        or not network
        or not amount.is_finite()
        or amount <= 0
        or not transaction_id
        or not address
        or insert_time_ms < 0
    ):
        raise ValueError("BingX deposit record contains an empty required field")
    if status_code == 0:
        status = BingxDepositStatus.IN_PROGRESS
    elif status_code == 1:
        status = BingxDepositStatus.DEPOSIT_COMPLETED
    elif status_code == 6:
        status = BingxDepositStatus.CHAIN_CONFIRMED
    else:
        status = BingxDepositStatus.UNKNOWN

    return BingxDepositRecord(
        asset=asset,
        network=network,
        amount=amount,
        transaction_id=transaction_id,
        status_code=status_code,
        status=status,
        address=address,
        insert_time_ms=insert_time_ms,
    )


def parse_bingx_deposit_response(
    payload: object,
    *,
    query: BingxDepositHistoryQuery,
) -> tuple[BingxDepositRecord, ...]:
    if not isinstance(payload, list):
        raise ValueError("BingX deposit history must be a bare JSON array")
    records = tuple(parse_bingx_deposit_record(item) for item in payload)
    if len(records) > query.limit:
        raise ValueError("BingX deposit response exceeds the requested page size")
    if any(
        query.transaction_id is not None
        and record.transaction_id != query.transaction_id
        or query.start_time_ms is not None
        and record.insert_time_ms < query.start_time_ms
        or query.end_time_ms is not None
        and record.insert_time_ms > query.end_time_ms
        for record in records
    ):
        raise ValueError("BingX deposit response contradicts the requested filters")
    unique_records: list[BingxDepositRecord] = []
    records_by_transaction: dict[str, BingxDepositRecord] = {}
    for record in records:
        existing = records_by_transaction.get(record.transaction_id)
        if existing is None:
            records_by_transaction[record.transaction_id] = record
            unique_records.append(record)
        elif existing != record:
            raise ValueError(
                "BingX deposit response contains contradictory records for one transaction"
            )
    return tuple(unique_records)


def match_bingx_deposit(
    records: tuple[BingxDepositRecord, ...],
    *,
    transaction_id: str,
    amount: Decimal,
    destination_address: str,
) -> BingxDepositRecord | None:
    expected_id = _normalize_transaction_id(transaction_id)
    if not expected_id or not amount.is_finite() or amount <= 0:
        raise ValueError("Expected BingX payout identity is invalid")
    if not destination_address.strip():
        raise ValueError("Expected BingX destination address is required")

    unique_records: dict[tuple[str, str, Decimal, str, int, str], BingxDepositRecord] = {}
    for record in records:
        actual_id = _normalize_transaction_id(record.transaction_id)
        if actual_id != expected_id:
            raise BingxDepositConflict(
                "BingX history query returned a different transaction identity"
            )
        identity = (
            record.asset.upper(),
            record.network.upper(),
            record.amount,
            actual_id,
            record.status_code,
            record.address,
        )
        unique_records[identity] = record

    if not unique_records:
        return None
    if len(unique_records) != 1:
        raise BingxDepositConflict(
            "BingX history contains conflicting records for one payout"
        )
    record = next(iter(unique_records.values()))
    if (
        record.asset.upper() != "USDT"
        or record.network.upper() != "TRC20"
        or record.amount != amount
        or record.address != destination_address
    ):
        raise BingxDepositConflict(
            "BingX deposit does not match the authorized USDT TRON payout"
        )
    return record


def _normalize_transaction_id(value: str) -> str:
    normalized = value.strip().lower()
    if normalized.startswith("0x"):
        normalized = normalized[2:]
    return normalized if re.fullmatch(r"[0-9a-f]{64}", normalized) else ""
