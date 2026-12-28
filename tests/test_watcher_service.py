from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import app.api.dependencies.auth as auth_module
import app.api.routes.operations as operations_module
import app.services.watcher_service as watcher_module
from app.api.dependencies.auth import require_operator_auth
from app.blockchain.adapters.base import TxInfo
from app.blockchain.adapters.evm import EvmAdapter
from app.database.enums import AssetKind, TxDirection, TxStatus, UserStatus
from app.services.watcher_service import WatcherService


def test_watcher_deposit_query_includes_trc20_tokens() -> None:
    from pathlib import Path

    source = (
        Path(watcher_module.__file__).read_text(encoding="utf-8")
    )
    assert (
        "SupportedToken.kind.in_((AssetKind.ERC20, AssetKind.TRC20, AssetKind.SPL))"
        in source
    )


class _Savepoint:
    def __init__(self, events):
        self.events = events

    async def __aenter__(self):
        self.events.append("begin")
        return self

    async def __aexit__(self, exc_type, _exc, _traceback):
        self.events.append("rollback" if exc_type else "release")
        return False


class _Session:
    def __init__(self, addresses, events):
        self.addresses = addresses
        self.events = events
        self.scalars = AsyncMock(return_value=addresses)
        self.commit = AsyncMock()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    def begin_nested(self):
        return _Savepoint(self.events)


@pytest.mark.asyncio
async def test_failed_address_scan_rolls_back_only_its_savepoint(monkeypatch):
    events = []
    addresses = [
        type("WalletAddressStub", (), {"id": 1})(),
        type("WalletAddressStub", (), {"id": 2})(),
    ]
    session = _Session(addresses, events)
    watcher = WatcherService.__new__(WatcherService)
    watcher._scan_address = AsyncMock(side_effect=[RuntimeError("provider error"), None])
    watcher._update_pending = AsyncMock()
    watcher._check_deposit_reorgs = AsyncMock()
    watcher._credit_confirmed_deposits = AsyncMock()
    watcher._pending_deposit_notifications = AsyncMock(return_value=[])
    monkeypatch.setattr(watcher_module, "SessionLocal", lambda: session)

    await watcher.run_once()

    assert events == ["begin", "rollback", "begin", "release"]
    watcher._scan_address.assert_has_awaits(
        [
            ((session, addresses[0]),),
            ((session, addresses[1]),),
        ]
    )
    watcher._update_pending.assert_awaited_once_with(session)
    watcher._credit_confirmed_deposits.assert_awaited_once_with(session)
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_evm_watcher_verifies_rpc_chain_before_scanning() -> None:
    events = []
    adapter = SimpleNamespace(
        verify_network_identity=AsyncMock(
            side_effect=lambda: events.append("identity")
        ),
        get_latest_block=AsyncMock(
            side_effect=lambda: events.append("latest") or 100
        ),
        get_native_incoming=AsyncMock(return_value=[]),
        validate_address=lambda value: value,
    )
    watcher = WatcherService.__new__(WatcherService)
    watcher.adapters = MagicMock()
    watcher.adapters.get.return_value = adapter
    network = SimpleNamespace(
        id=1,
        key="base_sepolia",
        chain_id=84532,
        native_symbol="ETH",
        network_family="evm",
        is_active=True,
        is_testnet=True,
        confirmations=2,
    )
    address = SimpleNamespace(
        address="0x" + "1" * 40,
        network=network,
        last_scanned_block=100,
    )
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=SimpleNamespace(id=1, decimals=18)),
        scalars=AsyncMock(return_value=[]),
    )

    await watcher._scan_address(session, address)

    assert events[:2] == ["identity", "latest"]
    adapter.get_native_incoming.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("required_confirmations", "observed_confirmations", "expected_status"),
    [
        (0, 0, TxStatus.CONFIRMING),
        (12, 11, TxStatus.CONFIRMING),
        (12, 12, TxStatus.CONFIRMED),
    ],
)
@pytest.mark.parametrize(
    ("network_key", "chain_id", "native_symbol", "rpc_key"),
    (
        ("ethereum_mainnet", 1, "ETH", "ethereum"),
        ("bsc_mainnet", 56, "BNB", "bsc"),
        ("polygon_mainnet", 137, "POL", "polygon"),
    ),
)
async def test_evm_mainnet_deposit_requires_receipt_and_positive_threshold(
    required_confirmations,
    observed_confirmations,
    expected_status,
    network_key,
    chain_id,
    native_symbol,
    rpc_key,
):
    block_hash = "ab" * 32
    network = SimpleNamespace(
        id=1,
        key=network_key,
        chain_id=chain_id,
        native_symbol=native_symbol,
        network_family="evm",
        is_testnet=False,
        confirmations=required_confirmations,
    )
    token = SimpleNamespace(
        kind=AssetKind.NATIVE,
        decimals=18,
        contract_address=None,
    )
    deposit = SimpleNamespace(contract_address=None)
    transaction = SimpleNamespace(
        id=7,
        network_id=network.id,
        token_id=1,
        tx_hash="0x" + "cd" * 32,
        to_address="0x" + "33" * 20,
        amount=Decimal("1"),
        event_index=-1,
        block_hash=block_hash,
        block_number=100,
        direction=TxDirection.DEPOSIT,
        status=TxStatus.PENDING,
        confirmations=0,
        transfer_quote_id=None,
        fee_amount=None,
        network_fee_usd=None,
        network_fee_is_actual=False,
        error_message=None,
    )
    provider = SimpleNamespace(
        verify_network_identity=AsyncMock(),
        get_transaction_info=AsyncMock(
            return_value=TxInfo(
                tx_hash=transaction.tx_hash,
                status="success",
                block_number=100,
                confirmations=observed_confirmations,
                from_address="0x" + "22" * 20,
                to_address=transaction.to_address,
                value_wei=10**18,
                block_hash=block_hash,
            )
        ),
        verify_native_transfer_event=AsyncMock(return_value=True),
    )
    watcher = WatcherService.__new__(WatcherService)
    watcher._ethereum_mainnet_provider = (
        provider if network_key == "ethereum_mainnet" else None
    )
    watcher._evm_mainnet_providers = {rpc_key: provider}
    watcher._verified_evm_networks = set()
    session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[transaction], []]),
        get=AsyncMock(side_effect=[network, token]),
        scalar=AsyncMock(return_value=deposit),
    )

    await watcher._update_pending(session)

    assert transaction.status == expected_status
    provider.verify_native_transfer_event.assert_awaited_once_with(
        transaction_hash=transaction.tx_hash,
        recipient=transaction.to_address,
        amount_wei=10**18,
        expected_block_hash=block_hash,
    )


