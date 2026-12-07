from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import base58
import pytest

from app.core import financial_execution
from app.core.tron_mainnet import (
    TRON_MAINNET_NATIVE_CONTRACT_MARKER,
    TRON_MAINNET_USDT_CONTRACT,
    TRON_MAINNET_USDT_DECIMALS,
)
from app.database.enums import AssetKind
from app.services.financial_ledger_service import FinancialLedgerService
from app.services.tron_wallet import generate_tron_keypair
from app.services.tron_withdrawal import (
    TronNativeTransactionBuilder,
    TronResourceSnapshot,
    TronTrc20ResourceEstimator,
    TronTrc20TransactionBuilder,
    TronWithdrawalError,
    TronWithdrawalIntentService,
)


def _mainnet_identity(*, network_active: bool = False, token_active: bool = False):
    network = SimpleNamespace(
        id=900,
        key="tron_mainnet",
        network_family="tron",
        chain_id=None,
        is_testnet=False,
        is_active=network_active,
    )
    token = SimpleNamespace(
        id=901,
        network_id=network.id,
        symbol="USDT",
        kind=AssetKind.TRC20,
        contract_address=TRON_MAINNET_USDT_CONTRACT,
        decimals=TRON_MAINNET_USDT_DECIMALS,
        is_active=token_active,
    )
    return network, token


def _hex_address(address: str) -> str:
    return base58.b58decode(address)[:-4].hex()


def test_offline_builder_encodes_exact_usdt_transfer_call() -> None:
    network, token = _mainnet_identity()
    _, recipient = generate_tron_keypair()
    call = TronTrc20TransactionBuilder.build_transfer(
        network=network,
        token=token,
        recipient_address=recipient,
        amount=Decimal("40.123456"),
        quote_id=uuid4(),
        wallet_id=17,
    )

    assert call.network_key == "tron_mainnet"
    assert call.contract_address == TRON_MAINNET_USDT_CONTRACT
    assert call.recipient_address == recipient
    assert call.amount_base_units == 40_123_456
    assert call.calldata[:8] == "a9059cbb"
    assert call.calldata[8:72] == _hex_address(recipient)[2:].rjust(64, "0")
    assert int(call.calldata[72:], 16) == 40_123_456
    assert len(call.intent_fingerprint) == 64


def test_shasta_offline_builder_uses_selected_contract_and_network() -> None:
    shasta_contract = generate_tron_keypair()[1]
    network = SimpleNamespace(
        id=902,
        key="tron_shasta",
        network_family="tron",
        chain_id=None,
        is_testnet=True,
        is_active=True,
    )
    token = SimpleNamespace(
        id=903,
        network_id=network.id,
        symbol="USDT",
        kind=AssetKind.TRC20,
        contract_address=shasta_contract,
        decimals=6,
        is_active=True,
    )
    _, recipient = generate_tron_keypair()
    call = TronTrc20TransactionBuilder.build_transfer(
        network=network,
        token=token,
        recipient_address=recipient,
        amount=Decimal("40.123456"),
        quote_id=uuid4(),
        wallet_id=17,
    )

    assert call.network_key == "tron_shasta"
    assert call.contract_address == shasta_contract
    assert call.contract_address != TRON_MAINNET_USDT_CONTRACT
    assert call.recipient_address == recipient
    assert call.amount_base_units == 40_123_456


@pytest.mark.parametrize(
    ("network_active", "token_active"),
    [(True, False), (False, True), (True, True)],
)
def test_offline_builder_only_validates_identity_without_executing(
    network_active: bool,
    token_active: bool,
) -> None:
    network, token = _mainnet_identity(
        network_active=network_active,
        token_active=token_active,
    )
    _, recipient = generate_tron_keypair()
    call = TronTrc20TransactionBuilder.build_transfer(
        network=network,
        token=token,
        recipient_address=recipient,
        amount=Decimal("40"),
        quote_id=uuid4(),
        wallet_id=17,
    )

    assert call.network_key == "tron_mainnet"
    assert call.amount_base_units == 40_000_000


