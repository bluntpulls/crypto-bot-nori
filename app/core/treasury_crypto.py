"""Offline-only Treasury signing cryptographic contracts.

This module validates canonical signing inputs and signatures. It has no key
generation, RPC, broadcast, database, or provider signing implementation.
"""

from __future__ import annotations

import hashlib
import struct
from collections.abc import Iterable
from dataclasses import dataclass
from enum import IntEnum

import base58
import rlp
from eth_abi import decode as abi_decode
from eth_account import Account
from eth_account.datastructures import HexBytes
from eth_utils import to_checksum_address
from solders.message import Message
from solders.pubkey import Pubkey
from spl.token.instructions import get_associated_token_address
from web3 import Web3

from app.core.mainnet_networks import (
    EVM_MAINNET_CHAIN_IDS,
    SOLANA_MAINNET_GENESIS_HASH,
)

FORMAT_ID = b"TCS"
FORMAT_VERSION = 1
DOMAIN = b"TREASURY_SIGN_REQUEST/v1"

SEPOLIA_CHAIN_ID = 11155111
DEVNET_GENESIS_HASH = "EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG"

COMPUTE_BUDGET_PROGRAM_ID = "ComputeBudget111111111111111111111111111111"
TOKEN_PROGRAM_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
ASSOCIATED_TOKEN_PROGRAM_ID = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"


class TlvType(IntEnum):
    UINT8 = 1
    UINT16 = 2
    UINT32 = 3
    UINT64 = 4
    UINT256 = 5
    BYTES = 6
    STRING = 7
    BOOL = 8
    UUID = 9
    ADDRESS = 10


@dataclass(frozen=True)
class CanonicalSigningField:
    field_id: int
    data_type: TlvType
    value: object


@dataclass(frozen=True)
class EvmTreasuryTransaction:
    chain_id: int
    transaction_type: int
    nonce: int
    sender: str
    recipient: str
    value_wei: int
    calldata: bytes
    gas_limit: int
    max_fee_per_gas: int
    max_priority_fee_per_gas: int
    access_list: tuple[tuple[str, tuple[str, ...]], ...]
    erc20_contract: str | None
    erc20_amount_base_units: int | None
    approved_fee_limit_wei: int
    transaction_digest: bytes
    unsigned_transaction: bytes = b""
    decoded_calldata: bytes | None = None


@dataclass(frozen=True)
class SolanaTreasuryTransaction:
    genesis_hash: str
    serialized_message: bytes
    recent_blockhash: str
    source_ata: str
    destination_ata: str
    token_mint: str
    fee_payer: str
    program_ids: tuple[str, ...]
    account_metas: tuple[str, ...]
    compute_unit_limit: int
    approved_fee_lamports: int
    amount_base_units: int
    durable_nonce: str | None = None
    source_owner: str | None = None
    destination_owner: str | None = None
    compute_unit_price_micro_lamports: int | None = None


def _u16(value: int) -> bytes:
    if value < 0 or value > 0xFFFF:
        raise ValueError("uint16 overflow")
    return struct.pack(">H", value)


def _u64(value: int) -> bytes:
    if value < 0 or value > 0xFFFFFFFFFFFFFFFF:
        raise ValueError("uint64 overflow")
    return struct.pack(">Q", value)


def _u256(value: int) -> bytes:
    if value < 0 or value >= 1 << 256:
        raise ValueError("uint256 overflow")
    return value.to_bytes(32, "big", signed=False)


def canonical_address(address: str, network: str) -> bytes:
    if network == "evm":
        if not Web3.is_address(address):
            raise ValueError("Invalid canonical EVM address")
        if not Web3.is_checksum_address(address) and address.lower() != address:
            raise ValueError("EVM address must be lowercase or EIP-55 checksummed")
        return bytes.fromhex(Web3.to_checksum_address(address).removeprefix("0x").lower())
    if network == "solana":
        try:
            pubkey = Pubkey.from_string(address.strip())
        except Exception as exc:
            raise ValueError("Invalid Solana address") from exc
        return bytes(pubkey)
    raise ValueError("Unsupported canonical address network")


