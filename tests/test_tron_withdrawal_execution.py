from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import base58
import pytest
from tronpy.keys import PrivateKey
from tronpy.proto import tron_pb2
from tronpy.proto.transaction import (
    _raw_data_to_protobuf,
    calculate_raw_data_hex,
    calculate_txid_from_raw_data,
)

from app.blockchain.adapters.tron_mainnet_readonly import TronMainnetProviderPair
from app.blockchain.adapters.tron_withdrawal_resources import (
    TronMainnetTrc20ResourceProvider,
    TronResourceProviderError,
)
from app.core import financial_execution
from app.core.tron_mainnet import (
    TRON_MAINNET_NATIVE_CONTRACT_MARKER,
    TRON_MAINNET_USDT_CONTRACT,
    TRON_MAINNET_USDT_DECIMALS,
)
from app.database.enums import AssetKind
from app.services.tron_wallet import tron_address_from_private_key
from app.services.tron_withdrawal import (
    TronNativeTransactionBuilder,
    TronTrc20TransactionBuilder,
)
from app.services.tron_withdrawal_signing import (
    TronSignedTransactionVerifier,
    TronSignerUnavailable,
    TronSigningError,
    UnavailableTronWithdrawalSigner,
)


def _identity():
    network = SimpleNamespace(
        id=900,
        key="tron_mainnet",
        network_family="tron",
        chain_id=None,
        is_testnet=False,
        is_active=False,
    )
    token = SimpleNamespace(
        id=901,
        network_id=network.id,
        symbol="USDT",
        kind=AssetKind.TRC20,
        contract_address=TRON_MAINNET_USDT_CONTRACT,
        decimals=TRON_MAINNET_USDT_DECIMALS,
        is_active=False,
    )
    return network, token


def _hex_address(address: str) -> str:
    return base58.b58decode(address)[:-4].hex()


def _unsigned(owner: str, call, *, now_ms: int):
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


def _signed_bytes(owner_private_key: str, raw_data: dict) -> str:
    transaction = tron_pb2.Transaction()
    transaction.raw_data.CopyFrom(_raw_data_to_protobuf(raw_data))
    transaction_id = calculate_txid_from_raw_data(raw_data)
    signature = PrivateKey(bytes.fromhex(owner_private_key)).sign_msg_hash(
        bytes.fromhex(transaction_id)
    )
    transaction.signature.append(signature.to_bytes())
    return transaction.SerializeToString().hex()


def _call(recipient: str):
    network, token = _identity()
    return TronTrc20TransactionBuilder.build_transfer(
        network=network,
        token=token,
        recipient_address=recipient,
        amount=Decimal("40.123456"),
        quote_id=uuid4(),
        wallet_id=17,
    )


def _native_call(recipient: str):
    network = SimpleNamespace(
        id=900,
        key="tron_mainnet",
        network_family="tron",
        chain_id=None,
        is_testnet=False,
        is_active=False,
    )
    token = SimpleNamespace(
        id=902,
        network_id=network.id,
        symbol="TRX",
        kind=AssetKind.NATIVE,
        contract_address=None,
        decimals=6,
        is_active=False,
    )
    return TronNativeTransactionBuilder.build_transfer(
        network=network,
        token=token,
        recipient_address=recipient,
        amount=Decimal("3.000001"),
        quote_id=uuid4(),
        wallet_id=17,
    )


def test_signed_transaction_verification_binds_wallet_call_and_signature() -> None:
    private_key = "01" * 32
    owner = tron_address_from_private_key(private_key)
    recipient = tron_address_from_private_key("02" * 32)
    call = _call(recipient)
    now_ms = 1_800_000_000_000
    raw_data = _unsigned(owner, call, now_ms=now_ms)["raw_data"]
    signed_hex = _signed_bytes(private_key, raw_data)

    verified = TronSignedTransactionVerifier.verify(
        signed_transaction_hex=signed_hex,
        owner_address=owner,
        call=call,
        maximum_fee_sun=500_000,
        expected_unsigned_transaction_hash=calculate_txid_from_raw_data(raw_data),
        now_ms=now_ms,
    )

    assert verified.signer_address == owner
    assert verified.transaction_id == calculate_txid_from_raw_data(raw_data)
    assert len(verified.signed_transaction_hash) == 64

    wrong_signature = _signed_bytes("03" * 32, raw_data)
    with pytest.raises(TronSigningError, match="wallet owner"):
        TronSignedTransactionVerifier.verify(
            signed_transaction_hex=wrong_signature,
            owner_address=owner,
            call=call,
            maximum_fee_sun=500_000,
            now_ms=now_ms,
        )