@pytest.mark.asyncio
async def test_evm_mainnet_token_deposit_revalidates_exact_transfer_identity():
    contract = "0x" + "11" * 20
    recipient = "0x" + "33" * 20
    tx_hash = "0x" + "cd" * 32
    block_hash = "ab" * 32
    provider = SimpleNamespace(verify_token_transfer_event=AsyncMock(return_value=True))
    transaction = SimpleNamespace(
        tx_hash=tx_hash,
        to_address=recipient,
        amount=Decimal("2.500001"),
        event_index=9,
        block_hash=block_hash,
    )
    deposit = SimpleNamespace(contract_address=contract)
    token = SimpleNamespace(
        kind=AssetKind.ERC20,
        decimals=6,
        contract_address=contract,
    )

    assert await WatcherService._verify_evm_mainnet_deposit(
        provider,
        transaction,
        deposit,
        token,
    )
    provider.verify_token_transfer_event.assert_awaited_once_with(
        transaction_hash=tx_hash,
        event_index=9,
        recipient=recipient,
        contract=contract,
        amount_base_units=2_500_001,
        expected_block_hash=block_hash,
    )


@pytest.mark.asyncio
async def test_new_evm_address_bootstraps_from_creation_time_and_resumes_in_chunks() -> None:
    created_at = datetime(2026, 1, 1, tzinfo=UTC)
    adapter = SimpleNamespace(
        verify_network_identity=AsyncMock(),
        get_latest_block=AsyncMock(return_value=150),
        get_block_number_at_or_before=AsyncMock(return_value=80),
        get_native_incoming=AsyncMock(return_value=[]),
        get_token_transfers=AsyncMock(return_value=[]),
        validate_address=lambda value: value,
    )
    watcher = WatcherService.__new__(WatcherService)
    watcher.adapters = MagicMock()
    watcher.adapters.get.return_value = adapter
    network = SimpleNamespace(
        id=1,
        key="ethereum",
        chain_id=11155111,
        native_symbol="ETH",
        network_family="evm",
        is_active=True,
        is_testnet=True,
        confirmations=2,
    )
    address = SimpleNamespace(
        id=1,
        address="0x" + "1" * 40,
        network=network,
        last_scanned_block=0,
        deposit_scan_state="pending_bootstrap",
        created_at=created_at,
    )
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=SimpleNamespace(id=1, decimals=18)),
        scalars=AsyncMock(return_value=[]),
    )

    await watcher._scan_address(session, address)

    assert address.last_scanned_block == 120
    assert address.deposit_scan_state == "bootstrapping"
    adapter.get_block_number_at_or_before.assert_awaited_once_with(
        int((created_at - timedelta(minutes=15)).timestamp()),
        latest_block=150,
    )
    assert [
        (call.args[1], call.args[2])
        for call in adapter.get_native_incoming.await_args_list
    ] == [(51, 90), (91, 120)]

    await watcher._scan_address(session, address)

    assert address.last_scanned_block == 150
    assert address.deposit_scan_state == "active"
    adapter.get_block_number_at_or_before.assert_awaited_once()
    assert [
        (call.args[1], call.args[2])
        for call in adapter.get_native_incoming.await_args_list
    ] == [(51, 90), (91, 120), (91, 130), (131, 150)]


