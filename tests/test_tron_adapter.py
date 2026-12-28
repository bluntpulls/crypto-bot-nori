from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from tronpy import Tron, proto
from tronpy.exceptions import AddressNotFound, TransactionNotFound
from tronpy.keys import PrivateKey
from tronpy.providers import HTTPProvider

from app.blockchain.adapters.base import TxInfo
from app.blockchain.adapters.tron import (
    TRANSACTION_RESULT_BANDWIDTH_ALLOWANCE,
    TronAdapter,
)
from app.blockchain.services.registry import AdapterRegistry
from app.core.config import Settings
from app.database.enums import AssetKind, TxDirection, TxStatus
from app.database.models import Transaction
from app.services.balance_service import BalanceService
from app.services.tron_wallet import tron_address_from_private_key
from app.services.watcher_service import WatcherService

pytestmark = pytest.mark.usefixtures("allow_financial_execution")

TXID = "a" * 64
PRIVATE_KEY = "0x" + "01" * 32
OWNER = tron_address_from_private_key(PRIVATE_KEY)
RECIPIENT = tron_address_from_private_key("0x" + "02" * 32)


class ClientContext:
    def __init__(self, client: object) -> None:
        self.client = client

    async def __aenter__(self) -> object:
        return self.client

    async def __aexit__(self, *_: object) -> None:
        return None


def adapter_for(client: object, *, max_fee_sun: int = 5_000_000) -> TronAdapter:
    return TronAdapter(
        "https://api.shasta.trongrid.io",
        max_fee_sun=max_fee_sun,
        client_factory=lambda: ClientContext(client),
    )


def shasta_execution_settings() -> Settings:
    return Settings(
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="testnet",
        DEPLOYMENT_ENV="development",
        CUSTODIAL_ENABLED=True,
        TESTNET_FINANCIAL_EXECUTION_ENABLED=True,
        TESTNET_EXECUTION_NETWORKS="tron_shasta",
        TRON_SHASTA_RPC_URL="https://api.shasta.trongrid.io",
    )


def _resource_response(**values: int) -> dict[str, int]:
    return {
        "TotalNetLimit": 43_200_000_000,
        "TotalNetWeight": 100_000,
        "TotalEnergyLimit": 180_000_000_000,
        "TotalEnergyWeight": 100_000,
        **values,
    }


def _chain_parameters(**overrides: int) -> list[dict[str, int | str]]:
    values = {
        "getTransactionFee": 1000,
        "getCreateNewAccountFeeInSystemContract": 1_000_000,
        "getCreateAccountFee": 100_000,
        "getCreateNewAccountBandwidthRate": 1,
        **overrides,
    }
    return [{"key": key, "value": value} for key, value in values.items()]


async def _offline_native_transfer():
    client = Tron(
        HTTPProvider(endpoint_uri="https://api.shasta.trongrid.io"),
        network="shasta",
    )
    return await client.trx.transfer(
        OWNER, RECIPIENT, 1_000_000
    ).build(offline=True, ref_block_id="0" * 64)


async def _fee_client(
    *,
    resources: object,
    parameters: object | None = None,
    recipient_account: object | None = None,
    resource_error: Exception | None = None,
    parameter_error: Exception | None = None,
    recipient_error: Exception | None = None,
) -> SimpleNamespace:
    transaction = await _offline_native_transfer()

    class TransferBuilder:
        async def build(self, *, offline: bool, ref_block_id: str):
            assert offline is True
            assert ref_block_id == "0" * 64
            return transaction

    client = SimpleNamespace(
        get_account_resource=AsyncMock(
            return_value=resources,
            side_effect=resource_error,
        ),
        get_latest_solid_block_id=AsyncMock(return_value="0" * 64),
        trx=SimpleNamespace(
            transfer=MagicMock(return_value=TransferBuilder())
        ),
        get_chain_parameters=AsyncMock(
            return_value=parameters if parameters is not None else _chain_parameters(),
            side_effect=parameter_error,
        ),
        get_account=AsyncMock(
            return_value=recipient_account
            if recipient_account is not None
            else {"address": RECIPIENT},
            side_effect=recipient_error,
        ),
    )
    return client


