from __future__ import annotations

from collections.abc import Callable
from copy import copy
from dataclasses import replace
from decimal import Decimal
from uuid import UUID

import pytest
from tronpy.abi import trx_abi
from tronpy.keys import to_base58check_address, to_tvm_address
from tronpy.proto import tron_pb2

from app.core.tron_trc20_offline import (
    PAYOUT_MEMO_PREFIX,
    USDT_FEE_BASE_UNITS,
    USDT_FEE_POLICY_VERSION,
    FeePayoutIntentSnapshot,
    OfflineTronTransferRequest,
    TreasurySenderSnapshot,
    TronNetworkConfig,
    TronNetworkIdentity,
    TronPayoutPolicy,
    TronResourceEstimate,
    TronTransactionWindow,
    TronTrc20ValidationError,
    compute_resource_scope_fingerprint,
    create_unsigned_trc20_transfer,
    validate_unsigned_trc20_transfer,
)
from app.services.transfer_quote_service import POLICY_VERSION


def _address(index: int) -> str:
    return to_base58check_address(b"\x41" + index.to_bytes(20, "big"))


def _replace_runtime_field[T](instance: T, field: str, value: object) -> T:
    copied = copy(instance)
    object.__setattr__(copied, field, value)
    return copied


def _request() -> OfflineTronTransferRequest:
    payout_id = UUID(int=1)
    destination_version_id = UUID(int=2)
    token_address = _address(3)
    payout = FeePayoutIntentSnapshot(
        payout_id=payout_id,
        fee_assessment_id=UUID(int=4),
        operation_id=UUID(int=5),
        destination_version_id=destination_version_id,
        fee_assessment_status="accrued",
        operation_status="succeeded",
        quote_status="confirmed",
        payout_status="queued",
        outbox_status="blocked",
        principal_usd_amount=Decimal("40.00"),
        fee_amount_base_units=USDT_FEE_BASE_UNITS,
        payout_amount_base_units=USDT_FEE_BASE_UNITS,
        fee_policy_version=USDT_FEE_POLICY_VERSION,
        destination_exchange="bingx",
        destination_status="active",
        destination_network_key="tron_shasta",
        destination_is_testnet=True,
        destination_symbol="USDT",
        destination_kind="trc20",
        destination_decimals=6,
        destination_address=_address(2),
        destination_token_contract_address=token_address,
    )
    sender = TreasurySenderSnapshot(treasury_account_id=UUID(int=6), address=_address(1))
    network = TronNetworkConfig(
        identity=TronNetworkIdentity.SHASTA,
        network_key="tron_shasta",
        is_testnet=True,
        usdt_contract_address=token_address,
        token_allowlist_version="synthetic-shasta-usdt-v1",
    )
    policy = TronPayoutPolicy(
        resource_policy_version="synthetic-resource-policy-v1",
        allowlisted_token_contract_addresses=frozenset({token_address}),
        allowed_destination_version_ids=frozenset({destination_version_id}),
        trusted_estimator_id="isolated-test-estimator-v1",
        contract_fee_limit_sun=1_000_000,
        total_fee_ceiling_sun=1_500_000,
        max_non_energy_fee_sun=100_000,
        required_signature_count=1,
        max_energy_required=1_000_000,
        max_bandwidth_required=10_000,
        max_resource_estimate_age_ms=30_000,
        max_reference_block_age_ms=5_000,
        max_transaction_lifetime_ms=120_000,
        max_clock_skew_ms=5_000,
    )
    estimate = TronResourceEstimate(
        estimator_id=policy.trusted_estimator_id,
        scope_fingerprint=b"",
        observed_at_ms=10_000,
        expires_at_ms=30_000,
        energy_required=100_000,
        bandwidth_required=2_000,
        energy_fee_sun=250_000,
        bandwidth_fee_sun=10_000,
        other_fee_sun=0,
    )
    request = OfflineTronTransferRequest(
        payout=payout,
        sender=sender,
        network=network,
        policy=policy,
        resource_estimate=estimate,
        transaction_window=TronTransactionWindow(
            reference_block_id_hex=(
                "0000000000010002000000000000000300000000000000040000000000000005"
            ),
            reference_block_timestamp_ms=11_000,
            timestamp_ms=12_000,
            expiration_ms=20_000,
        ),
        available_energy=200_000,
        available_bandwidth=4_000,
        available_trx_balance_sun=1_500_000,
        validation_time_ms=12_000,
    )
    return replace(
        request,
        resource_estimate=replace(
            estimate,
            scope_fingerprint=compute_resource_scope_fingerprint(request),
        ),
    )