@pytest.mark.asyncio
async def test_backfill_required_address_resumes_from_genesis_in_bounded_chunks() -> None:
    adapter = SimpleNamespace(
        verify_network_identity=AsyncMock(),
        get_latest_block=AsyncMock(return_value=100),
        get_native_incoming=AsyncMock(return_value=[]),
        get_token_transfers=AsyncMock(return_value=[]),
        validate_address=lambda value: value,
    )
    watcher = WatcherService.__new__(WatcherService)
    watcher.adapters = MagicMock()
    watcher.adapters.get.return_value = adapter
    network = SimpleNamespace(
        id=1,
        key="ethereum",
        chain_id=11155111,
        native_symbol="ETH",
        network_family="evm",
        is_active=True,
        is_testnet=True,
        confirmations=2,
    )
    address = SimpleNamespace(
        id=1,
        address="0x" + "1" * 40,
        network=network,
        last_scanned_block=0,
        deposit_scan_state="bootstrapping",
    )
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=SimpleNamespace(id=1, decimals=18)),
        scalars=AsyncMock(return_value=[]),
    )

    await watcher._scan_address(session, address)
    assert address.last_scanned_block == 40
    assert address.deposit_scan_state == "bootstrapping"

    await watcher._scan_address(session, address)
    assert address.last_scanned_block == 80
    assert address.deposit_scan_state == "bootstrapping"

    await watcher._scan_address(session, address)
    assert address.last_scanned_block == 100
    assert address.deposit_scan_state == "active"
    assert [
        (call.args[1], call.args[2])
        for call in adapter.get_native_incoming.await_args_list
    ] == [(1, 40), (11, 50), (51, 80), (51, 90), (91, 100)]


