from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from tronpy.keys import to_raw_address

from app.core.tron_mainnet import (
    TRON_MAINNET_NETWORK_KEY,
    TRON_MAINNET_USDT_CONTRACT,
)
from app.services.tron_wallet import validate_tron_address

TRANSFER_SELECTOR = bytes.fromhex("a9059cbb")
TRC20_TRANSFER_TOPIC = (
    "ddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
)
MAX_UINT256 = (1 << 256) - 1
_HASH_PATTERN = re.compile(r"[0-9a-fA-F]{64}\Z")


class TronTransferValidationError(ValueError):
    """Raised when a normalized TRC-20 transfer fails offline validation."""


@dataclass(frozen=True)
class TronTransferEvent:
    transaction_hash: str
    event_index: int
    block_number: int
    block_id: str
    event_topic: str
    sender: str
    recipient: str
    amount_base_units: int


def parse_mainnet_usdt_transfer_event(
    event: Mapping[str, object],
    *,
    expected_recipient: str,
) -> TronTransferEvent:
    if event.get("network_key") != TRON_MAINNET_NETWORK_KEY:
        raise TronTransferValidationError("Transfer event is not from configured TRON Mainnet")
    if event.get("contract_address") != TRON_MAINNET_USDT_CONTRACT:
        raise TronTransferValidationError("Transfer event is not from configured Mainnet USDT")
    if event.get("event_name") != "Transfer":
        raise TronTransferValidationError("Only TRC-20 Transfer events are supported")
    event_topic = event.get("event_topic")
    if not isinstance(event_topic, str) or event_topic.lower() != TRC20_TRANSFER_TOPIC:
        raise TronTransferValidationError("Transfer event topic is invalid")

    transaction_hash = _require_hash(event.get("transaction_hash"), "transaction hash")
    block_id = _require_hash(event.get("block_id"), "block ID")
    event_index = _require_nonnegative_int(event.get("event_index"), "event index")
    block_number = _require_positive_int(event.get("block_number"), "block number")
    sender = _require_address(event.get("sender"), "sender")
    recipient = _require_address(event.get("recipient"), "recipient")
    expected = _require_address(expected_recipient, "expected recipient")
    amount = _require_positive_int(event.get("amount_base_units"), "transfer amount")
    if amount > MAX_UINT256:
        raise TronTransferValidationError("Transfer amount exceeds uint256")
    if recipient != expected:
        raise TronTransferValidationError("Transfer recipient does not match the wallet address")

    return TronTransferEvent(
        transaction_hash=transaction_hash.lower(),
        event_index=event_index,
        block_number=block_number,
        block_id=block_id.lower(),
        event_topic=event_topic.lower(),
        sender=sender,
        recipient=recipient,
        amount_base_units=amount,
    )


def encode_trc20_transfer_calldata(recipient: str, amount_base_units: int) -> bytes:
    if not isinstance(recipient, str):
        raise TronTransferValidationError("Recipient must be a Base58Check TRON address")
    try:
        canonical_recipient = validate_tron_address(recipient)
        recipient_raw = to_raw_address(canonical_recipient)
    except (TypeError, ValueError) as exc:
        raise TronTransferValidationError("Recipient is not a valid TRON address") from exc
    if canonical_recipient != recipient or len(recipient_raw) != 21 or recipient_raw[0] != 0x41:
        raise TronTransferValidationError("Recipient is not a canonical TRON address")
    if type(amount_base_units) is not int or not 0 < amount_base_units <= MAX_UINT256:
        raise TronTransferValidationError("Transfer amount must be a positive uint256")

    return (
        TRANSFER_SELECTOR
        + b"\x00" * 12
        + recipient_raw[1:]
        + amount_base_units.to_bytes(32, "big")
    )


def _require_hash(value: object, field_name: str) -> str:
    if not isinstance(value, str) or _HASH_PATTERN.fullmatch(value) is None:
        raise TronTransferValidationError(f"{field_name} must be 32-byte hexadecimal data")
    return value


def _require_nonnegative_int(value: object, field_name: str) -> int:
    if type(value) is not int or value < 0:
        raise TronTransferValidationError(f"{field_name} must be a nonnegative integer")
    return value


def _require_positive_int(value: object, field_name: str) -> int:
    if type(value) is not int or value <= 0:
        raise TronTransferValidationError(f"{field_name} must be a positive integer")
    return value


def _require_address(value: object, field_name: str) -> str:
    if not isinstance(value, str):
        raise TronTransferValidationError(f"{field_name} must be a Base58Check TRON address")
    try:
        canonical = validate_tron_address(value)
    except ValueError as exc:
        raise TronTransferValidationError(
            f"{field_name} is not a valid TRON address"
        ) from exc
    if canonical != value:
        raise TronTransferValidationError(f"{field_name} is not a canonical TRON address")
    return canonical
