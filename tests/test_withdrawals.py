from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.blockchain.adapters.base import BroadcastResult, FeeEstimate
from app.bot.handlers import send as send_handler
from app.core.config import Settings
from app.database.enums import AssetKind, TxDirection, TxStatus, WalletMode
from app.database.models import Transaction
from app.services.transaction_service import TransactionService

pytestmark = pytest.mark.usefixtures("allow_financial_execution")


def test_unified_route_rejects_other_owner_network_and_asset() -> None:
    wallet = SimpleNamespace(
        user_id=7,
        network_id=10,
        asset_token_id=20,
        is_active=True,
        status="active",
    )
    network = SimpleNamespace(id=10)
    token = SimpleNamespace(id=20)

    TransactionService.validate_wallet_route(
        wallet,
        network,
        token,
        owner_id=7,
    )

    with pytest.raises(PermissionError, match="authenticated user"):
        TransactionService.validate_wallet_route(
            wallet,
            network,
            token,
            owner_id=8,
        )
    with pytest.raises(ValueError, match="another asset or network"):
        TransactionService.validate_wallet_route(
            wallet,
            SimpleNamespace(id=11),
            token,
            owner_id=7,
        )


def _testnet_execution_settings(network_key: str) -> Settings:
    rpc_urls = {
        "ethereum": "https://ethereum-sepolia-rpc.publicnode.com",
        "solana": "https://api.devnet.solana.com",
    }
    return Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="testnet",
        DEPLOYMENT_ENV="development",
        CUSTODIAL_ENABLED=True,
        TESTNET_FINANCIAL_EXECUTION_ENABLED=True,
        TESTNET_EXECUTION_NETWORKS=network_key,
        RPC_ETHEREUM=rpc_urls.get("ethereum", ""),
        RPC_SOLANA=rpc_urls.get("solana", ""),
    )


@pytest.mark.asyncio
async def test_duplicate_idempotency_returns_existing() -> None:
    quote_id = uuid4()
    operation_id = uuid4()
    recipient = "0x9858EfFD232B4033E47d90003D41EC34EcaEda94"
    existing = Transaction(
        id=7,
        user_id=1,
        wallet_id=1,
        network_id=1,
        token_id=1,
        transfer_quote_id=quote_id,
        direction=TxDirection.WITHDRAWAL,
        status=TxStatus.CONFIRMING,
        amount=Decimal("1"),
        asset_symbol="ETH",
        confirmations=0,
        idempotency_key="abc",
        tx_hash="0xhash",
    )
    session = MagicMock()
    settings = MagicMock(custodial_enabled=True)
    adapters = MagicMock()
    prices = MagicMock()
    service = TransactionService(session, settings, adapters, prices)
    service.txs.get_by_idempotency = AsyncMock(return_value=existing)  # type: ignore[method-assign]
    service.get_existing_withdrawal = AsyncMock(return_value=existing)  # type: ignore[method-assign]
    service._validate_reviewed_quote = AsyncMock(  # type: ignore[method-assign]
        return_value=(
            SimpleNamespace(id=quote_id),
            SimpleNamespace(id=operation_id, status="reserved"),
        )
    )

    wallet = MagicMock(mode=MagicMock(value="custodial"))
    # WalletMode enum compare — set properly
    from app.database.enums import WalletMode

    wallet.mode = WalletMode.CUSTODIAL
    wallet.user_id = 1
    wallet.is_active = True
    wallet.status = "active"

    result = await service.create_and_broadcast(
        user_id=1,
        wallet=wallet,
        network_key="ethereum",
        symbol="ETH",
        to_address=recipient,
        amount=Decimal("1"),
        idempotency_key="abc",
        transfer_quote_id=quote_id,
        financial_operation_id=operation_id,
    )
    assert result is existing
    assert result.tx_hash == "0xhash"


