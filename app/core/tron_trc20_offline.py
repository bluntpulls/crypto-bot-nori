from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from uuid import UUID

from google.protobuf.message import DecodeError, Message
from tronpy import proto
from tronpy.abi import trx_abi
from tronpy.keys import (
    to_hex_address,
    to_raw_address,
    to_tvm_address,
)
from tronpy.proto import tron_pb2

from app.services.tron_wallet import validate_tron_address

USDT_FEE_BASE_UNITS = 20_000_000
USDT_FEE_POLICY_VERSION = "stage2.5.2-usdt20-min40usdt-v2"
MINIMUM_PRINCIPAL_USD = Decimal("40")
TRANSFER_SELECTOR = bytes.fromhex("a9059cbb")
TRIGGER_SMART_CONTRACT_TYPE = (
    tron_pb2.Transaction.Contract.DESCRIPTOR.fields_by_name["type"]
    .enum_type.values_by_name["TriggerSmartContract"]
    .number
)
TRIGGER_SMART_CONTRACT_TYPE_URL = "type.googleapis.com/protocol.TriggerSmartContract"
PAYOUT_MEMO_PREFIX = b"NORI-FEE-PAYOUT-V1:"
# Protobuf tag and length bytes plus one fixed 65-byte TRON signature.
TRON_SIGNATURE_ENVELOPE_BYTES = 67
MAX_TRON_SIGNATURE_COUNT = 16


class TronTrc20ValidationError(ValueError):
    """Raised when an offline TRC-20 payout transaction fails closed validation."""


class TronNetworkIdentity(str, Enum):
    SHASTA = "tron_shasta"
    MAINNET = "tron_mainnet"


@dataclass(frozen=True)
class TronNetworkConfig:
    identity: TronNetworkIdentity
    network_key: str
    is_testnet: bool
    usdt_contract_address: str
    token_allowlist_version: str


@dataclass(frozen=True)
class TronPayoutPolicy:
    resource_policy_version: str
    allowlisted_token_contract_addresses: frozenset[str]
    allowed_destination_version_ids: frozenset[UUID]
    trusted_estimator_id: str
    contract_fee_limit_sun: int
    total_fee_ceiling_sun: int
    max_non_energy_fee_sun: int
    required_signature_count: int
    max_energy_required: int
    max_bandwidth_required: int
    max_resource_estimate_age_ms: int
    max_reference_block_age_ms: int
    max_transaction_lifetime_ms: int
    max_clock_skew_ms: int


@dataclass(frozen=True)
class FeePayoutIntentSnapshot:
    payout_id: UUID
    fee_assessment_id: UUID
    operation_id: UUID
    destination_version_id: UUID
    fee_assessment_status: str
    operation_status: str
    quote_status: str
    payout_status: str
    outbox_status: str
    principal_usd_amount: Decimal
    fee_amount_base_units: int
    payout_amount_base_units: int
    fee_policy_version: str
    destination_exchange: str
    destination_status: str
    destination_network_key: str
    destination_is_testnet: bool
    destination_symbol: str
    destination_kind: str
    destination_decimals: int
    destination_address: str
    destination_token_contract_address: str


@dataclass(frozen=True)
class TreasurySenderSnapshot:
    treasury_account_id: UUID
    address: str


@dataclass(frozen=True)
class TronResourceEstimate:
    estimator_id: str
    scope_fingerprint: bytes
    observed_at_ms: int
    expires_at_ms: int
    energy_required: int
    bandwidth_required: int
    energy_fee_sun: int
    bandwidth_fee_sun: int
    other_fee_sun: int


@dataclass(frozen=True)
class TronTransactionWindow:
    reference_block_id_hex: str
    reference_block_timestamp_ms: int
    timestamp_ms: int
    expiration_ms: int