def test_registry_dispatches_only_shasta_and_rejects_unknown_networks() -> None:
    settings = Settings(
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="testnet",
        TRON_SHASTA_RPC_URL="https://api.shasta.trongrid.io",
    )
    adapter = AdapterRegistry(settings).get("tron_shasta", None, "TRX")
    assert isinstance(adapter, TronAdapter)

    with pytest.raises(ValueError):
        AdapterRegistry(settings).get("unknown", 1, "TRX")
    with pytest.raises(ValueError, match="network identity"):
        AdapterRegistry(settings).get("tron_shasta", 195, "TRX")
    with pytest.raises(ValueError, match="official Shasta"):
        TronAdapter("https://api.trongrid.io", max_fee_sun=5_000_000)


def test_tron_address_and_sun_amount_validation() -> None:
    adapter = adapter_for(object())
    assert adapter.validate_address(OWNER) == OWNER

    with pytest.raises(ValueError):
        adapter.validate_address("0x" + "1" * 40)
    with pytest.raises(ValueError):
        adapter.validate_address(OWNER[:-1] + "1")
    assert adapter._to_sun(Decimal("1.234567")) == 1_234_567
    with pytest.raises(ValueError, match="6 decimal places"):
        adapter._to_sun(Decimal("0.0000001"))


@pytest.mark.asyncio
async def test_trc20_balance_uses_verified_contract_and_six_decimals() -> None:
    contract = tron_address_from_private_key("0x" + "03" * 32)
    client = SimpleNamespace(
        trigger_constant_contract=AsyncMock(
            return_value={"constant_result": [("0" * 60) + "03e8"]}
        )
    )
    adapter = adapter_for(client)

    balance = await adapter.get_token_balance(OWNER, contract, 6)

    assert balance == Decimal("0.001")
    adapter.validate_address(contract)
    with pytest.raises(ValueError, match="six decimals"):
        await adapter.get_token_balance(OWNER, contract, 18)


@pytest.mark.asyncio
async def test_trc20_transfer_parser_matches_recipient_and_contract() -> None:
    contract = tron_address_from_private_key("0x" + "03" * 32)
    from tronpy.keys import to_raw_address

    contract_raw_hex = to_raw_address(contract).hex().lower()
    sender_topic = "0" * 24 + to_raw_address(OWNER).hex()[2:]
    recipient_topic = "0" * 24 + to_raw_address(RECIPIENT).hex()[2:]
    block = {
        "blockID": "d" * 64,
        "transactions": [{"txID": "a" * 64}],
    }
    info = {
        "log": [
            {
                "address": contract_raw_hex.removeprefix("41"),
                "topics": [
                    "ddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef",
                    sender_topic,
                    recipient_topic,
                ],
                "data": ("0" * 62) + "e8",
            }
        ]
    }
    client = SimpleNamespace(
        get_block=AsyncMock(return_value=block),
        get_transaction_info=AsyncMock(return_value=info),
    )
    adapter = adapter_for(client)

    transfers = await adapter.get_token_transfers(
        RECIPIENT,
        contract,
        10,
        10,
    )

    assert transfers == [
        {
            "tx_hash": "a" * 64,
            "block_number": 10,
            "block_hash": "d" * 64,
            "event_index": 0,
            "from": OWNER,
            "to": RECIPIENT,
            "value": 232,
            "contract_address": contract,
        }
    ]


@pytest.mark.asyncio
async def test_balance_rpc_failure_is_not_reported_as_zero() -> None:
    client = SimpleNamespace(get_account_balance=AsyncMock(side_effect=TimeoutError("timeout")))
    adapter = adapter_for(client)

    with pytest.raises(TimeoutError):
        await adapter.get_balance(OWNER)

    redis = SimpleNamespace(
        get=AsyncMock(return_value=None),
        setex=AsyncMock(),
    )
    adapters = MagicMock()
    adapters.get.return_value = SimpleNamespace(
        get_balance=AsyncMock(side_effect=TimeoutError("timeout"))
    )
    service = BalanceService(
        MagicMock(),
        SimpleNamespace(balance_cache_ttl_seconds=30),
        adapters,
        MagicMock(),
        redis,
    )
    network = SimpleNamespace(
        key="tron_shasta",
        network_family="tron",
        chain_id=None,
        native_symbol="TRX",
    )
    token = SimpleNamespace(kind=AssetKind.NATIVE, symbol="TRX")
    with pytest.raises(TimeoutError):
        await service._amount(network, token, OWNER)
    redis.setex.assert_not_awaited()