def test_offline_fee_policy_version_matches_quote_policy() -> None:
    assert USDT_FEE_POLICY_VERSION == POLICY_VERSION


def _replace_trigger_data(
    transaction_bytes: bytes,
    calldata: bytes,
) -> bytes:
    transaction = tron_pb2.Transaction.FromString(transaction_bytes)
    contract = transaction.raw_data.contract[0]
    trigger = tron_pb2.TriggerSmartContract()
    assert contract.parameter.Unpack(trigger)
    trigger.data = calldata
    contract.parameter.Pack(trigger)
    return transaction.SerializeToString(deterministic=True)


def test_unsigned_transfer_is_deterministic_and_matches_golden_vector() -> None:
    first = create_unsigned_trc20_transfer(_request())
    second = create_unsigned_trc20_transfer(_request())

    assert first.transaction_bytes == second.transaction_bytes
    assert first.transaction_fingerprint == second.transaction_fingerprint
    assert first.calldata.hex() == (
        "a9059cbb"
        "000000000000000000000000"
        + to_tvm_address(_address(2)).hex()
        + f"{USDT_FEE_BASE_UNITS:064x}"
    )
    assert first.payout_binding_fingerprint
    assert first.transaction_id == (
        "0abe11bc4baddf0f20da5862fc7631366b595f429c7473cfdc88c07a3a5106de"
    )
    assert first.transaction_fingerprint == (
        "cee81f091a621e1222d525d9969204e61f1688acd682af82bb9cf0c56bb34ebd"
    )
    assert first.payout_binding_fingerprint == (
        "1b7016705c25ff3610d1c081faae3bcbca1a305bd15773d2ad58cbddd7308aae"
    )
    assert first.resource_scope_fingerprint == (
        "d8b1c51a92ab558f6035986c9977bf7b0289dd9fb679342a052e908c57c311b3"
    )
    assert first.estimated_trx_fee_sun == 260_000
    assert first.contract_fee_limit_sun == 1_000_000
    assert first.token_contract_identity_verified is False
    assert first.destination_provenance_verified is False
    assert first.network_identity_verified is False
    assert first.execution_eligible is False