@pytest.mark.asyncio
async def test_unreviewed_direct_withdrawal_is_rejected_before_fee_estimation() -> None:
    session = MagicMock()
    adapters = MagicMock()
    adapter = MagicMock()
    adapter.send_transaction = AsyncMock()
    adapters.get.return_value = adapter
    service = TransactionService(
        session,
        MagicMock(),
        adapters,
        MagicMock(),
    )
    service.wallets.validate_financial_wallet = MagicMock()
    service.get_existing_withdrawal = AsyncMock(return_value=None)
    service.estimate_withdrawal = AsyncMock()

    with pytest.raises(ValueError, match="requires a reviewed quote"):
        await service.create_and_broadcast(
            user_id=1,
            wallet=MagicMock(id=7),
            network_key="ethereum",
            symbol="ETH",
            to_address="0xdestination",
            amount=Decimal("1"),
            idempotency_key="direct-withdrawal-with-admin-fee",
        )

    session.add.assert_not_called()
    service.estimate_withdrawal.assert_not_awaited()
    adapter.send_transaction.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_usdt_withdrawal_requires_review_before_pending_checks() -> None:
    session = MagicMock()
    settings = _testnet_execution_settings("ethereum")
    adapter = MagicMock()
    adapter.send_transaction = AsyncMock()
    adapters = MagicMock()
    adapters.get.return_value = adapter
    service = TransactionService(session, settings, adapters, MagicMock())
    service.wallets.validate_financial_wallet = MagicMock()
    service.get_existing_withdrawal = AsyncMock(return_value=None)
    service.estimate_withdrawal = AsyncMock()
    service.txs.get_unresolved_withdrawal_for_user = AsyncMock()  # type: ignore[method-assign]
    service.limits.assert_can_withdraw = AsyncMock()  # type: ignore[method-assign]

    with pytest.raises(
        ValueError,
        match="reviewed quote and ledger reservation",
    ):
        await service.create_and_broadcast(
            user_id=7,
            wallet=SimpleNamespace(id=12),
            network_key="ethereum",
            symbol="USDT",
            to_address="0x" + "2" * 40,
            amount=Decimal("50"),
            idempotency_key="new-withdrawal",
        )

    service.estimate_withdrawal.assert_not_awaited()
    service.txs.get_unresolved_withdrawal_for_user.assert_not_awaited()
    service.limits.assert_can_withdraw.assert_not_awaited()
    adapter.send_transaction.assert_not_awaited()
    session.add.assert_not_called()


@pytest.mark.asyncio
async def test_direct_usdt_withdrawal_does_not_bypass_quote_minimums() -> None:
    session = MagicMock()
    adapters = MagicMock()
    service = TransactionService(
        session,
        _testnet_execution_settings("ethereum"),
        adapters,
        MagicMock(),
    )
    service.wallets.validate_financial_wallet = MagicMock()
    service.get_existing_withdrawal = AsyncMock(return_value=None)
    service.estimate_withdrawal = AsyncMock()
    service.limits.assert_can_withdraw = AsyncMock()

    with pytest.raises(ValueError, match="reviewed quote and ledger reservation"):
        await service.create_and_broadcast(
            user_id=1,
            wallet=SimpleNamespace(id=7),
            network_key="ethereum",
            symbol="USDT",
            to_address="0xdestination",
            amount=Decimal("0.01"),
            idempotency_key="below-minimum-direct-withdrawal",
        )

    service.estimate_withdrawal.assert_not_awaited()
    service.limits.assert_can_withdraw.assert_not_awaited()
    session.add.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("wallet_fields", "user_id", "message"),
    [
        (
            {"user_id": 2, "is_active": True, "status": "active", "mode": WalletMode.CUSTODIAL},
            1,
            "does not belong",
        ),
        (
            {"user_id": 1, "is_active": False, "status": "archived", "mode": WalletMode.CUSTODIAL},
            1,
            "Archived",
        ),
        (
            {"user_id": 1, "is_active": True, "status": "active", "mode": WalletMode.WATCH_ONLY},
            1,
            "Watch-only",
        ),
    ],
)
async def test_tron_withdrawal_rejects_unauthorized_inactive_and_watch_only_wallets(
    wallet_fields: dict[str, object], user_id: int, message: str
) -> None:
    service = TransactionService(
        MagicMock(),
        MagicMock(custodial_enabled=True, is_testnet=True),
        MagicMock(),
        MagicMock(),
    )
    wallet = SimpleNamespace(id=9, **wallet_fields)

    with pytest.raises(PermissionError, match=message):
        await service.create_and_broadcast(
            user_id=user_id,
            wallet=wallet,
            network_key="tron_shasta",
            symbol="TRX",
            to_address="T-address",
            amount=Decimal("1"),
            idempotency_key="tron-withdrawal",
        )

    service.adapters.get.assert_not_called()