@pytest.mark.asyncio
async def test_sync_tronpy_client_methods_are_called_without_blocking_async_api() -> None:
    client = SimpleNamespace(
        get_account_balance=lambda address: Decimal("2.5")
        if address == OWNER
        else Decimal("0"),
        get_latest_block_number=lambda: 123,
    )
    adapter = adapter_for(client)

    assert await adapter.get_balance(OWNER) == Decimal("2.5")
    assert await adapter.get_latest_block() == 123


@pytest.mark.asyncio
async def test_native_incoming_scans_successful_shasta_transfer_contracts() -> None:
    blocks = {
        10: {
            "blockID": "d" * 64,
            "transactions": [
                {
                    "txID": "a" * 64,
                    "raw_data": {
                        "contract": [
                            {
                                "type": "TransferContract",
                                "parameter": {
                                    "value": {
                                        "owner_address": OWNER,
                                        "to_address": RECIPIENT,
                                        "amount": 1_250_000,
                                    }
                                },
                            },
                            {
                                "type": "TransferContract",
                                "parameter": {
                                    "value": {
                                        "owner_address": OWNER,
                                        "to_address": RECIPIENT,
                                        "amount": 2_500_000,
                                    }
                                },
                            },
                        ]
                    },
                    "ret": [
                        {"contractRet": "SUCCESS"},
                        {"contractRet": "SUCCESS"},
                    ],
                },
                {
                    "txID": "b" * 64,
                    "raw_data": {
                        "contract": [
                            {
                                "type": "TransferContract",
                                "parameter": {
                                    "value": {
                                        "owner_address": OWNER,
                                        "to_address": RECIPIENT,
                                        "amount": 9_000_000,
                                    }
                                },
                            }
                        ]
                    },
                    "ret": [{"contractRet": "REVERT"}],
                },
                {
                    "txID": "c" * 64,
                    "raw_data": {
                        "contract": [
                            {
                                "type": "TransferContract",
                                "parameter": {
                                    "value": {
                                        "owner_address": OWNER,
                                        "to_address": OWNER,
                                        "amount": 7_000_000,
                                    }
                                },
                            }
                        ]
                    },
                    "ret": [{"contractRet": "SUCCESS"}],
                },
            ]
        },
        11: {"blockID": "e" * 64, "transactions": []},
    }
    client = SimpleNamespace(
        get_block=lambda number, *, visible: blocks[number] if visible else {},
    )

    transfers = await adapter_for(client).get_native_incoming(RECIPIENT, 10, 11)

    assert transfers == [
        {
            "tx_hash": "a" * 64,
            "block_number": 10,
            "block_hash": "d" * 64,
            "event_index": 0,
            "from": OWNER,
            "to": RECIPIENT,
            "value_wei": 1_250_000,
        },
        {
            "tx_hash": "a" * 64,
            "block_number": 10,
            "block_hash": "d" * 64,
            "event_index": 1,
            "from": OWNER,
            "to": RECIPIENT,
            "value_wei": 2_500_000,
        },
    ]