@pytest.mark.parametrize(
    "amount",
    [Decimal("0"), Decimal("-1"), Decimal("1.0000001"), Decimal("NaN")],
)
def test_offline_builder_rejects_invalid_usdt_amounts(amount: Decimal) -> None:
    network, token = _mainnet_identity()
    _, recipient = generate_tron_keypair()
    with pytest.raises(TronWithdrawalError):
        TronTrc20TransactionBuilder.build_transfer(
            network=network,
            token=token,
            recipient_address=recipient,
            amount=amount,
            quote_id=uuid4(),
            wallet_id=17,
        )


def _mainnet_trx_identity(*, network_active: bool = False, token_active: bool = False):
    network = SimpleNamespace(
        id=900,
        key="tron_mainnet",
        network_family="tron",
        chain_id=None,
        is_testnet=False,
        is_active=network_active,
    )
    token = SimpleNamespace(
        id=902,
        network_id=network.id,
        symbol="TRX",
        kind=AssetKind.NATIVE,
        contract_address=None,
        decimals=6,
        is_active=token_active,
    )
    return network, token


def test_native_builder_encodes_exact_sun_amount() -> None:
    network, token = _mainnet_trx_identity()
    _, recipient = generate_tron_keypair()
    call = TronNativeTransactionBuilder.build_transfer(
        network=network,
        token=token,
        recipient_address=recipient,
        amount=Decimal("3.000001"),
        quote_id=uuid4(),
        wallet_id=17,
    )

    assert call.network_key == "tron_mainnet"
    assert call.contract_address == TRON_MAINNET_NATIVE_CONTRACT_MARKER
    assert call.recipient_address == recipient
    assert call.amount_base_units == 3_000_001
    assert len(call.intent_fingerprint) == 64


@pytest.mark.parametrize("amount", [Decimal("0"), Decimal("-1"), Decimal("0.0000001")])
def test_native_builder_rejects_nonpositive_or_overprecision_amounts(
    amount: Decimal,
) -> None:
    network, token = _mainnet_trx_identity()
    _, recipient = generate_tron_keypair()
    with pytest.raises(TronWithdrawalError):
        TronNativeTransactionBuilder.build_transfer(
            network=network,
            token=token,
            recipient_address=recipient,
            amount=amount,
            quote_id=uuid4(),
            wallet_id=17,
        )


def test_native_unsigned_transaction_must_match_owner_destination_and_amount() -> None:
    network, token = _mainnet_trx_identity()
    _, owner = generate_tron_keypair()
    _, recipient = generate_tron_keypair()
    call = TronNativeTransactionBuilder.build_transfer(
        network=network,
        token=token,
        recipient_address=recipient,
        amount=Decimal("2.5"),
        quote_id=uuid4(),
        wallet_id=17,
    )
    now_ms = 1_800_000_000_000
    unsigned = {
        "raw_data": {
            "ref_block_bytes": "00af",
            "ref_block_hash": "0123456789abcdef",
            "expiration": now_ms + 60_000,
            "timestamp": now_ms - 1_000,
            "contract": [
                {
                    "type": "TransferContract",
                    "parameter": {
                        "type_url": "type.googleapis.com/protocol.TransferContract",
                        "value": {
                            "owner_address": _hex_address(owner),
                            "to_address": _hex_address(recipient),
                            "amount": 2_500_000,
                        },
                    },
                }
            ],
        }
    }

    TronNativeTransactionBuilder.validate_unsigned_transaction(
        unsigned,
        owner_address=owner,
        call=call,
        now_ms=now_ms,
        maximum_fee_sun=100_000,
    )

    unsigned["raw_data"]["contract"][0]["parameter"]["value"]["amount"] += 1
    with pytest.raises(TronWithdrawalError, match="amount differs"):
        TronNativeTransactionBuilder.validate_unsigned_transaction(
            unsigned,
            owner_address=owner,
            call=call,
            now_ms=now_ms,
            maximum_fee_sun=100_000,
        )


