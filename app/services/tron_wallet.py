from __future__ import annotations

import hashlib
import hmac

import base58
from eth_account import Account


def generate_tron_keypair() -> tuple[str, str]:
    account = Account.create()
    private_key = account.key.hex()
    return private_key, tron_address_from_private_key(private_key)


def tron_address_from_private_key(private_key: str) -> str:
    try:
        evm_address = Account.from_key(private_key).address
    except (TypeError, ValueError):
        raise ValueError("Invalid secp256k1 private key") from None

    payload = b"\x41" + bytes.fromhex(evm_address[2:])
    checksum = hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]
    return validate_tron_address(base58.b58encode(payload + checksum).decode("ascii"))


def validate_tron_address(address: str) -> str:
    if not isinstance(address, str) or not address:
        raise ValueError("Invalid TRON address")
    try:
        decoded = base58.b58decode(address)
    except (TypeError, ValueError, UnicodeError):
        raise ValueError("Invalid TRON address") from None

    if len(decoded) != 25 or decoded[0] != 0x41:
        raise ValueError("Invalid TRON address")
    payload, checksum = decoded[:-4], decoded[-4:]
    expected_checksum = hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]
    if not hmac.compare_digest(checksum, expected_checksum):
        raise ValueError("Invalid TRON address")
    if base58.b58encode(decoded).decode("ascii") != address:
        raise ValueError("Invalid TRON address")
    return address