@pytest.mark.asyncio
async def test_watcher_scans_shasta_and_scales_native_deposit_using_token_decimals() -> None:
    network = SimpleNamespace(
        id=1,
        key="tron_shasta",
        network_family="tron",
        chain_id=None,
        native_symbol="TRX",
        is_testnet=True,
        is_active=True,
        confirmations=2,
    )
    token = SimpleNamespace(id=7, decimals=6)
    address = SimpleNamespace(
        id=2,
        network_id=1,
        address=RECIPIENT,
        network=network,
        wallet=SimpleNamespace(id=3, user_id=4),
        last_scanned_block=10,
    )
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[token, None]),
        scalars=AsyncMock(return_value=[]),
        add=MagicMock(),
        flush=AsyncMock(),
    )
    watcher = WatcherService.__new__(WatcherService)
    watcher.adapters = MagicMock()
    adapter = SimpleNamespace(
        get_latest_block=AsyncMock(return_value=12),
        validate_address=lambda value: value,
        get_native_incoming=AsyncMock(
            return_value=[
                {
                    "tx_hash": TXID,
                    "block_number": 1,
                    "block_hash": "d" * 64,
                    "event_index": 0,
                    "from": OWNER,
                    "to": RECIPIENT,
                    "value_wei": 1_250_000,
                }
            ]
        ),
    )
    watcher.adapters.get.return_value = adapter

    await watcher._scan_address(session, address)

    adapter.get_native_incoming.assert_awaited_once_with(RECIPIENT, 1, 12)
    assert address.last_scanned_block == 12
    deposit_transaction = next(
        value
        for value in (call.args[0] for call in session.add.call_args_list)
        if isinstance(value, Transaction)
    )
    assert deposit_transaction.amount == Decimal("1.25")
    assert deposit_transaction.asset_symbol == "TRX"
    assert deposit_transaction.token_id == token.id
    assert deposit_transaction.block_hash == "d" * 64
    assert deposit_transaction.event_index == 0


@pytest.mark.asyncio
async def test_watcher_skips_mainnet_addresses_without_constructing_an_adapter() -> None:
    network = SimpleNamespace(is_active=True, is_testnet=False)
    address = SimpleNamespace(network=network)
    session = SimpleNamespace(scalar=AsyncMock(), scalars=AsyncMock())
    watcher = WatcherService.__new__(WatcherService)
    watcher.adapters = MagicMock()

    await watcher._scan_address(session, address)

    watcher.adapters.get.assert_not_called()
    session.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_watcher_pending_reconciliation_excludes_mainnet_transactions() -> None:
    session = SimpleNamespace(scalars=AsyncMock(return_value=[]))
    watcher = WatcherService.__new__(WatcherService)

    await watcher._update_pending(session)

    statement = session.scalars.await_args_list[0].args[0]
    assert "supported_networks.is_testnet IS true" in str(statement)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("network_family", "network_key", "symbol"),
    [
        ("evm", "evm_balance_failure", "ETH"),
        ("solana", "solana_balance_failure", "SOL"),
    ],
)
async def test_evm_and_solana_balance_failures_are_not_cached_as_zero(
    network_family: str,
    network_key: str,
    symbol: str,
) -> None:
    redis = SimpleNamespace(
        get=AsyncMock(return_value=None),
        setex=AsyncMock(),
    )
    adapters = MagicMock()
    adapters.get.return_value = SimpleNamespace(
        get_balance=AsyncMock(side_effect=TimeoutError("timeout"))
    )
    service = BalanceService(
        MagicMock(),
        SimpleNamespace(balance_cache_ttl_seconds=30),
        adapters,
        MagicMock(),
        redis,
    )
    network = SimpleNamespace(
        key=network_key,
        network_family=network_family,
        chain_id=1,
        native_symbol=symbol,
    )
    token = SimpleNamespace(kind=AssetKind.NATIVE, symbol=symbol)

    with pytest.raises(TimeoutError):
        await service._amount(network, token, f"test-address-{id(redis)}")
    redis.setex.assert_not_awaited()