@dataclass(frozen=True)
class OfflineTronTransferRequest:
    payout: FeePayoutIntentSnapshot
    sender: TreasurySenderSnapshot
    network: TronNetworkConfig
    policy: TronPayoutPolicy
    resource_estimate: TronResourceEstimate
    transaction_window: TronTransactionWindow
    available_energy: int
    available_bandwidth: int
    available_trx_balance_sun: int
    validation_time_ms: int


@dataclass(frozen=True)
class OfflineTronTransferValidation:
    payout_id: UUID
    transaction_bytes: bytes
    calldata: bytes
    payout_binding_fingerprint: str
    resource_scope_fingerprint: str
    transaction_id: str
    transaction_fingerprint: str
    estimated_trx_fee_sun: int
    contract_fee_limit_sun: int
    minimum_signed_transaction_size_bytes: int
    network_identity: TronNetworkIdentity
    token_contract_identity_verified: bool = False
    destination_provenance_verified: bool = False
    network_identity_verified: bool = False
    execution_eligible: bool = False


def compute_payout_binding_fingerprint(request: OfflineTronTransferRequest) -> bytes:
    payout = request.payout
    sender = request.sender
    network = request.network
    policy = request.policy
    sender_address = _canonical_address(sender.address, "Treasury sender")
    destination_address = _canonical_address(payout.destination_address, "payout destination")
    token_address = _canonical_address(network.usdt_contract_address, "USDT contract")

    fields = (
        payout.payout_id.bytes,
        payout.fee_assessment_id.bytes,
        payout.operation_id.bytes,
        payout.destination_version_id.bytes,
        _encode_text(payout.fee_assessment_status),
        _encode_text(payout.operation_status),
        _encode_text(payout.quote_status),
        _encode_text(payout.payout_status),
        _encode_text(payout.outbox_status),
        _encode_text(_canonical_decimal(payout.principal_usd_amount)),
        _uint_bytes(payout.fee_amount_base_units, "fee amount", 32),
        _uint_bytes(payout.payout_amount_base_units, "payout amount", 32),
        _encode_text(payout.fee_policy_version),
        _encode_text(payout.destination_exchange),
        _encode_text(payout.destination_status),
        _encode_text(payout.destination_network_key),
        b"\x01" if payout.destination_is_testnet is True else b"\x00",
        _encode_text(payout.destination_symbol),
        _encode_text(payout.destination_kind),
        _uint_bytes(payout.destination_decimals, "destination decimals", 8),
        to_raw_address(destination_address),
        _encode_text(payout.destination_token_contract_address),
        sender.treasury_account_id.bytes,
        to_raw_address(sender_address),
        _encode_text(
            network.identity.value
            if isinstance(network.identity, TronNetworkIdentity)
            else str(network.identity)
        ),
        _encode_text(network.network_key),
        b"\x01" if network.is_testnet is True else b"\x00",
        to_raw_address(token_address),
        _encode_text(network.token_allowlist_version),
        _encode_text(policy.resource_policy_version),
        _uint_bytes(policy.contract_fee_limit_sun, "contract fee limit", 8),
        _uint_bytes(policy.total_fee_ceiling_sun, "total fee ceiling", 8),
        _uint_bytes(policy.max_non_energy_fee_sun, "non-Energy fee ceiling", 8),
    )
    payload = b"".join(_length_prefix(field) for field in fields)
    return hashlib.sha256(b"nori:fee-payout-binding:v1\x00" + payload).digest()