def test_native_resource_estimate_uses_bandwidth_without_energy() -> None:
    now = datetime.now(UTC)
    estimate = TronTrc20ResourceEstimator.estimate(
        TronResourceSnapshot(
            network_key="tron_mainnet",
            token_contract=TRON_MAINNET_NATIVE_CONTRACT_MARKER,
            provider_id="primary+secondary",
            observed_at=now,
            energy_required=0,
            energy_available=0,
            bandwidth_required=250,
            bandwidth_available=100,
            energy_fee_sun=0,
            bandwidth_fee_sun=1000,
        ),
        maximum_fee_sun=200_000,
        maximum_age_seconds=30,
        now=now,
    )
    assert estimate.energy_required == 0
    assert estimate.estimated_fee_sun == 187_500


@pytest.mark.asyncio
async def test_user_confirmation_reserves_without_approving_or_executing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quote_id = uuid4()
    user_id = 17
    operation_id = uuid4()
    awaiting = SimpleNamespace(status="AWAITING_CONFIRMATION", operation_id=None)
    reserved = SimpleNamespace(status="RESERVED", operation_id=operation_id)
    service = TronWithdrawalIntentService(MagicMock())
    monkeypatch.setattr(
        service,
        "get_for_user",
        AsyncMock(side_effect=[awaiting, reserved]),
    )
    reserve = AsyncMock()
    monkeypatch.setattr(
        "app.services.financial_ledger_service.FinancialLedgerService.reserve_tron_withdrawal",
        reserve,
    )

    result = await service.confirm(quote_id=quote_id, user_id=user_id)

    assert result is reserved
    reserve.assert_awaited_once_with(
        quote_id=quote_id,
        user_id=user_id,
        resource_max_age_seconds=30,
    )


def _unsigned_transaction(owner: str, call, *, now_ms: int):
    return {
        "raw_data": {
            "ref_block_bytes": "00af",
            "ref_block_hash": "0123456789abcdef",
            "expiration": now_ms + 60_000,
            "timestamp": now_ms - 1_000,
            "fee_limit": 500_000,
            "contract": [
                {
                    "type": "TriggerSmartContract",
                    "parameter": {
                        "type_url": "type.googleapis.com/protocol.TriggerSmartContract",
                        "value": {
                            "owner_address": _hex_address(owner),
                            "contract_address": _hex_address(call.contract_address),
                            "data": call.calldata,
                            "call_value": 0,
                        },
                    },
                }
            ],
        }
    }


def test_unsigned_transaction_must_match_owner_contract_destination_and_amount() -> None:
    network, token = _mainnet_identity()
    _, owner = generate_tron_keypair()
    _, recipient = generate_tron_keypair()
    call = TronTrc20TransactionBuilder.build_transfer(
        network=network,
        token=token,
        recipient_address=recipient,
        amount=Decimal("40"),
        quote_id=uuid4(),
        wallet_id=17,
    )
    now_ms = 1_800_000_000_000
    unsigned = _unsigned_transaction(owner, call, now_ms=now_ms)

    TronTrc20TransactionBuilder.validate_unsigned_transaction(
        unsigned,
        owner_address=owner,
        call=call,
        now_ms=now_ms,
        maximum_fee_sun=500_000,
    )

    changed = _unsigned_transaction(owner, call, now_ms=now_ms)
    changed["raw_data"]["contract"][0]["parameter"]["value"]["data"] = (
        call.calldata[:-1] + ("0" if call.calldata[-1] != "0" else "1")
    )
    with pytest.raises(TronWithdrawalError, match="recipient or amount changed"):
        TronTrc20TransactionBuilder.validate_unsigned_transaction(
            changed,
            owner_address=owner,
            call=call,
            now_ms=now_ms,
            maximum_fee_sun=500_000,
        )

    changed_contract = _unsigned_transaction(owner, call, now_ms=now_ms)
    changed_contract["raw_data"]["contract"][0]["parameter"]["value"][
        "contract_address"
    ] = _hex_address(recipient)
    with pytest.raises(TronWithdrawalError, match="contract is not Mainnet USDT"):
        TronTrc20TransactionBuilder.validate_unsigned_transaction(
            changed_contract,
            owner_address=owner,
            call=call,
            now_ms=now_ms,
            maximum_fee_sun=500_000,
        )