def test_backfill_status_and_start_routes_require_operator_auth_and_preserve_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = []
    network = SimpleNamespace(
        id=1,
        key="ethereum",
        chain_id=11155111,
        native_symbol="ETH",
        network_family="evm",
        is_testnet=True,
        is_active=True,
    )
    user = SimpleNamespace(status=UserStatus.ACTIVE)
    wallet = SimpleNamespace(
        id=9,
        network_id=network.id,
        is_active=True,
        status="active",
        user=user,
    )
    created_at = datetime.now(UTC)
    address = SimpleNamespace(
        id=7,
        network=network,
        wallet=wallet,
        address="0x3165A59CC263178975c150D1AA918192B91ccdfa",
        deposit_scan_state="backfill_required",
        last_scanned_block=321,
    )
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=address),
        execute=AsyncMock(
            return_value=[
                (7, "ethereum", "backfill_required", 321, created_at)
            ]
        ),
        flush=AsyncMock(),
        begin=lambda: _Savepoint(events),
    )
    adapter = EvmAdapter.__new__(EvmAdapter)
    adapter_registry = SimpleNamespace(get=MagicMock(return_value=adapter))

    class _SessionContext:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *_args):
            return None

    test_settings = SimpleNamespace(network_mode="testnet")
    monkeypatch.setattr(operations_module, "get_settings", lambda: test_settings)
    monkeypatch.setattr(
        auth_module,
        "get_settings",
        lambda: SimpleNamespace(operator_api_token="operator-test-token"),
    )
    monkeypatch.setattr(
        operations_module,
        "AdapterRegistry",
        lambda _settings: adapter_registry,
    )
    monkeypatch.setattr(
        operations_module,
        "SessionLocal",
        _SessionContext,
    )

    app = FastAPI()
    app.include_router(operations_module.router)
    with TestClient(app) as client:
        assert client.get("/admin/operations/deposit-backfills").status_code == 401
        assert (
            client.post("/admin/operations/deposit-backfills/7").status_code == 401
        )
        headers = {"Authorization": "Bearer operator-test-token"}
        status_response = client.get(
            "/admin/operations/deposit-backfills",
            headers=headers,
        )
        assert status_response.status_code == 200
        assert status_response.json() == [
            {
                "address_id": 7,
                "network": "ethereum",
                "scan_state": "backfill_required",
                "last_scanned_block": 321,
                "created_at": created_at.isoformat(),
            }
        ]

        result = client.post(
            "/admin/operations/deposit-backfills/7",
            headers=headers,
        )
        assert result.status_code == 202
        assert result.json() == {
            "address_id": 7,
            "network": "ethereum",
            "scan_state": "bootstrapping",
            "last_scanned_block": 0,
            "started": True,
        }

        address.last_scanned_block = 25
        result = client.post(
            "/admin/operations/deposit-backfills/7",
            headers=headers,
        )
        assert result.status_code == 202
        assert result.json()["started"] is False
        assert result.json()["last_scanned_block"] == 25

    assert address.deposit_scan_state == "bootstrapping"
    assert address.last_scanned_block == 25
    assert adapter_registry.get.call_count == 2
    assert session.flush.await_count == 1

    assert any(
        dependency.dependency is require_operator_auth
        for dependency in operations_module.router.dependencies
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid_case",
    [
        "inactive_network",
        "mainnet_network",
        "inactive_wallet",
        "blocked_user",
        "wallet_network_mismatch",
        "unsupported_family",
        "unsupported_adapter",
        "mainnet_chain",
        "invalid_address",
        "mainnet_mode",
    ],
)
async def test_backfill_start_rejects_unsafe_address_or_network_states(
    monkeypatch: pytest.MonkeyPatch,
    invalid_case: str,
) -> None:
    network = SimpleNamespace(
        id=1,
        key="ethereum",
        chain_id=11155111,
        native_symbol="ETH",
        network_family="evm",
        is_testnet=True,
        is_active=True,
    )
    user = SimpleNamespace(status=UserStatus.ACTIVE)
    wallet = SimpleNamespace(
        network_id=network.id,
        is_active=True,
        status="active",
        user=user,
    )
    address = SimpleNamespace(
        id=7,
        network=network,
        wallet=wallet,
        address="0x" + "1" * 40,
        deposit_scan_state="backfill_required",
        last_scanned_block=321,
    )

    if invalid_case == "inactive_network":
        network.is_active = False
    elif invalid_case == "mainnet_network":
        network.is_testnet = False
    elif invalid_case == "inactive_wallet":
        wallet.is_active = False
    elif invalid_case == "blocked_user":
        user.status = UserStatus.BLOCKED
    elif invalid_case == "wallet_network_mismatch":
        wallet.network_id = 2
    elif invalid_case == "unsupported_family":
        network.network_family = "unsupported"
    elif invalid_case == "mainnet_chain":
        network.chain_id = 1
    elif invalid_case == "mainnet_mode":
        network_mode = "mainnet"
    else:
        network_mode = "testnet"
    if invalid_case != "mainnet_mode":
        network_mode = "testnet"

    session = SimpleNamespace(
        scalar=AsyncMock(return_value=address),
        flush=AsyncMock(),
        begin=lambda: _Savepoint([]),
    )

    class _SessionContext:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *_args):
            return None

    adapter = SimpleNamespace(
        validate_address=MagicMock(
            side_effect=ValueError("invalid") if invalid_case == "invalid_address" else None,
        )
    )
    registry = SimpleNamespace(get=MagicMock(return_value=adapter))
    if invalid_case in {"unsupported_adapter", "mainnet_chain"}:
        registry.get.side_effect = ValueError("adapter unavailable")
    monkeypatch.setattr(
        operations_module,
        "get_settings",
        lambda: SimpleNamespace(network_mode=network_mode),
    )
    monkeypatch.setattr(
        operations_module,
        "AdapterRegistry",
        lambda _settings: registry,
    )
    monkeypatch.setattr(operations_module, "SessionLocal", _SessionContext)

    with pytest.raises(HTTPException) as exc_info:
        await operations_module.start_deposit_backfill(7)

    expected_status = 422 if invalid_case == "invalid_address" else 409
    assert exc_info.value.status_code == expected_status
    assert address.deposit_scan_state == "backfill_required"
    assert address.last_scanned_block == 321
    assert session.flush.await_count == 0