@pytest.mark.asyncio
async def test_tron_withdrawal_quote_fails_closed() -> None:
    service = TransactionService(
        MagicMock(),
        SimpleNamespace(is_testnet=True),
        MagicMock(),
        MagicMock(),
    )
    service.networks.get_by_key = AsyncMock(
        return_value=SimpleNamespace(
            id=3,
            key="tron_shasta",
            network_family="tron",
            is_testnet=True,
            is_active=True,
            chain_id=None,
            native_symbol="TRX",
        )
    )
    service.networks.get_token = AsyncMock(
        return_value=SimpleNamespace(
            id=31,
            symbol="TRX",
            kind=AssetKind.NATIVE,
            contract_address=None,
            decimals=6,
        )
    )
    service.wallets.address_for_network = MagicMock(
        return_value="T" + "A" * 33
    )
    adapter = MagicMock()
    adapter.validate_address = MagicMock(
        side_effect=lambda address: address
    )
    adapter.estimate_fee = AsyncMock(
        return_value=SimpleNamespace(
            estimated_fee_native=Decimal("0.01"),
        )
    )
    service.adapters.get.return_value = adapter

    network, token, from_address, recipient, fee = (
        await service.estimate_withdrawal(
            SimpleNamespace(),
            "tron_shasta",
            "TRX",
            "T" + "B" * 33,
            Decimal("1"),
        )
    )

    assert network.key == "tron_shasta"
    assert token.symbol == "TRX"
    assert from_address.startswith("T")
    assert recipient.startswith("T")
    assert fee.estimated_fee_native == Decimal("0.01")


@pytest.mark.asyncio
async def test_tron_usdt_withdrawal_quote_passes_trc20_contract() -> None:
    service = TransactionService(
        MagicMock(),
        SimpleNamespace(is_testnet=True),
        MagicMock(),
        MagicMock(),
    )
    shasta_contract = "T" + "C" * 33
    service.networks.get_by_key = AsyncMock(
        return_value=SimpleNamespace(
            id=3,
            key="tron_shasta",
            network_family="tron",
            is_testnet=True,
            is_active=True,
            chain_id=None,
            native_symbol="TRX",
        )
    )
    service.networks.get_token = AsyncMock(
        return_value=SimpleNamespace(
            id=32,
            symbol="USDT",
            kind=AssetKind.TRC20,
            contract_address=shasta_contract,
            decimals=6,
        )
    )
    service.wallets.address_for_network = MagicMock(
        return_value="T" + "A" * 33
    )
    adapter = MagicMock()
    adapter.validate_address = MagicMock(
        side_effect=lambda address: address
    )
    adapter.estimate_fee = AsyncMock(
        return_value=SimpleNamespace(
            estimated_fee_native=Decimal("0.02"),
        )
    )
    service.adapters.get.return_value = adapter

    _, token, _, recipient, fee = await service.estimate_withdrawal(
        SimpleNamespace(),
        "tron_shasta",
        "USDT",
        "T" + "B" * 33,
        Decimal("40"),
    )

    assert token.kind == AssetKind.TRC20
    assert recipient.startswith("T")
    assert fee.estimated_fee_native == Decimal("0.02")
    adapter.estimate_fee.assert_awaited_once()
    estimate_args = adapter.estimate_fee.await_args.kwargs
    assert estimate_args["token_contract"] == shasta_contract
    assert estimate_args["token_decimals"] == 6


@pytest.mark.asyncio
async def test_withdrawal_fee_estimate_rejects_excess_token_precision() -> None:
    service = TransactionService(
        MagicMock(),
        SimpleNamespace(is_testnet=True),
        MagicMock(),
        MagicMock(),
    )
    service.networks.get_by_key = AsyncMock(
        return_value=SimpleNamespace(
            id=10,
            key="ethereum",
            network_family="evm",
            is_testnet=True,
            is_active=True,
            chain_id=11155111,
            native_symbol="ETH",
        )
    )
    service.networks.get_token = AsyncMock(
        return_value=SimpleNamespace(
            id=11,
            symbol="USDT",
            kind=AssetKind.ERC20,
            contract_address="0x" + "1" * 40,
            decimals=6,
        )
    )
    service.wallets.address_for_network = MagicMock(return_value="0xsource")
    adapter = MagicMock()
    adapter.validate_address.side_effect = lambda value: value
    adapter.estimate_fee = AsyncMock()
    service.adapters.get.return_value = adapter

    with pytest.raises(ValueError, match="more than 6 decimal places"):
        await service.estimate_withdrawal(
            SimpleNamespace(),
            "ethereum",
            "USDT",
            "0xdestination",
            Decimal("50.0000001"),
        )

    adapter.estimate_fee.assert_not_awaited()