def compute_resource_scope_fingerprint(request: OfflineTronTransferRequest) -> bytes:
    binding = compute_payout_binding_fingerprint(request)
    fields = (
        binding,
        _encode_text(
            request.network.identity.value
            if isinstance(request.network.identity, TronNetworkIdentity)
            else str(request.network.identity)
        ),
        _encode_text(request.policy.resource_policy_version),
        _encode_text(request.policy.trusted_estimator_id),
        _uint_bytes(request.payout.payout_amount_base_units, "payout amount", 32),
        _uint_bytes(request.policy.max_energy_required, "maximum Energy", 8),
        _uint_bytes(request.policy.max_bandwidth_required, "maximum Bandwidth", 8),
        _uint_bytes(
            request.policy.max_resource_estimate_age_ms,
            "maximum estimate age",
            8,
        ),
        _uint_bytes(
            request.policy.max_reference_block_age_ms,
            "maximum reference block age",
            8,
        ),
        _uint_bytes(
            request.policy.max_transaction_lifetime_ms,
            "maximum transaction lifetime",
            8,
        ),
        _uint_bytes(request.policy.max_clock_skew_ms, "maximum clock skew", 8),
        _uint_bytes(
            request.policy.required_signature_count,
            "required signature count",
            1,
        ),
    )
    payload = b"".join(_length_prefix(field) for field in fields)
    return hashlib.sha256(b"nori:tron-resource-scope:v1\x00" + payload).digest()


def create_unsigned_trc20_transfer(
    request: OfflineTronTransferRequest,
) -> OfflineTronTransferValidation:
    prepared = _validate_request(request)
    transaction_bytes = _serialize_unsigned_transaction(request, prepared)
    return validate_unsigned_trc20_transfer(transaction_bytes, request)


def validate_unsigned_trc20_transfer(
    transaction_bytes: bytes,
    request: OfflineTronTransferRequest,
) -> OfflineTronTransferValidation:
    prepared = _validate_request(request)
    if not isinstance(transaction_bytes, bytes) or not transaction_bytes:
        raise TronTrc20ValidationError("Serialized transaction must be non-empty bytes")

    transaction = tron_pb2.Transaction()
    try:
        transaction.ParseFromString(transaction_bytes)
    except DecodeError as exc:
        raise TronTrc20ValidationError("Serialized transaction is malformed") from exc

    _reject_unknown_fields(transaction, "transaction")
    if not transaction.HasField("raw_data"):
        raise TronTrc20ValidationError("Transaction has no raw data")
    if transaction.signature:
        raise TronTrc20ValidationError("Signed transactions are not accepted")
    if not transaction.raw_data.contract:
        raise TronTrc20ValidationError("Transaction has no contract")
    if len(transaction.raw_data.contract) != 1:
        raise TronTrc20ValidationError("Exactly one TRC-20 transfer contract is required")

    _reject_unknown_fields(transaction.raw_data, "raw transaction data")
    contract = transaction.raw_data.contract[0]
    _reject_unknown_fields(contract, "contract")
    if contract.type != TRIGGER_SMART_CONTRACT_TYPE:
        raise TronTrc20ValidationError("Unsupported TRON contract type")
    if contract.Permission_id != 0:
        raise TronTrc20ValidationError("Non-default permission IDs are unsupported")
    if contract.provider or contract.ContractName:
        raise TronTrc20ValidationError("Unsupported contract metadata")
    if contract.parameter.type_url != TRIGGER_SMART_CONTRACT_TYPE_URL:
        raise TronTrc20ValidationError("Unsupported smart-contract parameter type")

    trigger = tron_pb2.TriggerSmartContract()
    try:
        if not contract.parameter.Unpack(trigger):
            raise TronTrc20ValidationError("Smart-contract parameter cannot be decoded")
    except DecodeError as exc:
        raise TronTrc20ValidationError("Smart-contract parameter is malformed") from exc
    _reject_unknown_fields(trigger, "smart-contract parameter")
    if trigger.owner_address != prepared.sender_raw:
        raise TronTrc20ValidationError("Transaction sender does not match Treasury account")
    if trigger.contract_address != prepared.token_raw:
        raise TronTrc20ValidationError("Transaction contract is not the allowlisted USDT contract")
    if trigger.call_value != 0 or trigger.call_token_value != 0 or trigger.token_id != 0:
        raise TronTrc20ValidationError("Native TRX and TRC-10 values are unsupported")
    if trigger.data != prepared.calldata:
        raise TronTrc20ValidationError("Transaction calldata does not match the payout")
    _validate_transfer_calldata(trigger.data, prepared.destination_tvm)
    if transaction.raw_data.data != prepared.memo:
        raise TronTrc20ValidationError("Payout binding memo does not match this payout")

    expected_bytes = _serialize_unsigned_transaction(request, prepared)
    if transaction_bytes != transaction.SerializeToString(deterministic=True):
        raise TronTrc20ValidationError("Transaction protobuf encoding is noncanonical")
    if transaction_bytes != expected_bytes:
        raise TronTrc20ValidationError(
            "Transaction payload does not match the immutable payout binding"
        )

    minimum_signed_transaction_size = (
        len(transaction_bytes)
        + request.policy.required_signature_count * TRON_SIGNATURE_ENVELOPE_BYTES
    )
    estimate = request.resource_estimate
    if estimate.bandwidth_required < minimum_signed_transaction_size:
        raise TronTrc20ValidationError(
            "Bandwidth estimate does not cover the configured signed transaction envelope"
        )
    estimated_fee = estimate.energy_fee_sun + estimate.bandwidth_fee_sun + estimate.other_fee_sun
    raw_data = _raw_data_mapping(request, prepared)
    transaction_id = proto.calculate_txid_from_raw_data(raw_data)
    transaction_fingerprint = hashlib.sha256(
        b"nori:unsigned-trc20-transaction:v1\x00" + transaction_bytes
    ).hexdigest()

    return OfflineTronTransferValidation(
        payout_id=request.payout.payout_id,
        transaction_bytes=transaction_bytes,
        calldata=prepared.calldata,
        payout_binding_fingerprint=prepared.binding_fingerprint.hex(),
        resource_scope_fingerprint=prepared.scope_fingerprint.hex(),
        transaction_id=transaction_id,
        transaction_fingerprint=transaction_fingerprint,
        estimated_trx_fee_sun=estimated_fee,
        contract_fee_limit_sun=request.policy.contract_fee_limit_sun,
        minimum_signed_transaction_size_bytes=minimum_signed_transaction_size,
        network_identity=request.network.identity,
    )