def encode_tlv(fields: Iterable[CanonicalSigningField]) -> bytes:
    encoded = bytearray()
    encoded.extend(FORMAT_ID)
    encoded.extend(struct.pack(">H", FORMAT_VERSION))
    encoded.extend(struct.pack(">I", len(DOMAIN)))
    encoded.extend(DOMAIN)

    previous_field_id = -1
    seen: set[int] = set()
    for field in fields:
        if field.field_id <= previous_field_id:
            raise ValueError("Canonical fields must be strictly ordered")
        if field.field_id in seen:
            raise ValueError("Duplicate canonical field")
        seen.add(field.field_id)
        previous_field_id = field.field_id

        field_id = _u16(field.field_id)
        data_type = struct.pack(">B", int(field.data_type))
        if field.data_type == TlvType.UINT8:
            if type(field.value) is not int:
                raise ValueError("UINT8 field requires an exact integer")
            value = struct.pack(">B", field.value)
        elif field.data_type == TlvType.UINT16:
            if type(field.value) is not int:
                raise ValueError("UINT16 field requires an exact integer")
            value = _u16(field.value)
        elif field.data_type == TlvType.UINT32:
            if type(field.value) is not int:
                raise ValueError("UINT32 field requires an exact integer")
            value = struct.pack(">I", field.value)
        elif field.data_type == TlvType.UINT64:
            if type(field.value) is not int:
                raise ValueError("UINT64 field requires an exact integer")
            value = _u64(field.value)
        elif field.data_type == TlvType.UINT256:
            if type(field.value) is not int:
                raise ValueError("UINT256 field requires an exact integer")
            value = _u256(field.value)
        elif field.data_type == TlvType.BYTES:
            if not isinstance(field.value, bytes):
                raise ValueError("BYTES field requires bytes")
            value = field.value
        elif field.data_type == TlvType.STRING:
            if not isinstance(field.value, str):
                raise ValueError("STRING field requires str")
            value = field.value.encode("utf-8")
        elif field.data_type == TlvType.BOOL:
            if not isinstance(field.value, bool):
                raise ValueError("BOOL field requires bool")
            value = b"\x01" if field.value else b"\x00"
        elif field.data_type == TlvType.UUID:
            if not hasattr(field.value, "bytes"):
                raise ValueError("UUID field requires UUID")
            value = field.value.bytes
        elif field.data_type == TlvType.ADDRESS:
            if not isinstance(field.value, tuple) or len(field.value) != 2:
                raise ValueError("ADDRESS field requires (address, network)")
            value = canonical_address(field.value[0], field.value[1])
        else:
            raise ValueError("Unknown TLV data type")

        if len(value) > 0xFFFFFFFFFFFFFFFF:
            raise ValueError("Field length overflow")
        encoded.extend(field_id)
        encoded.extend(data_type)
        encoded.extend(_u64(len(value)))
        encoded.extend(value)
    return bytes(encoded)


def canonical_signing_fingerprint(fields: Iterable[CanonicalSigningField]) -> bytes:
    return hashlib.sha256(encode_tlv(fields)).digest()


TREASURY_SIGNING_FIELD_TYPES: dict[int, TlvType] = {
    1: TlvType.UUID,
    2: TlvType.STRING,
    3: TlvType.STRING,
    4: TlvType.ADDRESS,
    5: TlvType.UINT256,
    6: TlvType.UINT256,
    7: TlvType.STRING,
    8: TlvType.STRING,
    9: TlvType.BYTES,
    10: TlvType.STRING,
    11: TlvType.BYTES,
    12: TlvType.STRING,
    13: TlvType.BYTES,
    14: TlvType.BYTES,
    15: TlvType.STRING,
    16: TlvType.BYTES,
    17: TlvType.UINT64,
    18: TlvType.BYTES,
}