@pytest.mark.asyncio
async def test_fee_estimate_uses_bandwidth_resources_and_dynamic_chain_fee() -> None:
    client = await _fee_client(
        resources=_resource_response(
            freeNetLimit=100,
            freeNetUsed=100,
            NetLimit=500,
            NetUsed=350,
            EnergyLimit=1000,
            EnergyUsed=900,
        ),
    )
    fee = await adapter_for(client).estimate_fee(
        from_address=OWNER,
        to_address=RECIPIENT,
        value=Decimal("1"),
    )

    unsigned = await _offline_native_transfer()
    wire_transaction = proto.tron_pb2.Transaction()
    wire_transaction.raw_data.ParseFromString(bytes.fromhex(unsigned.raw_data_hex))
    wire_transaction.signature.append(bytes(65))
    expected_size = (
        wire_transaction.ByteSize() + TRANSACTION_RESULT_BANDWIDTH_ALLOWANCE
    )
    assert fee.estimated_fee_sun == expected_size * 1000
    assert fee.estimated_fee_native == Decimal(expected_size * 1000) / 1_000_000
    assert fee.bandwidth_required == expected_size
    assert fee.bandwidth_available == 150
    assert fee.energy_required == 0
    assert fee.energy_available == 100
    assert fee.gas_limit == fee.max_fee_per_gas_wei == 0


@pytest.mark.asyncio
async def test_missing_numeric_resource_fields_follow_protobuf_zero_semantics() -> None:
    resources = TronAdapter._account_resources(
        {
            "freeNetLimit": 600,
            "TotalNetLimit": 43_200_000_000,
            "TotalEnergyLimit": 180_000_000_000,
        }
    )
    assert resources == {
        "freeNetLimit": 600,
        "freeNetUsed": 0,
        "NetLimit": 0,
        "NetUsed": 0,
        "EnergyLimit": 0,
        "EnergyUsed": 0,
    }


@pytest.mark.asyncio
async def test_zero_resource_response_is_valid_and_burn_estimate_is_exact() -> None:
    client = await _fee_client(resources=_resource_response())
    fee = await adapter_for(client).estimate_fee(
        from_address=OWNER,
        to_address=RECIPIENT,
        value=Decimal("1"),
    )
    required = TronAdapter._serialized_native_transfer_bandwidth(
        await _offline_native_transfer()
    )
    assert fee.bandwidth_required == required
    assert fee.estimated_fee_sun == required * 1000


@pytest.mark.asyncio
async def test_nonzero_staked_bandwidth_covers_full_transaction_without_burn() -> None:
    transaction = await _offline_native_transfer()
    required = TronAdapter._serialized_native_transfer_bandwidth(transaction)
    client = await _fee_client(
        resources=_resource_response(
            freeNetLimit=10,
            NetLimit=required,
            NetUsed=0,
        )
    )
    fee = await adapter_for(client).estimate_fee(
        from_address=OWNER,
        to_address=RECIPIENT,
        value=Decimal("1"),
    )
    assert fee.bandwidth_required == required
    assert fee.bandwidth_available == required
    assert fee.estimated_fee_sun == 0


@pytest.mark.asyncio
async def test_bandwidth_sources_are_not_combined_and_free_quota_uses_safe_upper_bound() -> None:
    transaction = await _offline_native_transfer()
    required = TronAdapter._serialized_native_transfer_bandwidth(transaction)
    client = await _fee_client(
        resources=_resource_response(
            freeNetLimit=required,
            NetLimit=required - 1,
        )
    )
    fee = await adapter_for(client).estimate_fee(
        from_address=OWNER,
        to_address=RECIPIENT,
        value=Decimal("1"),
    )
    assert fee.bandwidth_available == required
    assert fee.estimated_fee_sun == required * 1000


@pytest.mark.asyncio
async def test_inactive_recipient_adds_current_account_creation_fees() -> None:
    client = await _fee_client(
        resources=_resource_response(),
        recipient_error=AddressNotFound("account not found"),
    )
    fee = await adapter_for(client).estimate_fee(
        from_address=OWNER,
        to_address=RECIPIENT,
        value=Decimal("1"),
    )
    assert fee.estimated_fee_sun == 1_100_000
    assert fee.estimated_fee_native == Decimal("1.1")