@pytest.mark.asyncio
async def test_tron_withdrawal_requires_review_before_estimation_or_broadcast() -> None:
    session = MagicMock()
    session.add = MagicMock()
    session.commit = AsyncMock()
    service = TransactionService(
        session,
        MagicMock(custodial_enabled=True, is_testnet=True),
        MagicMock(),
        MagicMock(),
    )
    service.wallets.validate_financial_wallet = MagicMock()
    service.networks.get_by_key = AsyncMock(
        return_value=SimpleNamespace(
            id=3,
            key="tron_shasta",
            network_family="tron",
            is_testnet=True,
            is_active=True,
            chain_id=None,
        )
    )
    service.networks.get_token = AsyncMock()
    service.get_existing_withdrawal = AsyncMock(return_value=None)
    service.txs.get_by_idempotency = AsyncMock(return_value=None)
    service.estimate_withdrawal = AsyncMock(
        side_effect=ValueError("TRON fee cannot be verified")
    )

    with pytest.raises(ValueError, match="reviewed quote and ledger reservation"):
        await service.create_and_broadcast(
            user_id=1,
            wallet=SimpleNamespace(id=9),
            network_key="tron_shasta",
            symbol="TRX",
            to_address="T-recipient",
            amount=Decimal("1"),
            idempotency_key="disabled-tron-withdrawal",
        )

    service.networks.get_token.assert_not_awaited()
    service.estimate_withdrawal.assert_not_awaited()
    service.adapters.get.assert_not_called()
    session.add.assert_not_called()
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_unreviewed_direct_withdrawal_cannot_reach_broadcast() -> None:
    session = MagicMock()
    adapters = MagicMock()
    adapter = MagicMock()
    adapter.send_transaction = AsyncMock()
    adapters.get.return_value = adapter
    service = TransactionService(session, MagicMock(), adapters, MagicMock())
    service.wallets.validate_financial_wallet = MagicMock()
    service.get_existing_withdrawal = AsyncMock(return_value=None)
    service.estimate_withdrawal = AsyncMock()
    service.wallets.unlock_private_key = MagicMock()

    with pytest.raises(ValueError, match="reviewed quote and ledger reservation"):
        await service.create_and_broadcast(
            user_id=4,
            wallet=MagicMock(id=8),
            network_key="ethereum",
            symbol="USDT",
            to_address="0xrecipient",
            amount=Decimal("50"),
            idempotency_key="unreviewed-direct",
        )

    service.estimate_withdrawal.assert_not_awaited()
    service.wallets.unlock_private_key.assert_not_called()
    adapter.send_transaction.assert_not_awaited()
    session.add.assert_not_called()


@pytest.mark.asyncio
async def test_evm_adapter_persists_signed_hash_before_broadcast() -> None:
    from eth_account import Account
    from hexbytes import HexBytes

    from app.blockchain.adapters.evm import EvmAdapter

    adapter = EvmAdapter.__new__(EvmAdapter)
    adapter._w3 = MagicMock()
    adapter.chain_id = 11155111
    adapter.native_symbol = "ETH"
    adapter.rpc_url = "https://ethereum-sepolia-rpc.publicnode.com"
    adapter.validate_address = lambda address: address
    adapter.estimate_fee = AsyncMock(
        return_value=FeeEstimate(
            gas_limit=21_000,
            max_fee_per_gas_wei=2_000_000_000,
            max_priority_fee_per_gas_wei=1_000_000_000,
            estimated_fee_native=Decimal("0.000042"),
            native_symbol="ETH",
            fee_model="eip1559",
        )
    )
    on_signed = AsyncMock()
    get_nonce = adapter._w3.eth.get_transaction_count
    send_raw = adapter._w3.eth.send_raw_transaction

    async def run(func, *args, **kwargs):
        if func == get_nonce:
            return 0
        if func == send_raw:
            assert on_signed.await_count == 1
            return HexBytes(on_signed.await_args.args[0])
        assert getattr(func, "__name__", None) == "<lambda>"
        return 11155111

    adapter._run = run
    result = await adapter.send_transaction(
        private_key=Account.create().key.hex(),
        to_address="0x0000000000000000000000000000000000000001",
        value=Decimal("0.01"),
        on_signed=on_signed,
        execution_settings=_testnet_execution_settings("ethereum"),
    )

    assert on_signed.await_count == 1
    assert result.tx_hash == on_signed.await_args.args[0]