def test_transaction_contains_only_one_unsigned_trc20_transfer_and_binding_memo() -> None:
    request = _request()
    result = create_unsigned_trc20_transfer(request)
    transaction = tron_pb2.Transaction.FromString(result.transaction_bytes)
    contract = transaction.raw_data.contract[0]
    trigger = tron_pb2.TriggerSmartContract()

    assert not transaction.signature
    assert len(transaction.raw_data.contract) == 1
    assert transaction.raw_data.fee_limit == request.policy.contract_fee_limit_sun
    assert transaction.raw_data.data.startswith(PAYOUT_MEMO_PREFIX)
    assert len(transaction.raw_data.data) == len(PAYOUT_MEMO_PREFIX) + 32
    assert contract.type == 31
    assert contract.parameter.Unpack(trigger)
    assert trigger.owner_address == b"\x41" + (1).to_bytes(20, "big")
    assert trigger.contract_address == b"\x41" + (3).to_bytes(20, "big")
    assert trigger.call_value == trigger.call_token_value == trigger.token_id == 0
    assert trigger.data == result.calldata
    assert trigger.data[4:36] == b"\x00" * 12 + to_tvm_address(_address(2))
    assert int.from_bytes(trigger.data[36:], "big") == USDT_FEE_BASE_UNITS
    assert result.minimum_signed_transaction_size_bytes == (len(result.transaction_bytes) + 67)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("identity", TronNetworkIdentity.MAINNET),
        ("identity", "unknown"),
        ("network_key", "tron_mainnet"),
        ("is_testnet", False),
    ],
)
def test_rejects_mainnet_or_unknown_network(field: str, value: object) -> None:
    request = _request()
    with pytest.raises(TronTrc20ValidationError):
        create_unsigned_trc20_transfer(
            replace(
                request,
                network=_replace_runtime_field(request.network, field, value),
            )
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("fee_assessment_status", "reversed"),
        ("operation_status", "pending"),
        ("quote_status", "cancelled"),
        ("payout_status", "cancelled"),
        ("outbox_status", "pending"),
        ("principal_usd_amount", Decimal("39.99")),
        ("principal_usd_amount", 40.0),
        ("fee_amount_base_units", USDT_FEE_BASE_UNITS - 1),
        ("payout_amount_base_units", USDT_FEE_BASE_UNITS + 1),
        ("fee_policy_version", "unapproved-policy"),
    ],
)
def test_rejects_ineligible_or_noncanonical_payout(field: str, value: object) -> None:
    request = _request()
    with pytest.raises(TronTrc20ValidationError):
        create_unsigned_trc20_transfer(
            replace(
                request,
                payout=_replace_runtime_field(request.payout, field, value),
            )
        )


def test_rejects_destination_not_approved_by_policy() -> None:
    request = _request()
    policy = replace(request.policy, allowed_destination_version_ids=frozenset())
    with pytest.raises(TronTrc20ValidationError, match="No destination versions"):
        create_unsigned_trc20_transfer(replace(request, policy=policy))

    policy = replace(
        request.policy,
        allowed_destination_version_ids=frozenset({UUID(int=999)}),
    )
    with pytest.raises(TronTrc20ValidationError, match="not policy-approved"):
        create_unsigned_trc20_transfer(replace(request, policy=policy))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("destination_status", "retired"),
        ("destination_network_key", "tron_mainnet"),
        ("destination_is_testnet", False),
        ("destination_symbol", "TRX"),
        ("destination_kind", "erc20"),
        ("destination_decimals", 18),
        ("destination_address", "not-a-tron-address"),
    ],
)
def test_rejects_invalid_or_unapproved_destination_record(field: str, value: object) -> None:
    request = _request()
    with pytest.raises(TronTrc20ValidationError):
        create_unsigned_trc20_transfer(
            replace(
                request,
                payout=_replace_runtime_field(request.payout, field, value),
            )
        )


def test_rejects_unallowlisted_or_mismatched_token_contract() -> None:
    request = _request()
    policy = replace(request.policy, allowlisted_token_contract_addresses=frozenset())
    with pytest.raises(TronTrc20ValidationError, match="Token contract allowlist is empty"):
        create_unsigned_trc20_transfer(replace(request, policy=policy))

    payout = replace(
        request.payout,
        destination_token_contract_address=_address(8),
    )
    with pytest.raises(TronTrc20ValidationError, match="does not match Shasta config"):
        create_unsigned_trc20_transfer(replace(request, payout=payout))


def test_resource_estimate_is_bound_to_the_complete_resource_policy() -> None:
    request = _request()
    changed = replace(
        request,
        policy=replace(request.policy, max_energy_required=900_000),
    )
    with pytest.raises(TronTrc20ValidationError, match="does not bind to this payout"):
        create_unsigned_trc20_transfer(changed)