def test_signed_transaction_verification_rejects_destination_substitution() -> None:
    private_key = "01" * 32
    owner = tron_address_from_private_key(private_key)
    recipient = tron_address_from_private_key("02" * 32)
    substituted = tron_address_from_private_key("03" * 32)
    approved_call = _call(recipient)
    substituted_call = _call(substituted)
    now_ms = 1_800_000_000_000
    raw_data = _unsigned(owner, substituted_call, now_ms=now_ms)["raw_data"]
    signed_hex = _signed_bytes(private_key, raw_data)

    with pytest.raises(TronSigningError, match="approved withdrawal"):
        TronSignedTransactionVerifier.verify(
            signed_transaction_hex=signed_hex,
            owner_address=owner,
            call=approved_call,
            maximum_fee_sun=500_000,
            now_ms=now_ms,
        )


def test_native_signed_transaction_verification_binds_transfer_and_owner() -> None:
    private_key = "01" * 32
    owner = tron_address_from_private_key(private_key)
    recipient = tron_address_from_private_key("02" * 32)
    call = _native_call(recipient)
    now_ms = 1_800_000_000_000
    raw_data = {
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
                        "amount": call.amount_base_units,
                    },
                },
            }
        ],
    }

    verified = TronSignedTransactionVerifier.verify(
        signed_transaction_hex=_signed_bytes(private_key, raw_data),
        owner_address=owner,
        call=call,
        maximum_fee_sun=100_000,
        expected_unsigned_transaction_hash=calculate_txid_from_raw_data(raw_data),
        now_ms=now_ms,
    )

    assert verified.signer_address == owner
    assert verified.transaction_id == calculate_txid_from_raw_data(raw_data)
    assert call.contract_address == TRON_MAINNET_NATIVE_CONTRACT_MARKER


def test_shared_transfer_builder_binds_a_treasury_payout_source() -> None:
    network, token = _identity()
    recipient = tron_address_from_private_key("04" * 32)
    first = TronTrc20TransactionBuilder.build_transfer_for_source(
        network=network,
        token=token,
        recipient_address=recipient,
        amount=Decimal("20"),
        source_fingerprint="a" * 64,
    )
    second = TronTrc20TransactionBuilder.build_transfer_for_source(
        network=network,
        token=token,
        recipient_address=recipient,
        amount=Decimal("20"),
        source_fingerprint="b" * 64,
    )

    assert first.amount_base_units == 20_000_000
    assert first.calldata == second.calldata
    assert first.intent_fingerprint != second.intent_fingerprint


def test_shared_transfer_builder_rejects_malformed_payout_source() -> None:
    network, token = _identity()
    with pytest.raises(ValueError, match="source fingerprint"):
        TronTrc20TransactionBuilder.build_transfer_for_source(
            network=network,
            token=token,
            recipient_address=tron_address_from_private_key("04" * 32),
            amount=Decimal("20"),
            source_fingerprint="not-a-fingerprint",
        )


@pytest.mark.asyncio
async def test_default_signer_fails_closed_without_provider_credentials() -> None:
    signer = UnavailableTronWithdrawalSigner()
    with pytest.raises(TronSignerUnavailable, match="configured"):
        await signer.sign_transaction(
            authorization=SimpleNamespace(),
            unsigned_transaction={},
        )


class _MockResourceProvider:
    def __init__(self, *, host: str, energy_required: int = 1000) -> None:
        self.endpoint = f"https://{host}"
        self.provider_id = host
        self.energy_required = energy_required

    async def resource_rpc(self, method: str, payload: dict[str, object]):
        if method == "wallet/estimateenergy":
            return {
                "result": {"result": True},
                "energy_required": self.energy_required,
            }
        if method == "wallet/triggersmartcontract":
            owner = str(payload["owner_address"])
            recipient_hex = str(payload["parameter"])
            call = SimpleNamespace(
                contract_address=TRON_MAINNET_USDT_CONTRACT,
                calldata="a9059cbb" + recipient_hex,
            )
            now_ms = int(datetime.now(UTC).timestamp() * 1000)
            raw_data = _unsigned(owner, call, now_ms=now_ms)["raw_data"]
            return {
                "result": {"result": True},
                "transaction": {
                    "raw_data": raw_data,
                    "raw_data_hex": calculate_raw_data_hex(raw_data),
                },
            }
        if method == "wallet/createtransaction":
            owner = str(payload["owner_address"])
            recipient = str(payload["to_address"])
            now_ms = int(datetime.now(UTC).timestamp() * 1000)
            raw_data = {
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
                                "amount": int(payload["amount"]),
                            },
                        },
                    }
                ],
            }
            return {
                "transaction": {
                    "raw_data": raw_data,
                    "raw_data_hex": calculate_raw_data_hex(raw_data),
                }
            }
        if method == "wallet/getaccountresource":
            return {
                "EnergyLimit": 2000,
                "EnergyUsed": 200,
                "NetLimit": 500,
                "NetUsed": 100,
                "freeNetLimit": 500,
                "freeNetUsed": 50,
            }
        if method == "wallet/getaccount":
            return {"address": payload["address"], "balance": 0}
        if method == "wallet/getchainparameters":
            return {
                "chainParameter": [
                    {"key": "getEnergyFee", "value": 420},
                    {"key": "getTransactionFee", "value": 1000},
                    {"key": "getCreateNewAccountFeeInSystemContract", "value": 1_000_000},
                ]
            }
        raise AssertionError(f"unexpected read-only method: {method}")