@dataclass(frozen=True)
class _PreparedTransfer:
    sender_raw: bytes
    destination_tvm: bytes
    token_raw: bytes
    calldata: bytes
    memo: bytes
    binding_fingerprint: bytes
    scope_fingerprint: bytes


def _validate_request(request: OfflineTronTransferRequest) -> _PreparedTransfer:
    if not isinstance(request, OfflineTronTransferRequest):
        raise TronTrc20ValidationError("A typed offline payout request is required")
    if (
        not isinstance(request.payout, FeePayoutIntentSnapshot)
        or not isinstance(request.sender, TreasurySenderSnapshot)
        or not isinstance(request.network, TronNetworkConfig)
        or not isinstance(request.policy, TronPayoutPolicy)
        or not isinstance(request.resource_estimate, TronResourceEstimate)
        or not isinstance(request.transaction_window, TronTransactionWindow)
    ):
        raise TronTrc20ValidationError("Payout request contains an invalid typed component")
    payout = request.payout
    network = request.network
    policy = request.policy
    estimate = request.resource_estimate
    timing = request.transaction_window

    if any(
        not isinstance(value, UUID)
        for value in (
            payout.payout_id,
            payout.fee_assessment_id,
            payout.operation_id,
            payout.destination_version_id,
            request.sender.treasury_account_id,
        )
    ):
        raise TronTrc20ValidationError("Payout and Treasury identities must be UUIDs")
    if not isinstance(network.identity, TronNetworkIdentity):
        raise TronTrc20ValidationError("Unknown TRON network identity")
    if (
        network.identity is not TronNetworkIdentity.SHASTA
        or network.network_key != TronNetworkIdentity.SHASTA.value
        or network.is_testnet is not True
    ):
        raise TronTrc20ValidationError("Only explicitly configured TRON Shasta is accepted")
    if not isinstance(network.token_allowlist_version, str) or not network.token_allowlist_version:
        raise TronTrc20ValidationError("A versioned token allowlist is required")
    if not isinstance(policy.resource_policy_version, str) or not policy.resource_policy_version:
        raise TronTrc20ValidationError("A versioned resource policy is required")
    if not isinstance(policy.trusted_estimator_id, str) or not policy.trusted_estimator_id:
        raise TronTrc20ValidationError("A trusted resource estimator identity is required")
    _validate_policy(policy)
    if not policy.allowed_destination_version_ids:
        raise TronTrc20ValidationError("No destination versions are approved by policy")
    if payout.destination_version_id not in policy.allowed_destination_version_ids:
        raise TronTrc20ValidationError("Payout destination version is not policy-approved")

    if payout.fee_assessment_status != "accrued":
        raise TronTrc20ValidationError("Fee assessment is not accrued")
    if payout.operation_status != "succeeded":
        raise TronTrc20ValidationError("Originating operation is not successful")
    if payout.quote_status != "confirmed":
        raise TronTrc20ValidationError("Originating quote is not confirmed")
    if payout.payout_status != "queued":
        raise TronTrc20ValidationError("Payout is not queued")
    if payout.outbox_status != "blocked":
        raise TronTrc20ValidationError("Payout outbox must remain blocked")
    if type(payout.principal_usd_amount) is not Decimal:
        raise TronTrc20ValidationError("Principal USD amount must be an exact Decimal")
    if not payout.principal_usd_amount.is_finite():
        raise TronTrc20ValidationError("Principal USD amount must be finite")
    if payout.principal_usd_amount < MINIMUM_PRINCIPAL_USD:
        raise TronTrc20ValidationError("Principal is below the USD-equivalent minimum")
    if payout.fee_policy_version != USDT_FEE_POLICY_VERSION:
        raise TronTrc20ValidationError("Fee policy version is not approved")
    if _require_uint(payout.fee_amount_base_units, "fee amount", 32) != USDT_FEE_BASE_UNITS:
        raise TronTrc20ValidationError("Fee assessment amount is not exactly 20 USDT")
    if _require_uint(payout.payout_amount_base_units, "payout amount", 32) != USDT_FEE_BASE_UNITS:
        raise TronTrc20ValidationError("Payout amount is not exactly 20 USDT")
    if (
        payout.destination_exchange != "bingx"
        or payout.destination_status != "active"
        or payout.destination_network_key != TronNetworkIdentity.SHASTA.value
        or payout.destination_is_testnet is not True
        or payout.destination_symbol != "USDT"
        or payout.destination_kind != "trc20"
        or payout.destination_decimals != 6
    ):
        raise TronTrc20ValidationError(
            "Payout destination is not an active BingX Shasta USDT TRC-20 record"
        )

    sender_address = _canonical_address(request.sender.address, "Treasury sender")
    destination_address = _canonical_address(payout.destination_address, "payout destination")
    token_address = _canonical_address(network.usdt_contract_address, "USDT contract")
    destination_token_address = _canonical_address(
        payout.destination_token_contract_address, "destination USDT contract"
    )
    if destination_token_address != token_address:
        raise TronTrc20ValidationError("Payout token contract does not match Shasta config")
    if token_address not in policy.allowlisted_token_contract_addresses:
        raise TronTrc20ValidationError("USDT contract is not in the versioned allowlist")
    if request.payout.destination_version_id not in policy.allowed_destination_version_ids:
        raise TronTrc20ValidationError("Destination version is not policy-approved")

    available_energy = _require_uint(request.available_energy, "available Energy", 64)
    available_bandwidth = _require_uint(request.available_bandwidth, "available Bandwidth", 64)
    available_trx = _require_uint(request.available_trx_balance_sun, "available TRX balance", 64)
    validation_time = _require_uint(request.validation_time_ms, "validation time", 63)
    if available_energy < _require_uint(estimate.energy_required, "required Energy", 64):
        raise TronTrc20ValidationError("Insufficient available Energy")
    if available_bandwidth < _require_uint(estimate.bandwidth_required, "required Bandwidth", 64):
        raise TronTrc20ValidationError("Insufficient available Bandwidth")
    if available_trx < policy.total_fee_ceiling_sun:
        raise TronTrc20ValidationError("TRX balance is below the approved total fee ceiling")

    if estimate.estimator_id != policy.trusted_estimator_id:
        raise TronTrc20ValidationError("Resource estimate is from an untrusted estimator")
    observed_at = _require_uint(estimate.observed_at_ms, "estimate time", 63)
    expires_at = _require_uint(estimate.expires_at_ms, "estimate expiry", 63)
    if (
        observed_at > validation_time
        or validation_time - observed_at > policy.max_resource_estimate_age_ms
    ):
        raise TronTrc20ValidationError("Resource estimate is stale or from the future")
    if expires_at <= validation_time or expires_at <= observed_at:
        raise TronTrc20ValidationError("Resource estimate has expired")
    energy_required = _require_uint(estimate.energy_required, "required Energy", 64)
    bandwidth_required = _require_uint(estimate.bandwidth_required, "required Bandwidth", 64)
    energy_fee = _require_uint(estimate.energy_fee_sun, "estimated Energy fee", 63)
    bandwidth_fee = _require_uint(estimate.bandwidth_fee_sun, "estimated Bandwidth fee", 63)
    other_fee = _require_uint(estimate.other_fee_sun, "estimated other fees", 63)
    if energy_required > policy.max_energy_required:
        raise TronTrc20ValidationError("Energy requirement exceeds policy")
    if bandwidth_required > policy.max_bandwidth_required:
        raise TronTrc20ValidationError("Bandwidth requirement exceeds policy")
    if energy_fee > policy.contract_fee_limit_sun:
        raise TronTrc20ValidationError("Estimated Energy fee exceeds the contract fee limit")
    if bandwidth_fee + other_fee > policy.max_non_energy_fee_sun:
        raise TronTrc20ValidationError(
            "Estimated non-Energy fees exceed the non-Energy fee ceiling"
        )
    if energy_fee + bandwidth_fee + other_fee > policy.total_fee_ceiling_sun:
        raise TronTrc20ValidationError("Estimated TRX fees exceed the total fee ceiling")

    ref_block_id = timing.reference_block_id_hex
    if not isinstance(ref_block_id, str) or re.fullmatch(r"[0-9a-f]{64}", ref_block_id) is None:
        raise TronTrc20ValidationError(
            "Reference block ID must be 32 canonical lowercase-hex bytes"
        )
    if bytes.fromhex(ref_block_id) == b"\x00" * 32:
        raise TronTrc20ValidationError("Reference block ID cannot be all zeroes")
    reference_block_timestamp = _require_uint(
        timing.reference_block_timestamp_ms, "reference block timestamp", 63
    )
    timestamp = _require_uint(timing.timestamp_ms, "transaction timestamp", 63)
    expiration = _require_uint(timing.expiration_ms, "transaction expiration", 63)
    if abs(timestamp - validation_time) > policy.max_clock_skew_ms:
        raise TronTrc20ValidationError("Transaction timestamp is outside the clock-skew policy")
    if (
        reference_block_timestamp > validation_time + policy.max_clock_skew_ms
        or validation_time - min(reference_block_timestamp, validation_time)
        > policy.max_reference_block_age_ms
    ):
        raise TronTrc20ValidationError("Reference block is stale or in the future")
    if timestamp + policy.max_clock_skew_ms < reference_block_timestamp:
        raise TronTrc20ValidationError("Transaction timestamp predates the reference block")
    if expiration <= timestamp:
        raise TronTrc20ValidationError("Transaction expiration must follow its timestamp")
    if expiration - timestamp > policy.max_transaction_lifetime_ms:
        raise TronTrc20ValidationError("Transaction lifetime exceeds policy")

    binding_fingerprint = compute_payout_binding_fingerprint(request)
    scope_fingerprint = compute_resource_scope_fingerprint(request)
    if not isinstance(estimate.scope_fingerprint, bytes) or (
        estimate.scope_fingerprint != scope_fingerprint
    ):
        raise TronTrc20ValidationError("Resource estimate does not bind to this payout")
    calldata = TRANSFER_SELECTOR + trx_abi.encode_single(
        "(address,uint256)",
        [destination_address, payout.payout_amount_base_units],
    )
    _validate_transfer_calldata(calldata, to_tvm_address(destination_address))
    memo = PAYOUT_MEMO_PREFIX + binding_fingerprint
    if len(memo) > 256:
        raise TronTrc20ValidationError("Payout binding memo exceeds the supported bound")

    return _PreparedTransfer(
        sender_raw=to_raw_address(sender_address),
        destination_tvm=to_tvm_address(destination_address),
        token_raw=to_raw_address(token_address),
        calldata=calldata,
        memo=memo,
        binding_fingerprint=binding_fingerprint,
        scope_fingerprint=scope_fingerprint,
    )