def test_contract_fee_limit_and_non_energy_fees_fit_total_ceiling() -> None:
    request = _request()
    exact_boundary_policy = replace(
        request.policy,
        contract_fee_limit_sun=1_400_000,
    )
    exact_boundary_request = replace(request, policy=exact_boundary_policy)
    exact_boundary_request = replace(
        exact_boundary_request,
        resource_estimate=replace(
            exact_boundary_request.resource_estimate,
            scope_fingerprint=compute_resource_scope_fingerprint(exact_boundary_request),
        ),
    )
    assert create_unsigned_trc20_transfer(exact_boundary_request).contract_fee_limit_sun == (
        1_400_000
    )

    policy = replace(
        request.policy,
        contract_fee_limit_sun=request.policy.total_fee_ceiling_sun + 1,
    )
    with pytest.raises(
        TronTrc20ValidationError,
        match="Energy and non-Energy fee ceilings exceed",
    ):
        create_unsigned_trc20_transfer(replace(request, policy=policy))

    policy = replace(
        request.policy,
        contract_fee_limit_sun=1_450_001,
    )
    with pytest.raises(
        TronTrc20ValidationError,
        match="Energy and non-Energy fee ceilings exceed",
    ):
        create_unsigned_trc20_transfer(replace(request, policy=policy))

    estimate = replace(request.resource_estimate, bandwidth_fee_sun=600_000)
    with pytest.raises(
        TronTrc20ValidationError,
        match="Estimated non-Energy fees exceed",
    ):
        create_unsigned_trc20_transfer(replace(request, resource_estimate=estimate))


def test_bandwidth_estimate_covers_exact_configured_signature_count() -> None:
    request = _request()
    initial = create_unsigned_trc20_transfer(request)
    exact_size_request = replace(
        request,
        resource_estimate=replace(
            request.resource_estimate,
            bandwidth_required=initial.minimum_signed_transaction_size_bytes,
        ),
        available_bandwidth=initial.minimum_signed_transaction_size_bytes,
    )
    exact_result = create_unsigned_trc20_transfer(exact_size_request)
    assert (
        exact_result.minimum_signed_transaction_size_bytes
        == initial.minimum_signed_transaction_size_bytes
    )

    two_signature_policy = replace(request.policy, required_signature_count=2)
    two_signature_request = replace(
        request,
        policy=two_signature_policy,
    )
    two_signature_request = replace(
        two_signature_request,
        resource_estimate=replace(
            two_signature_request.resource_estimate,
            scope_fingerprint=compute_resource_scope_fingerprint(two_signature_request),
        ),
    )
    two_signature_result = create_unsigned_trc20_transfer(two_signature_request)
    assert two_signature_result.minimum_signed_transaction_size_bytes == (
        len(two_signature_result.transaction_bytes) + 2 * 67
    )