def test_unsigned_transaction_rejects_expired_or_over_cap_transaction() -> None:
    network, token = _mainnet_identity()
    _, owner = generate_tron_keypair()
    _, recipient = generate_tron_keypair()
    call = TronTrc20TransactionBuilder.build_transfer(
        network=network,
        token=token,
        recipient_address=recipient,
        amount=Decimal("40"),
        quote_id=uuid4(),
        wallet_id=17,
    )
    now_ms = 1_800_000_000_000
    expired = _unsigned_transaction(owner, call, now_ms=now_ms)
    expired["raw_data"]["expiration"] = now_ms
    with pytest.raises(TronWithdrawalError, match="expiration"):
        TronTrc20TransactionBuilder.validate_unsigned_transaction(
            expired,
            owner_address=owner,
            call=call,
            now_ms=now_ms,
            maximum_fee_sun=500_000,
        )

    over_cap = _unsigned_transaction(owner, call, now_ms=now_ms)
    over_cap["raw_data"]["fee_limit"] = 500_001
    with pytest.raises(TronWithdrawalError, match="fee limit"):
        TronTrc20TransactionBuilder.validate_unsigned_transaction(
            over_cap,
            owner_address=owner,
            call=call,
            now_ms=now_ms,
            maximum_fee_sun=500_000,
        )


def test_resource_estimator_uses_live_rates_and_conservative_margin() -> None:
    now = datetime.now(UTC)
    snapshot = TronResourceSnapshot(
        network_key="tron_mainnet",
        token_contract=TRON_MAINNET_USDT_CONTRACT,
        provider_id="offline-fixture",
        observed_at=now,
        energy_required=1000,
        energy_available=400,
        bandwidth_required=300,
        bandwidth_available=200,
        energy_fee_sun=420,
        bandwidth_fee_sun=1000,
        trx_price_usd=Decimal("0.10"),
        trx_price_observed_at=now,
    )

    estimate = TronTrc20ResourceEstimator.estimate(
        snapshot,
        maximum_fee_sun=500_000,
        maximum_age_seconds=30,
        now=now,
    )

    assert estimate.estimated_fee_sun == 440_000
    assert estimate.maximum_fee_sun == 500_000
    assert estimate.estimated_fee_trx == Decimal("0.44")
    assert estimate.estimated_fee_usd == Decimal("0.044")
    assert estimate.provider_id == "offline-fixture"


@pytest.mark.parametrize(
    "overrides",
    [
        {"network_key": "tron_shasta"},
        {"token_contract": "TWrongContract"},
        {"energy_fee_sun": 0},
        {"bandwidth_fee_sun": -1},
        {"provider_id": ""},
    ],
)
def test_resource_estimator_fails_closed_for_invalid_snapshot(overrides) -> None:
    now = datetime.now(UTC)
    fields = {
        "network_key": "tron_mainnet",
        "token_contract": TRON_MAINNET_USDT_CONTRACT,
        "provider_id": "offline-fixture",
        "observed_at": now,
        "energy_required": 1000,
        "energy_available": 500,
        "bandwidth_required": 300,
        "bandwidth_available": 100,
        "energy_fee_sun": 420,
        "bandwidth_fee_sun": 1000,
    }
    fields.update(overrides)
    with pytest.raises(TronWithdrawalError):
        TronTrc20ResourceEstimator.estimate(
            TronResourceSnapshot(**fields),
            maximum_fee_sun=1_000_000,
            maximum_age_seconds=30,
            now=now,
        )