def _validate_policy(policy: TronPayoutPolicy) -> None:
    if not isinstance(policy.allowlisted_token_contract_addresses, frozenset):
        raise TronTrc20ValidationError("Token contract allowlist must be immutable")
    if not isinstance(policy.allowed_destination_version_ids, frozenset):
        raise TronTrc20ValidationError("Approved destination versions must be immutable")
    if any(
        not isinstance(destination_id, UUID)
        for destination_id in policy.allowed_destination_version_ids
    ):
        raise TronTrc20ValidationError("Approved destination identities must be UUIDs")
    if not policy.allowlisted_token_contract_addresses:
        raise TronTrc20ValidationError("Token contract allowlist is empty")
    for field_name in (
        "contract_fee_limit_sun",
        "total_fee_ceiling_sun",
        "required_signature_count",
        "max_energy_required",
        "max_bandwidth_required",
        "max_resource_estimate_age_ms",
        "max_reference_block_age_ms",
        "max_transaction_lifetime_ms",
    ):
        _require_uint(getattr(policy, field_name), field_name, 63, minimum=1)
    _require_uint(policy.max_non_energy_fee_sun, "non-Energy fee ceiling", 63)
    if policy.contract_fee_limit_sun + policy.max_non_energy_fee_sun > policy.total_fee_ceiling_sun:
        raise TronTrc20ValidationError(
            "Energy and non-Energy fee ceilings exceed the total fee ceiling"
        )
    if policy.required_signature_count > MAX_TRON_SIGNATURE_COUNT:
        raise TronTrc20ValidationError("Required signature count exceeds policy bounds")
    _require_uint(policy.max_clock_skew_ms, "maximum clock skew", 63)
    for contract in policy.allowlisted_token_contract_addresses:
        _canonical_address(contract, "allowlisted token contract")