@pytest.mark.asyncio
async def test_fee_cap_rejects_estimate_and_rpc_failures_propagate() -> None:
    inactive_recipient = await _fee_client(
        resources=_resource_response(),
        recipient_error=AddressNotFound("account not found"),
    )
    with pytest.raises(ValueError, match="configured maximum"):
        await adapter_for(inactive_recipient, max_fee_sun=1_000_000).estimate_fee(
            from_address=OWNER,
            to_address=RECIPIENT,
            value=Decimal("1"),
        )

    timeout_client = await _fee_client(
        resources={},
        resource_error=TimeoutError("timeout"),
    )
    with pytest.raises(TimeoutError, match="timeout"):
        await adapter_for(timeout_client).estimate_fee(
            from_address=OWNER,
            to_address=RECIPIENT,
            value=Decimal("1"),
        )

    malformed_client = await _fee_client(resources={"freeNetLimit": None})
    with pytest.raises(RuntimeError, match="resource field freeNetLimit is invalid"):
        await adapter_for(malformed_client).estimate_fee(
            from_address=OWNER,
            to_address=RECIPIENT,
            value=Decimal("1"),
        )

    empty_resources = await _fee_client(resources={})
    with pytest.raises(RuntimeError, match="resource data is unavailable"):
        await adapter_for(empty_resources).estimate_fee(
            from_address=OWNER,
            to_address=RECIPIENT,
            value=Decimal("1"),
        )
    empty_resources.get_chain_parameters.assert_not_awaited()

    missing_parameters = await _fee_client(
        resources=_resource_response(),
        parameters=[{"key": "getEnergyFee", "value": 100}],
    )
    with pytest.raises(RuntimeError, match="bandwidth fee is unavailable"):
        await adapter_for(missing_parameters).estimate_fee(
            from_address=OWNER,
            to_address=RECIPIENT,
            value=Decimal("1"),
        )

    over_cap = await _fee_client(resources=_resource_response())
    with pytest.raises(ValueError, match="configured maximum"):
        await adapter_for(over_cap, max_fee_sun=100_000).estimate_fee(
            from_address=OWNER,
            to_address=RECIPIENT,
            value=Decimal("1"),
        )


@pytest.mark.asyncio
async def test_local_signed_id_is_persisted_before_broadcast_and_verified() -> None:
    persisted: list[str] = []

    class SignedTransaction:
        txid = TXID

        def sign(self, key: object) -> SignedTransaction:
            assert key is not None
            return self

        def to_json(self) -> dict[str, object]:
            return {"raw_data": {"expiration": 1_800_000_000_000}}

    class TransferBuilder:
        async def build(
            self, *, offline: bool, ref_block_id: str
        ) -> SignedTransaction:
            assert offline is True
            assert ref_block_id == "0" * 64
            return SignedTransaction()

    class FakeTrx:
        def transfer(self, owner: str, recipient: str, amount: int) -> TransferBuilder:
            assert (owner, recipient, amount) == (OWNER, RECIPIENT, 1_000_000)
            return TransferBuilder()

    async def broadcast(transaction: SignedTransaction) -> dict[str, object]:
        assert transaction.txid == TXID
        assert persisted == [TXID]
        return {"result": True, "txid": TXID}

    client = SimpleNamespace(
        trx=FakeTrx(),
        get_latest_solid_block_id=AsyncMock(return_value="0" * 64),
        broadcast=broadcast,
    )
    adapter = adapter_for(client)

    async def on_signed(txid: str, expiration_ms: int | None) -> None:
        persisted.append(txid)
        assert expiration_ms == 1_800_000_000_000

    result = await adapter.send_transaction(
        private_key=PRIVATE_KEY,
        from_address=OWNER,
        to_address=RECIPIENT,
        value=Decimal("1"),
        on_signed=on_signed,
        execution_settings=shasta_execution_settings(),
    )
    assert result.tx_hash == TXID
    assert persisted == [TXID]