def decode_tlv(
    encoded: bytes,
    *,
    required_field_ids: frozenset[int] = frozenset(),
) -> dict[int, bytes]:
    if len(encoded) < 3 + 2 + 4 + len(DOMAIN):
        raise ValueError("Truncated canonical TLV header")
    if encoded[:3] != FORMAT_ID:
        raise ValueError("Invalid canonical TLV format ID")
    version = struct.unpack(">H", encoded[3:5])[0]
    if version != FORMAT_VERSION:
        raise ValueError("Unsupported canonical TLV format version")
    offset = 5
    domain_length = struct.unpack(">I", encoded[offset:offset + 4])[0]
    offset += 4
    if domain_length != len(DOMAIN):
        raise ValueError("Invalid canonical domain length")
    if encoded[offset:offset + domain_length] != DOMAIN:
        raise ValueError("Canonical domain mismatch")
    offset += domain_length

    fields: dict[int, bytes] = {}
    previous = -1
    while offset < len(encoded):
        if len(encoded) - offset < 11:
            raise ValueError("Truncated canonical TLV field header")
        field_id = struct.unpack(">H", encoded[offset:offset + 2])[0]
        data_type = encoded[offset + 2]
        data_length = struct.unpack(">Q", encoded[offset + 3:offset + 11])[0]
        offset += 11
        if field_id <= previous:
            raise ValueError("Field order, duplicate or unknown field")
        previous = field_id
        if field_id not in TREASURY_SIGNING_FIELD_TYPES:
            raise ValueError("Unknown canonical TLV field")
        if data_type != int(TREASURY_SIGNING_FIELD_TYPES[field_id]):
            raise ValueError("Unexpected canonical TLV data type")
        if data_length > len(encoded) - offset:
            raise ValueError("Truncated canonical TLV field")
        if data_length > 4096:
            raise ValueError("Canonical TLV field exceeds strict bound")
        value = encoded[offset:offset + data_length]
        offset += data_length
        if data_type == int(TlvType.UINT8) and data_length != 1:
            raise ValueError("UINT8 field has noncanonical width")
        if data_type == int(TlvType.UINT16) and data_length != 2:
            raise ValueError("UINT16 field has noncanonical width")
        if data_type == int(TlvType.UINT32) and data_length != 4:
            raise ValueError("UINT32 field has noncanonical width")
        if data_type == int(TlvType.UINT64) and data_length != 8:
            raise ValueError("UINT64 field has noncanonical width")
        if data_type == int(TlvType.UINT256) and data_length != 32:
            raise ValueError("UINT256 field has noncanonical width")
        if data_type == int(TlvType.UUID) and data_length != 16:
            raise ValueError("UUID field has noncanonical width")
        if data_type == int(TlvType.ADDRESS) and data_length not in (20, 32):
            raise ValueError("Address field has noncanonical width")
        if data_type == int(TlvType.BOOL) and value not in (b"\x00", b"\x01"):
            raise ValueError("Boolean field has noncanonical encoding")
        if data_type == int(TlvType.STRING):
            try:
                value.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError("STRING field is not valid UTF-8") from exc
        fields[field_id] = value

    missing = required_field_ids.difference(fields)
    if missing:
        raise ValueError("Missing required canonical TLV fields")
    if offset != len(encoded):
        raise ValueError("Trailing canonical TLV data")
    return fields


def validate_evm_transaction(transaction: EvmTreasuryTransaction) -> None:
    _validate_evm_transaction(transaction, SEPOLIA_CHAIN_ID)


def validate_mainnet_evm_transaction(
    transaction: EvmTreasuryTransaction,
    network_key: str,
) -> None:
    expected_chain_id = EVM_MAINNET_CHAIN_IDS.get(network_key)
    if expected_chain_id is None:
        raise ValueError("Unsupported Mainnet EVM network")
    _validate_evm_transaction(transaction, expected_chain_id)