def _validate_transfer_calldata(calldata: bytes, expected_recipient: bytes) -> None:
    if not isinstance(calldata, bytes) or len(calldata) != 68:
        raise TronTrc20ValidationError("TRC-20 transfer calldata must be exactly 68 bytes")
    if calldata[:4] != TRANSFER_SELECTOR:
        raise TronTrc20ValidationError("Only transfer(address,uint256) is supported")
    recipient_word = calldata[4:36]
    amount_word = calldata[36:68]
    if recipient_word[:12] != b"\x00" * 12:
        raise TronTrc20ValidationError("Transfer recipient is not canonically ABI encoded")
    if recipient_word[12:] != expected_recipient:
        raise TronTrc20ValidationError("Transfer recipient does not match payout destination")
    if int.from_bytes(amount_word, "big") != USDT_FEE_BASE_UNITS:
        raise TronTrc20ValidationError("Transfer amount is not exactly 20 USDT")


def _serialize_unsigned_transaction(
    request: OfflineTronTransferRequest,
    prepared: _PreparedTransfer,
) -> bytes:
    raw_data = proto.calculate_raw_data_hex(_raw_data_mapping(request, prepared))
    transaction = tron_pb2.Transaction()
    transaction.raw_data.ParseFromString(bytes.fromhex(raw_data))
    return transaction.SerializeToString(deterministic=True)