@pytest.mark.asyncio
async def test_dual_provider_resource_estimate_uses_mocked_current_chain_data() -> None:
    owner = tron_address_from_private_key("01" * 32)
    recipient = tron_address_from_private_key("02" * 32)
    call = _call(recipient)
    provider = TronMainnetTrc20ResourceProvider(
        TronMainnetProviderPair(
            _MockResourceProvider(host="one.example"),
            _MockResourceProvider(host="two.example"),
        )
    )

    snapshot = await provider.snapshot_for_transfer(
        call=call,
        sender_address=owner,
        maximum_fee_sun=500_000,
    )

    assert snapshot.energy_required == 1000
    assert snapshot.energy_available == 1800
    assert snapshot.bandwidth_required > 0
    assert snapshot.sender_account_active is True
    assert snapshot.recipient_account_active is True
    assert snapshot.energy_fee_sun == 420
    assert snapshot.sender_trx_balance_sun == 0
    assert snapshot.chain_parameters_hash is not None
    assert len(snapshot.chain_parameters_hash) == 64


@pytest.mark.asyncio
async def test_dual_provider_native_resource_snapshot_uses_bandwidth_only() -> None:
    owner = tron_address_from_private_key("01" * 32)
    recipient = tron_address_from_private_key("02" * 32)
    call = _native_call(recipient)
    provider = TronMainnetTrc20ResourceProvider(
        TronMainnetProviderPair(
            _MockResourceProvider(host="one.example"),
            _MockResourceProvider(host="two.example"),
        )
    )

    snapshot = await provider.snapshot_for_transfer(
        call=call,
        sender_address=owner,
        maximum_fee_sun=100_000,
    )

    assert snapshot.token_contract == TRON_MAINNET_NATIVE_CONTRACT_MARKER
    assert snapshot.energy_required == 0
    assert snapshot.energy_fee_sun == 0
    assert snapshot.bandwidth_required > 0


@pytest.mark.asyncio
async def test_dual_provider_resource_estimate_fails_closed_on_disagreement() -> None:
    owner = tron_address_from_private_key("01" * 32)
    recipient = tron_address_from_private_key("02" * 32)
    call = _call(recipient)
    provider = TronMainnetTrc20ResourceProvider(
        TronMainnetProviderPair(
            _MockResourceProvider(host="one.example"),
            _MockResourceProvider(host="two.example", energy_required=1001),
        )
    )

    with pytest.raises(TronResourceProviderError, match="disagree"):
        await provider.snapshot_for_transfer(
            call=call,
            sender_address=owner,
            maximum_fee_sun=500_000,
        )


@pytest.mark.asyncio
async def test_broadcast_gate_rejects_before_any_database_access() -> None:
    from app.services.tron_withdrawal_broadcaster import TronWithdrawalBroadcaster

    settings = SimpleNamespace(
        treasury_broadcaster_provider_id="",
        treasury_broadcaster_endpoint="",
        treasury_broadcaster_credentials_ref="",
    )
    broadcaster = TronWithdrawalBroadcaster(
        SimpleNamespace(),
        settings,
    )
    with pytest.raises(financial_execution.FinancialExecutionDisabledError):
        await broadcaster.broadcast(intent_id=uuid4())


@pytest.mark.asyncio
async def test_reconciliation_worker_is_disabled_before_provider_creation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.workers import tron_withdrawal_reconciliation as worker

    settings = SimpleNamespace(
        tron_withdrawal_reconciliation_enabled=False,
        log_level="INFO",
    )

    def ignore_logging_setup(level: str) -> None:
        del level

    def log_disabled(event: str) -> None:
        del event

    def get_test_logger(name: str) -> SimpleNamespace:
        del name
        return SimpleNamespace(error=log_disabled)

    def reject_provider_creation(configured_settings: object) -> None:
        del configured_settings
        pytest.fail("disabled worker must not initialize providers")

    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "setup_logging", ignore_logging_setup)
    monkeypatch.setattr(worker, "get_logger", get_test_logger)

    async def dispose_engine() -> None:
        return None

    monkeypatch.setattr(worker, "engine", SimpleNamespace(dispose=dispose_engine))
    monkeypatch.setattr(
        worker.TronMainnetProviderPair,
        "from_settings",
        reject_provider_creation,
    )

    assert await worker._run(once=True) == 2