@pytest.mark.asyncio
async def test_tron_send_requires_durable_persistence_callback() -> None:
    client = SimpleNamespace(get_latest_solid_block_id=AsyncMock())
    with pytest.raises(RuntimeError, match="durable transaction identity"):
        await adapter_for(client).send_transaction(
            private_key=PRIVATE_KEY,
            from_address=OWNER,
            to_address=RECIPIENT,
            value=Decimal("1"),
            execution_settings=shasta_execution_settings(),
        )
    client.get_latest_solid_block_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_tronpy_offline_build_signs_locally_calculated_transaction_id() -> None:
    client = Tron(
        HTTPProvider(endpoint_uri="https://api.shasta.trongrid.io"),
        network="shasta",
    )
    signing_key = PrivateKey(bytes.fromhex(PRIVATE_KEY.removeprefix("0x")))

    transaction = await client.trx.transfer(
        OWNER, RECIPIENT, 1_000_000
    ).build(offline=True, ref_block_id="0" * 64)
    local_txid = proto.calculate_txid_from_raw_data(transaction._raw_data)
    signed = transaction.sign(signing_key)

    assert transaction.txid == local_txid
    assert signed.txid == local_txid
    assert len(signed.to_json()["signature"]) == 1


@pytest.mark.asyncio
async def test_broadcast_id_mismatch_fails_after_signed_id_persistence() -> None:
    persisted: list[str] = []

    class SignedTransaction:
        txid = TXID

        def sign(self, _key: object) -> SignedTransaction:
            return self

        def to_json(self) -> dict[str, object]:
            return {"raw_data": {"expiration": 1_800_000_000_000}}

    class TransferBuilder:
        async def build(
            self, *, offline: bool, ref_block_id: str
        ) -> SignedTransaction:
            assert offline is True
            assert ref_block_id == "0" * 64
            return SignedTransaction()

    async def broadcast(_transaction: SignedTransaction) -> dict[str, object]:
        return {"result": True, "txid": "b" * 64}

    client = SimpleNamespace(
        trx=SimpleNamespace(transfer=MagicMock(return_value=TransferBuilder())),
        get_latest_solid_block_id=AsyncMock(return_value="0" * 64),
        broadcast=broadcast,
    )
    adapter = adapter_for(client)

    async def on_signed(txid: str, expiration_ms: int | None) -> None:
        persisted.append(txid)
        assert expiration_ms == 1_800_000_000_000

    with pytest.raises(RuntimeError, match="did not match"):
        await adapter.send_transaction(
            private_key=PRIVATE_KEY,
            from_address=OWNER,
            to_address=RECIPIENT,
            value=Decimal("1"),
            on_signed=on_signed,
            execution_settings=shasta_execution_settings(),
        )
    assert persisted == [TXID]


@pytest.mark.asyncio
async def test_transaction_lookup_handles_not_found_and_solid_confirmations() -> None:
    client = SimpleNamespace(
        get_transaction=AsyncMock(
            return_value={"txID": TXID, "ret": [{"contractRet": "SUCCESS"}]}
        ),
        get_transaction_info=AsyncMock(
            return_value={
                "id": TXID,
                "blockNumber": 100,
                "receipt": {"result": "SUCCESS"},
            }
        ),
        get_latest_solid_block_number=AsyncMock(return_value=104),
    )
    adapter = adapter_for(client)
    info = await adapter.get_transaction(TXID)
    assert info.status == "success"
    assert info.confirmations == 5
    client.get_transaction_info.assert_awaited_once()

    client.get_transaction.side_effect = TransactionNotFound
    pending = await adapter.get_transaction(TXID)
    assert pending.status == "pending"
    assert pending.block_number is None
    client.get_transaction_info.assert_awaited_once()


@pytest.mark.asyncio
async def test_expired_transaction_requires_solidified_absence_before_failure() -> None:
    expiration_ms = 1_800_000_000_000
    client = SimpleNamespace(
        get_transaction=AsyncMock(side_effect=TransactionNotFound),
        get_transaction_info=AsyncMock(),
        get_solid_transaction=AsyncMock(side_effect=TransactionNotFound),
        get_latest_solid_block=AsyncMock(
            return_value={
                "block_header": {"raw_data": {"timestamp": expiration_ms + 1}}
            }
        ),
    )

    info = await adapter_for(client).reconcile_transaction(TXID, expiration_ms)

    assert info.status == "expired"
    assert info.tx_hash == TXID
    client.get_solid_transaction.assert_awaited_once_with(TXID)