def test_resource_estimator_rejects_stale_data_and_missing_fee_cap() -> None:
    now = datetime.now(UTC)
    stale = TronResourceSnapshot(
        network_key="tron_mainnet",
        token_contract=TRON_MAINNET_USDT_CONTRACT,
        provider_id="offline-fixture",
        observed_at=now - timedelta(seconds=31),
        energy_required=100,
        energy_available=0,
        bandwidth_required=100,
        bandwidth_available=0,
        energy_fee_sun=1,
        bandwidth_fee_sun=1,
    )
    with pytest.raises(TronWithdrawalError, match="stale"):
        TronTrc20ResourceEstimator.estimate(
            stale,
            maximum_fee_sun=1_000_000,
            maximum_age_seconds=30,
            now=now,
        )
    with pytest.raises(TronWithdrawalError, match="cap"):
        TronTrc20ResourceEstimator.estimate(
            TronResourceSnapshot(
                **{**stale.__dict__, "observed_at": now}
            ),
            maximum_fee_sun=0,
            maximum_age_seconds=30,
            now=now,
        )


@pytest.mark.asyncio
async def test_signing_remains_blocked_before_any_database_access() -> None:
    from app.services.tron_withdrawal_signing import TronWithdrawalSigningService

    service = TronWithdrawalSigningService(
        SimpleNamespace(),
        SimpleNamespace(
            tron_mainnet_rpc_url="",
            tron_mainnet_secondary_rpc_url="",
        ),
        signer=SimpleNamespace(),
    )
    assert financial_execution.FINANCIAL_EXECUTION_ENABLED is False
    with pytest.raises(financial_execution.FinancialExecutionDisabledError):
        await service.sign_and_persist(intent_id=uuid4())


@pytest.mark.asyncio
async def test_tron_usdt_rejection_releases_same_asset_service_fee(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @asynccontextmanager
    async def nested_transaction():
        yield

    operation_id = uuid4()
    quote = SimpleNamespace(
        id=uuid4(),
        idempotency_key="tron-withdrawal",
        network_id=900,
        network_fee_token_id=902,
        asset_token_id=901,
        wallet_id=17,
        amount=Decimal("12.34"),
        maximum_network_fee=Decimal("0.25"),
    )
    operation = SimpleNamespace(
        id=operation_id,
        status="reserved",
        review_status="rejected",
    )
    intent = SimpleNamespace(
        id=uuid4(),
        operation_id=operation_id,
        status="RESERVED",
    )
    network_fee_token = SimpleNamespace(id=902, decimals=6)
    token = SimpleNamespace(id=901, decimals=6)
    accounts = {
        (asset_id, account_type): SimpleNamespace(id=uuid4())
        for asset_id in (901, 902)
        for account_type in ("customer_wallet", "customer_reserved")
    }
    session = SimpleNamespace(
        begin_nested=nested_transaction,
        scalar=AsyncMock(return_value=intent),
        get=AsyncMock(return_value=network_fee_token),
        add=MagicMock(),
        flush=AsyncMock(),
        commit=AsyncMock(),
    )
    service = FinancialLedgerService(session)
    monkeypatch.setattr(service, "_require_read_committed", AsyncMock())
    monkeypatch.setattr(
        service,
        "_load_operation",
        AsyncMock(return_value=(operation, quote, SimpleNamespace())),
    )
    monkeypatch.setattr(service, "_get_journal", AsyncMock(return_value=None))
    monkeypatch.setattr(service, "_lock_token", AsyncMock(return_value=token))

    async def get_account(*, account_type: str, asset_token_id: int, **_kwargs):
        return accounts[(asset_token_id, account_type)]

    monkeypatch.setattr(service, "_get_account", get_account)
    monkeypatch.setattr(service, "_account_balance", AsyncMock(return_value=Decimal("100")))
    monkeypatch.setattr(service, "release_fee", AsyncMock())
    monkeypatch.setattr(service, "_post_journal", AsyncMock())

    await service.reject_tron_withdrawal(
        operation_id=operation_id,
        actor="operator",
        evidence_hash="a" * 64,
        commit=False,
    )

    service.release_fee.assert_awaited_once_with(
        operation_id,
        idempotency_key=service._operation_key(
            "tron-withdrawal-admin-rejection-fee",
            quote.id,
            quote.idempotency_key,
        ),
    )
    assert operation.status == "cancelled"
    assert intent.status == "REJECTED"