def test_validation_rejects_payload_substitution_and_cross_payout_reuse() -> None:
    request = _request()
    result = create_unsigned_trc20_transfer(request)
    wrong_recipient = trx_abi.encode_single(
        "(address,uint256)",
        [_address(9), USDT_FEE_BASE_UNITS],
    )
    wrong_amount = trx_abi.encode_single(
        "(address,uint256)",
        [_address(2), USDT_FEE_BASE_UNITS + 1],
    )

    for calldata in (
        bytes.fromhex("a9059cbb") + wrong_recipient,
        bytes.fromhex("a9059cbb") + wrong_amount,
        result.calldata + b"\x00",
        bytes.fromhex("deadbeef") + result.calldata[4:],
    ):
        mutated = _replace_trigger_data(result.transaction_bytes, calldata)
        with pytest.raises(TronTrc20ValidationError):
            validate_unsigned_trc20_transfer(mutated, request)

    different_payout = replace(
        request,
        payout=replace(request.payout, payout_id=UUID(int=101)),
    )
    different_payout = replace(
        different_payout,
        resource_estimate=replace(
            different_payout.resource_estimate,
            scope_fingerprint=compute_resource_scope_fingerprint(different_payout),
        ),
    )
    with pytest.raises(TronTrc20ValidationError, match="memo does not match"):
        validate_unsigned_trc20_transfer(result.transaction_bytes, different_payout)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda r: replace(r, available_energy=99_999), "Insufficient available Energy"),
        (
            lambda r: replace(r, available_bandwidth=1_999),
            "Insufficient available Bandwidth",
        ),
        (
            lambda r: replace(r, available_trx_balance_sun=1_499_999),
            "below the approved total fee ceiling",
        ),
        (
            lambda r: replace(
                r,
                resource_estimate=replace(
                    r.resource_estimate,
                    estimator_id="untrusted-estimator",
                ),
            ),
            "untrusted estimator",
        ),
        (
            lambda r: replace(
                r,
                resource_estimate=replace(
                    r.resource_estimate,
                    scope_fingerprint=b"\x00" * 32,
                ),
            ),
            "does not bind to this payout",
        ),
        (
            lambda r: replace(
                r,
                resource_estimate=replace(r.resource_estimate, expires_at_ms=12_000),
            ),
            "has expired",
        ),
        (
            lambda r: replace(
                r,
                resource_estimate=replace(r.resource_estimate, energy_fee_sun=1_000_001),
            ),
            "exceeds the contract fee limit",
        ),
        (
            lambda r: replace(
                r,
                resource_estimate=replace(r.resource_estimate, other_fee_sun=1_500_000),
            ),
            "exceed the non-Energy fee ceiling",
        ),
        (
            lambda r: replace(
                r,
                resource_estimate=replace(r.resource_estimate, bandwidth_required=300),
                available_bandwidth=3_000,
            ),
            "does not cover the configured signed transaction envelope",
        ),
        (
            lambda r: replace(
                r,
                resource_estimate=replace(r.resource_estimate, energy_required=1_000_001),
                available_energy=1_000_001,
            ),
            "Energy requirement exceeds policy",
        ),
        (
            lambda r: replace(
                r,
                resource_estimate=replace(r.resource_estimate, bandwidth_required=10_001),
                available_bandwidth=10_001,
            ),
            "Bandwidth requirement exceeds policy",
        ),
        (
            lambda r: replace(
                r,
                policy=replace(r.policy, max_resource_estimate_age_ms=1_000),
            ),
            "Resource estimate is stale",
        ),
        (
            lambda r: replace(
                r,
                resource_estimate=replace(r.resource_estimate, observed_at_ms=12_001),
            ),
            "Resource estimate is stale or from the future",
        ),
        (
            lambda r: replace(
                r,
                transaction_window=replace(r.transaction_window, expiration_ms=12_000),
            ),
            "expiration must follow",
        ),
        (
            lambda r: replace(
                r,
                transaction_window=replace(
                    r.transaction_window,
                    reference_block_timestamp_ms=1,
                ),
            ),
            "Reference block is stale",
        ),
        (
            lambda r: replace(
                r,
                transaction_window=replace(
                    r.transaction_window,
                    reference_block_timestamp_ms=20_000,
                ),
            ),
            "Reference block is stale or in the future",
        ),
        (
            lambda r: replace(
                r,
                transaction_window=replace(
                    r.transaction_window,
                    reference_block_id_hex="0" * 64,
                ),
            ),
            "cannot be all zeroes",
        ),
        (
            lambda r: replace(
                r,
                transaction_window=replace(r.transaction_window, expiration_ms=150_001),
            ),
            "lifetime exceeds policy",
        ),
    ],
)
def test_rejects_resource_or_timing_policy_violations(
    change: Callable[[OfflineTronTransferRequest], OfflineTronTransferRequest],
    message: str,
) -> None:
    request = change(_request())
    with pytest.raises(TronTrc20ValidationError, match=message):
        create_unsigned_trc20_transfer(request)