@pytest.mark.asyncio
async def test_unexpired_or_rpc_error_transaction_is_not_marked_expired() -> None:
    expiration_ms = 1_800_000_000_000
    client = SimpleNamespace(
        get_transaction=AsyncMock(side_effect=TransactionNotFound),
        get_transaction_info=AsyncMock(),
        get_solid_transaction=AsyncMock(side_effect=TransactionNotFound),
        get_latest_solid_block=AsyncMock(
            return_value={
                "block_header": {"raw_data": {"timestamp": expiration_ms}}
            }
        ),
    )

    info = await adapter_for(client).reconcile_transaction(TXID, expiration_ms)

    assert info.status == "pending"

    client.get_latest_solid_block.side_effect = TimeoutError("RPC timeout")
    with pytest.raises(TimeoutError, match="RPC timeout"):
        await adapter_for(client).reconcile_transaction(TXID, expiration_ms)


@pytest.mark.asyncio
async def test_solidified_transaction_is_never_marked_expired() -> None:
    client = SimpleNamespace(
        get_transaction=AsyncMock(side_effect=TransactionNotFound),
        get_transaction_info=AsyncMock(),
        get_solid_transaction=AsyncMock(return_value={"txID": TXID}),
        get_solid_transaction_info=AsyncMock(side_effect=TransactionNotFound),
        get_latest_solid_block=AsyncMock(),
        get_latest_solid_block_number=AsyncMock(return_value=100),
    )

    info = await adapter_for(client).reconcile_transaction(
        TXID,
        1_700_000_000_000,
    )

    assert info.status == "pending"
    client.get_solid_transaction.assert_awaited_once_with(TXID)
    client.get_solid_transaction_info.assert_awaited_once_with(TXID)
    client.get_latest_solid_block.assert_not_awaited()


@pytest.mark.asyncio
async def test_solidified_lookup_reconciles_transaction_not_seen_by_full_node() -> None:
    client = SimpleNamespace(
        get_transaction=AsyncMock(side_effect=TransactionNotFound),
        get_transaction_info=AsyncMock(),
        get_solid_transaction=AsyncMock(
            return_value={"txID": TXID, "ret": [{"contractRet": "SUCCESS"}]}
        ),
        get_solid_transaction_info=AsyncMock(
            return_value={
                "id": TXID,
                "blockNumber": 100,
                "receipt": {"result": "SUCCESS"},
            }
        ),
        get_latest_solid_block_number=AsyncMock(return_value=109),
    )

    info = await adapter_for(client).reconcile_transaction(
        TXID,
        1_800_000_000_000,
    )

    assert info.status == "success"
    assert info.block_number == 100
    assert info.confirmations == 10


@pytest.mark.asyncio
async def test_watcher_fails_expired_tron_withdrawal_after_solidified_absence() -> None:
    transaction = SimpleNamespace(
        id=1,
        user_id=1,
        wallet_id=1,
        network_id=1,
        direction=TxDirection.WITHDRAWAL,
        status=TxStatus.PENDING,
        tx_hash=TXID,
        tx_expiration_ms=1_800_000_000_000,
        transfer_quote_id=None,
        confirmations=0,
        block_number=None,
        error_message=None,
    )
    network = SimpleNamespace(
        key="tron_shasta",
        network_family="tron",
        chain_id=None,
        native_symbol="TRX",
        confirmations=20,
    )
    session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[transaction], []]),
        get=AsyncMock(return_value=network),
        scalar=AsyncMock(return_value=None),
    )
    watcher = WatcherService.__new__(WatcherService)
    watcher.adapters = MagicMock()
    adapter = SimpleNamespace(
        reconcile_transaction=AsyncMock(
            return_value=TxInfo(
                tx_hash=TXID,
                status="expired",
                block_number=None,
                confirmations=0,
                from_address=None,
                to_address=None,
                value_wei=0,
            )
        )
    )
    watcher.adapters.get.return_value = adapter

    await watcher._update_pending(session)

    assert transaction.status == TxStatus.FAILED
    assert transaction.error_message == "Transaction expired without solidified inclusion"
    adapter.reconcile_transaction.assert_awaited_once_with(
        TXID,
        1_800_000_000_000,
    )