def _raw_data_mapping(
    request: OfflineTronTransferRequest,
    prepared: _PreparedTransfer,
) -> dict[str, object]:
    reference_block_id = bytes.fromhex(request.transaction_window.reference_block_id_hex)
    return {
        "ref_block_bytes": reference_block_id[6:8].hex(),
        "ref_block_hash": reference_block_id[8:16].hex(),
        "expiration": request.transaction_window.expiration_ms,
        "timestamp": request.transaction_window.timestamp_ms,
        "fee_limit": request.policy.contract_fee_limit_sun,
        "data": prepared.memo.hex(),
        "contract": [
            {
                "type": "TriggerSmartContract",
                "parameter": {
                    "type_url": TRIGGER_SMART_CONTRACT_TYPE_URL,
                    "value": {
                        "owner_address": to_hex_address(request.sender.address),
                        "contract_address": to_hex_address(request.network.usdt_contract_address),
                        "data": prepared.calldata.hex(),
                        "call_value": 0,
                        "call_token_value": 0,
                        "token_id": 0,
                    },
                },
            }
        ],
    }


def _canonical_address(address: str, field_name: str) -> str:
    if not isinstance(address, str):
        raise TronTrc20ValidationError(f"{field_name} must be a Base58Check address")
    try:
        canonical = validate_tron_address(address)
        raw_address = to_raw_address(canonical)
    except (TypeError, ValueError) as exc:
        raise TronTrc20ValidationError(f"{field_name} is not a canonical TRON address") from exc
    if canonical != address or len(raw_address) != 21 or raw_address[0] != 0x41:
        raise TronTrc20ValidationError(f"{field_name} is not a canonical TRON address")
    return canonical