def _validate_evm_transaction(
    transaction: EvmTreasuryTransaction,
    expected_chain_id: int,
) -> None:
    if transaction.chain_id != expected_chain_id:
        raise ValueError("EVM transaction chain ID does not match expected network")
    if transaction.transaction_type not in (0, 1, 2):
        raise ValueError("Unsupported EVM transaction type")
    if transaction.nonce < 0:
        raise ValueError("EVM nonce must be non-negative")
    canonical_address(transaction.sender, "evm")
    canonical_address(transaction.recipient, "evm")
    if transaction.value_wei < 0:
        raise ValueError("EVM value must be non-negative")
    if transaction.gas_limit <= 0:
        raise ValueError("EVM gas limit must be positive")
    if transaction.max_fee_per_gas <= 0:
        raise ValueError("EVM max fee must be positive")
    if transaction.max_priority_fee_per_gas < 0:
        raise ValueError("EVM priority fee must be non-negative")
    if transaction.approved_fee_limit_wei < 0:
        raise ValueError("Approved fee limit must be non-negative")
    estimated_fee = transaction.gas_limit * transaction.max_fee_per_gas
    if estimated_fee > transaction.approved_fee_limit_wei:
        raise ValueError("EVM transaction exceeds approved fee limit")
    if len(transaction.transaction_digest) != 32:
        raise ValueError("EVM transaction digest must be 32 bytes")
    if transaction.erc20_contract is not None:
        canonical_address(transaction.erc20_contract, "evm")
        if transaction.erc20_amount_base_units is None or transaction.erc20_amount_base_units <= 0:
            raise ValueError("ERC-20 amount must be a positive base-unit integer")
    for address, storage_keys in transaction.access_list:
        canonical_address(address, "evm")
        for storage_key in storage_keys:
            if len(storage_key) != 66 or not storage_key.startswith("0x"):
                raise ValueError("Invalid EVM access-list storage key")
            int(storage_key[2:], 16)

    if not transaction.unsigned_transaction:
        raise ValueError("Unsigned EVM transaction is required")
    parsed = _parse_unsigned_evm_transaction(transaction.unsigned_transaction)
    if parsed["chain_id"] != transaction.chain_id:
        raise ValueError("Unsigned EVM transaction chain ID mismatch")
    if parsed["transaction_type"] != transaction.transaction_type:
        raise ValueError("Unsigned EVM transaction type mismatch")
    if parsed["nonce"] != transaction.nonce:
        raise ValueError("Unsigned EVM nonce mismatch")
    if parsed["sender"] is not None:
        if canonical_address(parsed["sender"], "evm") != canonical_address(
            transaction.sender,
            "evm",
        ):
            raise ValueError("Unsigned EVM sender mismatch")
    if parsed["recipient"] is not None:
        if transaction.erc20_contract is None:
            if canonical_address(parsed["recipient"], "evm") != canonical_address(
                transaction.recipient,
                "evm",
            ):
                raise ValueError("Unsigned EVM recipient mismatch")
    if parsed["value"] != transaction.value_wei:
        raise ValueError("Unsigned EVM value mismatch")
    if parsed["calldata"] != transaction.calldata:
        raise ValueError("Unsigned EVM calldata mismatch")
    if parsed["gas_limit"] != transaction.gas_limit:
        raise ValueError("Unsigned EVM gas limit mismatch")
    if parsed["max_fee"] != transaction.max_fee_per_gas:
        raise ValueError("Unsigned EVM max fee mismatch")
    if parsed["max_priority"] != transaction.max_priority_fee_per_gas:
        raise ValueError("Unsigned EVM priority fee mismatch")

    if transaction.erc20_contract is not None:
        if canonical_address(parsed["recipient"] or "", "evm") != canonical_address(
            transaction.erc20_contract,
            "evm",
        ):
            raise ValueError("Unsigned EVM recipient is not the ERC-20 contract")
        contract, recipient, amount = _decode_erc20_transfer(
            parsed["recipient"],
            parsed["calldata"],
            transaction.erc20_contract,
        )
        if canonical_address(contract, "evm") != canonical_address(
            transaction.erc20_contract,
            "evm",
        ):
            raise ValueError("ERC-20 contract mismatch")
        if canonical_address(recipient, "evm") != canonical_address(
            transaction.recipient,
            "evm",
        ):
            raise ValueError("ERC-20 recipient mismatch")
        if amount != transaction.erc20_amount_base_units:
            raise ValueError("ERC-20 amount mismatch")
    elif parsed["calldata"]:
        raise ValueError("Unknown EVM calldata requires explicit ERC-20 approval")
    digest = hashlib.sha256(transaction.unsigned_transaction).digest()
    if digest != transaction.transaction_digest:
        raise ValueError("Unsigned EVM transaction digest mismatch")


