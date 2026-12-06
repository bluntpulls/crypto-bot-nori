from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import base58
import pytest

from app.core import financial_execution
from app.core.tron_mainnet import (
    TRON_MAINNET_USDT_CONTRACT,
    TRON_MAINNET_USDT_DECIMALS,
)
from app.database.enums import AssetKind
from app.services.tron_wallet import generate_tron_keypair
from app.services.tron_withdrawal import (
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


@pytest.mark.asyncio
async def test_duplicate_approval_revalidates_the_ledger_reservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quote_id = uuid4()
    user_id = 17
    operation_id = uuid4()
    approved = SimpleNamespace(status="APPROVED", operation_id=operation_id)
    approve_reserved = AsyncMock(return_value=approved)
    monkeypatch.setattr(
        financial_execution,
        "assert_financial_execution_allowed",
        lambda _operation: None,
    )
    service = TronWithdrawalIntentService(MagicMock())
    monkeypatch.setattr(
        service,
        "get_for_user",
        AsyncMock(return_value=approved),
    )
    monkeypatch.setattr(service, "_approve_reserved", approve_reserved)

    result = await service.confirm(quote_id=quote_id, user_id=user_id)

    assert result is approved
    approve_reserved.assert_awaited_once_with(
        quote_id=quote_id,
        user_id=user_id,
        operation_id=operation_id,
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
async def test_confirmation_remains_blocked_before_any_database_access() -> None:
    session = SimpleNamespace()
    service = TronWithdrawalIntentService(session)
    with pytest.raises(financial_execution.FinancialExecutionDisabledError):
        await service.confirm(quote_id=uuid4(), user_id=1)