def _canonical_decimal(value: Decimal) -> str:
    if type(value) is not Decimal or not value.is_finite():
        raise TronTrc20ValidationError("USD amounts must be finite Decimal values")
    exponent = value.as_tuple().exponent
    if abs(value) >= Decimal("1e18") or not isinstance(exponent, int) or exponent < -18:
        raise TronTrc20ValidationError("USD amount exceeds the supported decimal bounds")
    return format(value.normalize(), "f")


def _encode_text(value: str) -> bytes:
    if not isinstance(value, str):
        raise TronTrc20ValidationError("Fingerprint text fields must be strings")
    encoded = value.encode("utf-8")
    if len(encoded) > 4096:
        raise TronTrc20ValidationError("Fingerprint text field exceeds its bound")
    return encoded


def _length_prefix(value: bytes) -> bytes:
    if len(value) > 0xFFFFFFFF:
        raise TronTrc20ValidationError("Fingerprint field exceeds its bound")
    return len(value).to_bytes(4, "big") + value


def _uint_bytes(
    value: int,
    field_name: str,
    width: int,
) -> bytes:
    integer = _require_uint(value, field_name, width * 8)
    return integer.to_bytes(width, "big")


def _require_uint(
    value: int,
    field_name: str,
    bits: int,
    *,
    minimum: int = 0,
) -> int:
    if type(value) is not int or value < minimum or value >= 1 << bits:
        raise TronTrc20ValidationError(f"{field_name} must be an unsigned {bits}-bit integer")
    return value


def _reject_unknown_fields(message: Message, field_name: str) -> None:
    serialized = message.SerializeToString(deterministic=True)
    clone = message.__class__()
    clone.ParseFromString(serialized)
    clone.DiscardUnknownFields()
    if clone.SerializeToString(deterministic=True) != serialized:
        raise TronTrc20ValidationError(f"Unknown protobuf fields in {field_name}")