def _int(raw: bytes) -> int:
    return int.from_bytes(raw, "big") if raw else 0


def _address(raw: bytes) -> str | None:
    if not raw:
        return None
    if len(raw) != 20:
        raise ValueError("Invalid RLP EVM address")
    return "0x" + raw.hex()


def _parse_unsigned_evm_transaction(raw: bytes) -> dict[str, object]:
    if raw.startswith(b"\x02"):
        transaction_type = 2
        payload = raw[1:]
        fields = rlp.decode(payload)
        if len(fields) != 9:
            raise ValueError("Malformed EIP-1559 unsigned transaction")
        chain_id, nonce, priority, max_fee, gas, recipient, value, data, access = fields
        if len(access) > 256:
            raise ValueError("EVM access list exceeds strict bound")
        return {
            "chain_id": _int(chain_id),
            "transaction_type": transaction_type,
            "nonce": _int(nonce),
            "sender": None,
            "recipient": _address(recipient),
            "value": _int(value),
            "calldata": bytes(data),
            "gas_limit": _int(gas),
            "max_fee": _int(max_fee),
            "max_priority": _int(priority),
            "access_list": access,
        }
    if raw.startswith(b"\x01"):
        transaction_type = 1
        payload = raw[1:]
        fields = rlp.decode(payload)
        if len(fields) != 8:
            raise ValueError("Malformed EIP-2930 unsigned transaction")
        chain_id, nonce, gas_price, gas, recipient, value, data, access = fields
        if len(access) > 256:
            raise ValueError("EVM access list exceeds strict bound")
        return {
            "chain_id": _int(chain_id),
            "transaction_type": transaction_type,
            "nonce": _int(nonce),
            "sender": None,
            "recipient": _address(recipient),
            "value": _int(value),
            "calldata": bytes(data),
            "gas_limit": _int(gas),
            "max_fee": _int(gas_price),
            "max_priority": 0,
            "access_list": access,
        }
    transaction_type = 0
    fields = rlp.decode(raw)
    if len(fields) != 6:
        raise ValueError("Malformed legacy unsigned transaction")
    nonce, gas_price, gas, recipient, value, data = fields
    return {
        "chain_id": 0,
        "transaction_type": transaction_type,
        "nonce": _int(nonce),
        "sender": None,
        "recipient": _address(recipient),
        "value": _int(value),
        "calldata": bytes(data),
        "gas_limit": _int(gas),
        "max_fee": _int(gas_price),
        "max_priority": 0,
        "access_list": [],
    }


def _decode_erc20_transfer(
    recipient_field: str | None,
    calldata: bytes,
    contract: str,
) -> tuple[str, str, int]:
    if len(calldata) != 68 or calldata[:4] != bytes.fromhex("a9059cbb"):
        raise ValueError("Only canonical ERC-20 transfer calldata is supported")
    recipient, amount = abi_decode(["address", "uint256"], calldata[4:])
    recipient_address = to_checksum_address(recipient)
    if recipient_field is None:
        raise ValueError("ERC-20 transfer is missing recipient")
    return contract, recipient_address, int(amount)


def normalize_evm_signature(signature: bytes) -> tuple[int, bytes, bytes]:
    if len(signature) != 65:
        raise ValueError("EVM signature must contain 65 bytes")
    r = int.from_bytes(signature[:32], "big")
    s = int.from_bytes(signature[32:64], "big")
    recovery_id = signature[64]
    if r <= 0 or s <= 0:
        raise ValueError("Invalid EVM signature scalar")
    low_s_limit = (1 << 256) // 2
    if s > low_s_limit:
        raise ValueError("EVM signature must use a low-S encoding")
    if recovery_id not in (0, 1, 27, 28):
        raise ValueError("Invalid EVM recovery ID")
    return recovery_id % 27, signature[:32], signature[32:64]