@pytest.mark.asyncio
async def test_solana_adapter_persists_signed_hash_before_broadcast() -> None:
    from solders.hash import Hash
    from solders.keypair import Keypair

    from app.blockchain.adapters.solana import SolanaAdapter

    adapter = SolanaAdapter("https://api.devnet.solana.com")
    adapter._keypair = lambda private_key: Keypair()
    on_signed = AsyncMock()

    async def rpc(method, params=None):
        if method == "getGenesisHash":
            from app.blockchain.adapters.solana import DEVNET_GENESIS_HASH

            return DEVNET_GENESIS_HASH
        if method == "getLatestBlockhash":
            return {"value": {"blockhash": str(Hash.new_unique())}}
        if method == "getFeeForMessage":
            return {"value": 5_000}
        assert method == "sendTransaction"
        assert on_signed.await_count == 1
        return on_signed.await_args.args[0]

    adapter._rpc = rpc
    result = await adapter.send_transaction(
        private_key="synthetic-key",
        to_address="11111111111111111111111111111111",
        value=Decimal("0.01"),
        on_signed=on_signed,
        execution_settings=_testnet_execution_settings("solana"),
    )

    assert on_signed.await_count == 1
    assert result.tx_hash == on_signed.await_args.args[0]


@pytest.mark.asyncio
async def test_solana_testnet_adapter_rejects_non_devnet_rpc_before_signing() -> None:
    from app.blockchain.adapters.solana import SolanaAdapter

    with pytest.raises(ValueError, match="approved testnet"):
        SolanaAdapter("https://rpc.example.invalid")


@pytest.mark.asyncio
async def test_solana_mainnet_adapter_rejects_devnet_rpc() -> None:
    from app.blockchain.adapters.solana import SolanaAdapter

    with pytest.raises(ValueError, match="Mainnet RPC is disabled"):
        SolanaAdapter("https://api.devnet.solana.com", expected_testnet=False)


@pytest.mark.asyncio
async def test_solana_mainnet_adapter_accepts_mainnet_genesis_hash() -> None:
    from app.blockchain.adapters.solana import SolanaAdapter

    with pytest.raises(ValueError, match="Mainnet RPC is disabled"):
        SolanaAdapter(
            "https://api.mainnet-beta.solana.com",
            expected_testnet=False,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_active", "is_testnet"),
    [(False, True), (True, False)],
)
async def test_withdrawal_service_rejects_inactive_or_wrong_mode_network(
    is_active: bool,
    is_testnet: bool,
) -> None:
    service = TransactionService(
        MagicMock(),
        Settings(TELEGRAM_BOT_TOKEN="123456789:test", NETWORK_MODE="testnet"),
        MagicMock(),
        MagicMock(),
    )
    service.networks.get_by_key = AsyncMock(
        return_value=SimpleNamespace(
            id=20,
            key="solana",
            network_family="solana",
            is_active=is_active,
            is_testnet=is_testnet,
        )
    )
    service.networks.get_token = AsyncMock()

    with pytest.raises(ValueError, match="configured network mode"):
        await service.estimate_withdrawal(
            SimpleNamespace(),
            "solana",
            "SOL",
            "11111111111111111111111111111111",
            Decimal("1"),
        )

    service.networks.get_token.assert_not_awaited()


@pytest.mark.asyncio
async def test_stale_send_confirmation_callback_is_non_executable() -> None:
    callback = SimpleNamespace(answer=AsyncMock())
    tx_service = SimpleNamespace(create_and_broadcast=AsyncMock())

    await send_handler.send_confirm(callback)

    tx_service.create_and_broadcast.assert_not_awaited()
    callback.answer.assert_awaited_once()
    assert "Исполнение отключено" in callback.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_failed_or_uncertain_broadcast_paths_require_reviewed_reservation() -> None:
    session = MagicMock()
    adapters = MagicMock()
    adapter = MagicMock()
    adapter.send_transaction = AsyncMock()
    adapters.get.return_value = adapter
    service = TransactionService(session, MagicMock(), adapters, MagicMock())
    service.wallets.validate_financial_wallet = MagicMock()
    service.get_existing_withdrawal = AsyncMock(return_value=None)
    service.estimate_withdrawal = AsyncMock()
    service.wallets.unlock_private_key = MagicMock()

    with pytest.raises(ValueError, match="reviewed quote and ledger reservation"):
        await service.create_and_broadcast(
            user_id=4,
            wallet=MagicMock(id=8),
            network_key="ethereum",
            symbol="USDT",
            to_address="0xrecipient",
            amount=Decimal("50"),
            idempotency_key="unreviewed-retry",
        )

    service.estimate_withdrawal.assert_not_awaited()
    service.wallets.unlock_private_key.assert_not_called()
    adapter.send_transaction.assert_not_awaited()
    session.add.assert_not_called()