def test_rejects_malformed_signed_and_unsupported_transactions() -> None:
    request = _request()
    result = create_unsigned_trc20_transfer(request)

    with pytest.raises(TronTrc20ValidationError, match="malformed"):
        validate_unsigned_trc20_transfer(b"\xff", request)
    with pytest.raises(TronTrc20ValidationError, match="non-empty bytes"):
        validate_unsigned_trc20_transfer(b"", request)

    signed = tron_pb2.Transaction.FromString(result.transaction_bytes)
    signed.signature.append(b"\x01" * 65)
    with pytest.raises(TronTrc20ValidationError, match="Signed transactions"):
        validate_unsigned_trc20_transfer(
            signed.SerializeToString(deterministic=True),
            request,
        )

    unsupported = tron_pb2.Transaction.FromString(result.transaction_bytes)
    unsupported.raw_data.contract[0].type = 1
    with pytest.raises(TronTrc20ValidationError, match="Unsupported TRON contract type"):
        validate_unsigned_trc20_transfer(
            unsupported.SerializeToString(deterministic=True),
            request,
        )

    duplicate = tron_pb2.Transaction.FromString(result.transaction_bytes)
    duplicate.raw_data.contract.add().CopyFrom(duplicate.raw_data.contract[0])
    with pytest.raises(TronTrc20ValidationError, match="Exactly one"):
        validate_unsigned_trc20_transfer(
            duplicate.SerializeToString(deterministic=True),
            request,
        )

    with pytest.raises(TronTrc20ValidationError):
        validate_unsigned_trc20_transfer(result.transaction_bytes[:-1], request)

    unknown_field = result.transaction_bytes + b"\x98\x06\x01"
    with pytest.raises(TronTrc20ValidationError, match="Unknown protobuf fields"):
        validate_unsigned_trc20_transfer(unknown_field, request)


def test_rejects_noncanonical_policy_collections_and_decimal_bounds() -> None:
    request = _request()
    policy = _replace_runtime_field(
        request.policy,
        "allowed_destination_version_ids",
        set(request.policy.allowed_destination_version_ids),
    )
    with pytest.raises(TronTrc20ValidationError, match="must be immutable"):
        create_unsigned_trc20_transfer(replace(request, policy=policy))

    payout = replace(
        request.payout,
        principal_usd_amount=Decimal("40.0000000000000000001"),
    )
    with pytest.raises(TronTrc20ValidationError, match="decimal bounds"):
        create_unsigned_trc20_transfer(replace(request, payout=payout))


def test_duplicate_offline_validation_is_deterministic_and_side_effect_free() -> None:
    request = _request()
    first = create_unsigned_trc20_transfer(request)
    repeated = create_unsigned_trc20_transfer(request)

    assert first == repeated
    assert first.payout_id == repeated.payout_id
    assert first.transaction_fingerprint == repeated.transaction_fingerprint
    assert first.execution_eligible is False


def test_contract_and_resource_fields_cannot_overflow_or_use_booleans() -> None:
    request = _request()
    with pytest.raises(TronTrc20ValidationError, match="unsigned 32-bit integer"):
        create_unsigned_trc20_transfer(
            replace(
                request,
                payout=replace(request.payout, payout_amount_base_units=True),
            )
        )
    with pytest.raises(TronTrc20ValidationError, match="unsigned 63-bit integer"):
        create_unsigned_trc20_transfer(
            replace(
                request,
                policy=replace(request.policy, contract_fee_limit_sun=1 << 63),
            )
        )
    with pytest.raises(TronTrc20ValidationError, match="signature count exceeds"):
        create_unsigned_trc20_transfer(
            replace(
                request,
                policy=replace(request.policy, required_signature_count=17),
            )
        )


def test_unsigned_transaction_cannot_be_validated_against_different_sender() -> None:
    request = _request()
    result = create_unsigned_trc20_transfer(request)
    changed_request = replace(
        request,
        sender=replace(request.sender, treasury_account_id=UUID(int=999)),
    )
    changed_request = replace(
        changed_request,
        resource_estimate=replace(
            changed_request.resource_estimate,
            scope_fingerprint=compute_resource_scope_fingerprint(changed_request),
        ),
    )
    with pytest.raises(TronTrc20ValidationError):
        validate_unsigned_trc20_transfer(result.transaction_bytes, changed_request)