def recover_evm_treasury_sender(
    transaction_digest: bytes,
    signature: bytes,
) -> str:
    if len(transaction_digest) != 32:
        raise ValueError("EVM transaction digest must be 32 bytes")
    recovery_id, r, s = normalize_evm_signature(signature)
    recovery_v = recovery_id + 27
    normalized = r + s + bytes([recovery_v])
    try:
        recovered = Account._recover_hash(
            HexBytes(transaction_digest),
            signature=HexBytes(normalized),
        )
    except Exception as exc:
        raise ValueError("Unable to recover EVM Treasury sender") from exc
    return to_checksum_address(recovered)


def validate_solana_transaction(transaction: SolanaTreasuryTransaction) -> None:
    _validate_solana_transaction(transaction, DEVNET_GENESIS_HASH)


def validate_mainnet_solana_transaction(
    transaction: SolanaTreasuryTransaction,
) -> None:
    _validate_solana_transaction(transaction, SOLANA_MAINNET_GENESIS_HASH)


def _validate_solana_transaction(
    transaction: SolanaTreasuryTransaction,
    expected_genesis_hash: str,
) -> None:
    if transaction.genesis_hash != expected_genesis_hash:
        raise ValueError("Solana transaction genesis hash does not match expected network")
    if not transaction.serialized_message:
        raise ValueError("Solana serialized message is required")
    try:
        if len(base58.b58decode(transaction.recent_blockhash)) != 32:
            raise ValueError("Solana blockhash must decode to 32 bytes")
    except Exception as exc:
        raise ValueError("Invalid Solana blockhash encoding") from exc
    if transaction.compute_unit_limit <= 0:
        raise ValueError("Solana compute-unit limit must be positive")
    if transaction.approved_fee_lamports < 0:
        raise ValueError("Solana approved fee limit must be non-negative")
    if transaction.amount_base_units <= 0:
        raise ValueError("Solana base-unit amount must be positive")
    canonical_address(transaction.source_ata, "solana")
    canonical_address(transaction.destination_ata, "solana")
    canonical_address(transaction.token_mint, "solana")
    canonical_address(transaction.fee_payer, "solana")
    mint = Pubkey.from_string(transaction.token_mint)
    if transaction.source_owner is not None:
        source_owner = Pubkey.from_string(transaction.source_owner)
        expected_source = str(get_associated_token_address(source_owner, mint))
        if expected_source != transaction.source_ata:
            raise ValueError("Solana source ATA derivation mismatch")
    if transaction.destination_owner is not None:
        destination_owner = Pubkey.from_string(transaction.destination_owner)
        expected_destination = str(get_associated_token_address(destination_owner, mint))
        if expected_destination != transaction.destination_ata:
            raise ValueError("Solana destination ATA derivation mismatch")
    for program_id in transaction.program_ids:
        canonical_address(program_id, "solana")
    for account_meta in transaction.account_metas:
        canonical_address(account_meta, "solana")
    if transaction.durable_nonce is not None:
        try:
            if len(base58.b58decode(transaction.durable_nonce)) != 32:
                raise ValueError("Solana durable nonce must decode to 32 bytes")
        except Exception as exc:
            raise ValueError("Invalid Solana durable nonce encoding") from exc

    try:
        message = Message.from_bytes(transaction.serialized_message)
    except Exception as exc:
        raise ValueError("Malformed Solana serialized message") from exc

    if str(message.recent_blockhash) != transaction.recent_blockhash:
        raise ValueError("Serialized Solana message blockhash mismatch")

    account_keys = [str(pubkey) for pubkey in message.account_keys]
    if len(account_keys) != len(set(account_keys)):
        raise ValueError("Duplicate Solana account keys are unsupported")
    if not transaction.account_metas or len(transaction.account_metas) != len(account_keys):
        raise ValueError("Solana account metas do not match serialized message")
    if tuple(account_keys) != transaction.account_metas:
        raise ValueError("Solana account metas have wrong exact ordering")

    allowed_programs = {
        COMPUTE_BUDGET_PROGRAM_ID,
        TOKEN_PROGRAM_ID,
    }
    transfer_checked_seen = False
    transfer_checked_count = 0
    compute_unit_limit = None
    compute_unit_price = 0
    for instruction in message.instructions:
        if instruction.program_id_index >= len(account_keys):
            raise ValueError("Invalid Solana program ID index")
        program_id = account_keys[instruction.program_id_index]
        if program_id not in allowed_programs:
            raise ValueError("Unknown or unsupported Solana program instruction")

        if program_id == COMPUTE_BUDGET_PROGRAM_ID:
            data = bytes(instruction.data)
            if not data:
                raise ValueError("Malformed Solana compute budget instruction")
            discriminator = data[0]
            if discriminator == 2:
                if len(data) != 5:
                    raise ValueError("Malformed set-compute-unit-limit instruction")
                compute_unit_limit = int.from_bytes(data[1:5], "little")
            elif discriminator == 3:
                if len(data) != 9:
                    raise ValueError("Malformed set-compute-unit-price instruction")
                compute_unit_price = int.from_bytes(data[1:9], "little")
                if (
                    transaction.compute_unit_price_micro_lamports is not None
                    and compute_unit_price
                    != transaction.compute_unit_price_micro_lamports
                ):
                    raise ValueError("Solana compute-unit price mismatch")
            else:
                raise ValueError("Unsupported Solana compute budget instruction")

        elif program_id == ASSOCIATED_TOKEN_PROGRAM_ID:
            raise ValueError("ATA creation instructions are not supported")

        elif program_id == TOKEN_PROGRAM_ID:
            transfer_checked_count += 1
            if transfer_checked_count != 1:
                raise ValueError("Exactly one Solana transfer-checked instruction is allowed")
            data = bytes(instruction.data)
            if len(data) != 10 or data[0] != 12:
                raise ValueError("Only SPL transfer-checked instructions are supported")
            amount = int.from_bytes(data[1:9], "little")
            decimals = data[9]
            if decimals != 6:
                raise ValueError("Only six-decimal USDT transfer messages are supported")
            if amount != transaction.amount_base_units:
                raise ValueError("Solana transfer amount mismatch")
            indexes = list(instruction.accounts)
            if len(indexes) != 4:
                raise ValueError("Malformed SPL transfer-checked account metas")
            source, mint, destination, _authority = (
                account_keys[index] for index in indexes
            )
            if source != transaction.source_ata:
                raise ValueError("Solana source ATA mismatch")
            if destination != transaction.destination_ata:
                raise ValueError("Solana destination ATA mismatch")
            if mint != transaction.token_mint:
                raise ValueError("Solana token mint mismatch")
            transfer_checked_seen = True

    if not transfer_checked_seen:
        raise ValueError("Serialized Solana message lacks transfer-checked instruction")
    if compute_unit_limit is not None:
        if compute_unit_limit != transaction.compute_unit_limit:
            raise ValueError("Solana compute-unit limit mismatch")
    else:
        raise ValueError("Solana compute-unit limit instruction is required")
    estimated_priority_fee = (
        transaction.compute_unit_limit * compute_unit_price
    ) // 1_000_000
    if estimated_priority_fee > transaction.approved_fee_lamports:
        raise ValueError("Solana priority fee exceeds approved ceiling")


def verify_solana_ed25519_signature(
    public_key: bytes,
    serialized_message: bytes,
    signature: bytes,
) -> bool:
    if len(public_key) != 32:
        raise ValueError("Solana Ed25519 public key must be 32 bytes")
    if len(signature) != 64:
        raise ValueError("Solana Ed25519 signature must be 64 bytes")
    try:
        from nacl.signing import VerifyKey

        return VerifyKey(public_key).verify(serialized_message, signature) is not None
    except Exception:
        return False