@pytest.mark.asyncio
async def test_legacy_zero_checkpoint_is_marked_for_explicit_backfill() -> None:
    watcher = WatcherService.__new__(WatcherService)
    watcher.adapters = MagicMock()
    address = SimpleNamespace(
        id=1,
        address="0x" + "1" * 40,
        network=SimpleNamespace(
            key="ethereum",
            is_active=True,
            is_testnet=True,
            network_family="evm",
        ),
        last_scanned_block=0,
        deposit_scan_state="legacy",
    )

    await watcher._scan_address(SimpleNamespace(), address)

    assert address.deposit_scan_state == "backfill_required"
    watcher.adapters.get.assert_not_called()


@pytest.mark.asyncio
async def test_new_non_evm_address_is_marked_for_backfill_without_timestamp_resolver() -> None:
    watcher = WatcherService.__new__(WatcherService)
    watcher.adapters = MagicMock()
    address = SimpleNamespace(
        id=1,
        address="solana-address",
        network=SimpleNamespace(
            key="solana",
            is_active=True,
            is_testnet=True,
            network_family="solana",
        ),
        last_scanned_block=0,
        deposit_scan_state="pending_bootstrap",
        created_at=datetime.now(UTC),
    )

    await watcher._scan_address(SimpleNamespace(), address)

    assert address.deposit_scan_state == "backfill_required"
    watcher.adapters.get.assert_not_called()


@pytest.mark.asyncio
async def test_evm_watcher_fails_closed_without_chain_identity_check() -> None:
    adapter = SimpleNamespace(get_latest_block=AsyncMock(return_value=100))
    watcher = WatcherService.__new__(WatcherService)
    watcher.adapters = MagicMock()
    watcher.adapters.get.return_value = adapter
    network = SimpleNamespace(
        id=1,
        key="base_sepolia",
        chain_id=84532,
        native_symbol="ETH",
        network_family="evm",
        is_active=True,
        is_testnet=True,
    )
    address = SimpleNamespace(
        address="0x" + "1" * 40,
        network=network,
        last_scanned_block=1,
        deposit_scan_state="legacy",
    )
    session = SimpleNamespace(scalar=AsyncMock(), scalars=AsyncMock())

    with pytest.raises(RuntimeError, match="cannot verify"):
        await watcher._scan_address(session, address)

    adapter.get_latest_block.assert_not_awaited()


@pytest.mark.asyncio
async def test_evm_pending_confirmation_verifies_rpc_identity_first() -> None:
    events = []
    network = SimpleNamespace(
        id=1,
        key="base_sepolia",
        chain_id=84532,
        native_symbol="ETH",
        network_family="evm",
        confirmations=2,
    )
    transaction = SimpleNamespace(
        network_id=1,
        tx_hash="0x" + "a" * 64,
        tx_expiration_ms=None,
        confirmations=0,
        block_number=None,
        block_hash=None,
        fee_amount=None,
        network_fee_is_actual=False,
        network_fee_usd=None,
        transfer_quote_id=None,
        direction=TxDirection.DEPOSIT,
        status=TxStatus.CONFIRMING,
    )

    async def get_transaction(tx_hash: str) -> TxInfo:
        assert tx_hash == transaction.tx_hash
        events.append("transaction")
        return TxInfo(
            tx_hash=transaction.tx_hash,
            status="pending",
            block_number=None,
            confirmations=0,
            from_address=None,
            to_address=None,
            value_wei=0,
        )

    adapter = SimpleNamespace(
        verify_network_identity=AsyncMock(
            side_effect=lambda: events.append("identity")
        ),
        get_transaction=AsyncMock(side_effect=get_transaction),
    )
    watcher = WatcherService.__new__(WatcherService)
    watcher.adapters = MagicMock()
    watcher.adapters.get.return_value = adapter
    session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[transaction], []]),
        get=AsyncMock(return_value=network),
    )

    await watcher._update_pending(session)

    assert events == ["identity", "transaction"]


@pytest.mark.asyncio
async def test_evm_reorg_check_verifies_rpc_identity_before_block_hash() -> None:
    events = []
    block_hash = "ab" * 32
    network = SimpleNamespace(
        id=1,
        key="base_sepolia",
        chain_id=84532,
        native_symbol="ETH",
        network_family="evm",
    )
    deposit = SimpleNamespace(ledger_state="pending")
    transaction = SimpleNamespace(
        network_id=1,
        block_number=10,
        block_hash=block_hash,
        tx_hash="0x" + "a" * 64,
    )

    async def get_block_hash(block_number: int) -> str:
        assert block_number == transaction.block_number
        events.append("block_hash")
        return block_hash

    adapter = SimpleNamespace(
        verify_network_identity=AsyncMock(
            side_effect=lambda: events.append("identity")
        ),
        get_block_hash=AsyncMock(side_effect=get_block_hash),
    )
    watcher = WatcherService.__new__(WatcherService)
    watcher.adapters = MagicMock()
    watcher.adapters.get.return_value = adapter
    session = SimpleNamespace(
        execute=AsyncMock(return_value=[(deposit, transaction)]),
        get=AsyncMock(return_value=network),
    )

    await watcher._check_deposit_reorgs(session)

    assert events == ["identity", "block_hash"]
def _solana_mainnet_backfill_address(checkpoint: int) -> SimpleNamespace:
    return SimpleNamespace(
        id=11,
        address="So11111111111111111111111111111111111111112",
        network=SimpleNamespace(
            id=13,
            key="solana_mainnet",
            chain_id=101,
            native_symbol="SOL",
            network_family="solana",
            is_active=True,
            is_testnet=False,
            confirmations=1,
        ),
        last_scanned_block=checkpoint,
        deposit_scan_state="backfill_required",
    )


@pytest.mark.asyncio
async def test_new_solana_mainnet_address_starts_watching_from_current_slot() -> None:
    adapter = SimpleNamespace(
        verify_network_identity=AsyncMock(),
        get_latest_block=AsyncMock(return_value=250_000_000),
    )
    watcher = WatcherService.__new__(WatcherService)
    watcher.adapters = MagicMock()
    watcher.adapters.get.return_value = adapter
    address = _solana_mainnet_backfill_address(0)

    await watcher._scan_address(SimpleNamespace(), address)

    assert address.last_scanned_block == 250_000_000
    assert address.deposit_scan_state == "active"
    adapter.verify_network_identity.assert_awaited_once()


@pytest.mark.asyncio
async def test_solana_mainnet_backfill_with_checkpoint_still_requires_operator() -> None:
    watcher = WatcherService.__new__(WatcherService)
    watcher.adapters = MagicMock()
    address = _solana_mainnet_backfill_address(123)

    await watcher._scan_address(SimpleNamespace(), address)

    assert address.last_scanned_block == 123
    assert address.deposit_scan_state == "backfill_required"
    watcher.adapters.get.assert_not_called()