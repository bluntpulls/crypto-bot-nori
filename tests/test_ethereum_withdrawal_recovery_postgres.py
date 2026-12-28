from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import selectinload
from sqlalchemy.pool import NullPool

from app.blockchain.adapters.base import BroadcastResult
from app.blockchain.adapters.ethereum_mainnet_withdrawal import (
    EthereumWithdrawalObservation,
)
from app.core import financial_execution
from app.core.config import Settings
from app.database.enums import TxDirection, TxStatus, UserStatus, WalletMode
from app.database.models import (
    Deposit,
    EthereumWithdrawalExecution,
    FinancialJournal,
    FinancialOperation,
    SupportedNetwork,
    SupportedToken,
    Transaction,
    TransferQuote,
    User,
    Wallet,
    WalletAddress,
    WithdrawalReviewDecision,
)
from app.services.ethereum_mainnet_withdrawal import (
    EthereumMainnetWithdrawalBroadcaster,
    EthereumMainnetWithdrawalRecoveryService,
)
import app.services.ethereum_mainnet_withdrawal as withdrawal_module
from app.services.financial_ledger_service import (
    FinancialLedgerConflict,
    FinancialLedgerService,
)
from app.services.watcher_service import WatcherService


@pytest.fixture
async def recovery_sessions() -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    database_url = os.environ.get("STAGE_2_5_LEDGER_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip(
            "Set STAGE_2_5_LEDGER_TEST_DATABASE_URL to an isolated local PostgreSQL database"
        )
    parsed = make_url(database_url)
    if (
        parsed.drivername != "postgresql+asyncpg"
        or parsed.host not in {"127.0.0.1", "localhost"}
        or parsed.database != "stage25_ledger_test"
    ):
        pytest.fail("Refusing to use a non-local or non-dedicated ledger test database")
    engine = create_async_engine(database_url, poolclass=NullPool)
    async with engine.connect() as connection:
        revision = await connection.scalar(text("SELECT version_num FROM alembic_version"))
        if revision != "0081_mainnet_wallet_networks":
            pytest.fail(
                "Expected schema 0081_mainnet_wallet_networks, "
                f"found {revision!r}"
            )
    sessions = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with sessions() as session:
        await session.execute(text("TRUNCATE TABLE users CASCADE"))
        network = await session.scalar(
            select(SupportedNetwork).where(
                SupportedNetwork.key == "ethereum_mainnet"
            )
        )
        assert network is not None
        eth = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "ETH",
            )
        )
        usdt = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "USDT",
            )
        )
        assert eth is not None and usdt is not None
        network_state = (network.is_active, network.confirmations)
        token_states = (eth.is_active, usdt.is_active)
        network.is_active = True
        network.confirmations = 1
        eth.is_active = True
        usdt.is_active = True
        await session.commit()
    yield sessions
    async with sessions() as session:
        network = await session.scalar(
            select(SupportedNetwork).where(
                SupportedNetwork.key == "ethereum_mainnet"
            )
        )
        assert network is not None
        eth = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "ETH",
            )
        )
        usdt = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "USDT",
            )
        )
        assert eth is not None and usdt is not None
        network.is_active, network.confirmations = network_state
        eth.is_active, usdt.is_active = token_states
        await session.commit()
    await engine.dispose()


@pytest.mark.asyncio
async def test_bsc_polygon_migration_seeds_inactive_isolated_networks(
    recovery_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with recovery_sessions() as session:
        networks = list(
            await session.scalars(
                select(SupportedNetwork).where(
                    SupportedNetwork.key.in_(
                        ("bsc_mainnet", "polygon_mainnet")
                    )
                )
            )
        )
        assert {
            network.key: (
                network.chain_id,
                network.native_symbol,
                network.is_testnet,
                network.is_active,
            )
            for network in networks
        } == {
            "bsc_mainnet": (56, "BNB", False, False),
            "polygon_mainnet": (137, "POL", False, False),
        }

        network_ids = {network.id for network in networks}
        tokens = list(
            await session.scalars(
                select(SupportedToken).where(
                    SupportedToken.network_id.in_(network_ids)
                )
            )
        )
        assert {
            (token.network_id, token.symbol, token.decimals, token.is_active)
            for token in tokens
        } == {
            (network.id, symbol, decimals, False)
            for network in networks
            for symbol, decimals in (
                (("BNB", 18), ("USDT", 18), ("USDC", 18))
                if network.key == "bsc_mainnet"
                else (("POL", 18), ("USDT", 6), ("USDC", 6))
            )
        }
        assert all(token.contract_address is None for token in tokens)

        chain_constraint = await session.scalar(
            text(
                "SELECT pg_get_constraintdef(oid) "
                "FROM pg_constraint "
                "WHERE conrelid = "
                "'public.ethereum_withdrawal_executions'::regclass "
                "AND conname = 'ck_ethereum_withdrawal_execution_chain'"
            )
        )
        assert chain_constraint is not None
        assert "56" in chain_constraint
        assert "137" in chain_constraint


class StaticRecoveryAdapter:
    def __init__(self, observation: EthereumWithdrawalObservation) -> None:
        self.observation = observation
        self.calls = 0

    async def observe_withdrawal(self, **kwargs: object) -> EthereumWithdrawalObservation:
        self.calls += 1
        assert kwargs["sender"] == self.sender
        assert kwargs["nonce"] == self.nonce
        assert kwargs["signed_transaction_hash"] == self.tx_hash
        return self.observation

    sender: str
    nonce: int
    tx_hash: str


class StaticBroadcastAdapter:
    def __init__(
        self,
        *,
        tx_hash: str,
        started: asyncio.Event | None = None,
        release: asyncio.Event | None = None,
    ) -> None:
        self.tx_hash = tx_hash
        self.started = started
        self.release = release
        self.calls = 0

    @staticmethod
    def validate_address(address: str) -> str:
        return address

    async def verify_network_identity(self) -> None:
        return None

    async def send_transaction(
        self,
        *,
        operation_id: UUID,
        from_address: str,
        to_address: str,
        value: Decimal,
        token_contract: str | None,
        token_decimals: int,
        maximum_fee_native: Decimal,
        on_signed: Callable[..., Awaitable[None]],
        on_broadcast_attempt: Callable[[int], Awaitable[None]],
        execution_settings: Settings,
    ) -> BroadcastResult:
        assert operation_id
        assert from_address
        assert to_address
        assert value == Decimal("0.02")
        assert token_contract is None
        assert token_decimals == 18
        assert maximum_fee_native == Decimal("0.003")
        assert execution_settings
        self.calls += 1
        if self.started is not None:
            self.started.set()
        if self.release is not None:
            await self.release.wait()
        await on_signed(self.tx_hash, 7, "isolated-test-signer")
        await on_broadcast_attempt(500)
        return BroadcastResult(tx_hash=self.tx_hash)


class StaticMainnetWatcherProvider:
    rpc_url = "https://rpc.invalid"

    def __init__(self) -> None:
        self.latest_block = 302
        self.native_event: dict[str, object] | None = None
        self.transaction_info: SimpleNamespace | None = None
        self.canonical_hashes: dict[int, str] = {}

    async def verify_network_identity(self) -> None:
        return None

    async def get_latest_block(self) -> int:
        return self.latest_block

    async def get_native_incoming(
        self,
        address: str,
        start_block: int,
        end_block: int,
    ) -> list[dict[str, object]]:
        assert address.startswith("0x")
        event = self.native_event
        if (
            event is None
            or not start_block <= int(event["block_number"]) <= end_block
        ):
            return []
        return [event]

    async def get_token_transfers(
        self,
        address: str,
        contract_address: str,
        start_block: int,
        end_block: int,
    ) -> list[dict[str, object]]:
        assert address.startswith("0x")
        assert contract_address.startswith("0x")
        assert start_block <= end_block
        return []

    @staticmethod
    def validate_address(address: str) -> str:
        return address.lower()

    async def verify_native_transfer_event(
        self,
        *,
        transaction_hash: str,
        recipient: str,
        amount_wei: int,
        expected_block_hash: str | None,
    ) -> bool:
        event = self.native_event
        return (
            event is not None
            and transaction_hash == event["tx_hash"]
            and recipient.lower() == str(event["to"]).lower()
            and amount_wei == event["value_wei"]
            and expected_block_hash == event["block_hash"]
        )

    async def get_transaction_info(self, _transaction_hash: str) -> SimpleNamespace:
        assert _transaction_hash.startswith("0x")
        assert self.transaction_info is not None
        return self.transaction_info

    async def get_block_hash(self, block_number: int) -> str:
        return self.canonical_hashes.get(block_number, "a" * 64)


class StaticAdapterRegistry:
    def __init__(self, adapter: StaticRecoveryAdapter) -> None:
        self.adapter = adapter

    def get(self, *args: object) -> StaticRecoveryAdapter:
        assert len(args) == 3
        return self.adapter


class StaticWalletService:
    @staticmethod
    def validate_wallet_route(
        wallet: Wallet,
        *,
        network_id: int,
        asset_token_id: int,
    ) -> None:
        assert network_id == wallet.network_id
        assert asset_token_id == wallet.asset_token_id
        return None


def _allow_isolated_broadcast(monkeypatch: pytest.MonkeyPatch) -> None:
    def allow_execution(action: str) -> None:
        assert "EVM Mainnet" in action

    def allow_test_route(
        route: object | None,
        *,
        kind: object,
        contract_address: str | None,
        decimals: int,
    ) -> bool:
        return (
            route is not None
            and getattr(route, "symbol", None) in {"ETH", "BNB", "POL"}
            and getattr(route, "kind", None) == "native"
            and getattr(kind, "value", kind) == "native"
            and contract_address is None
            and decimals == 18
        )

    monkeypatch.setattr(
        financial_execution,
        "assert_financial_execution_allowed",
        allow_execution,
    )
    monkeypatch.setattr(
        financial_execution,
        "assert_mainnet_broadcast_allowed",
        allow_execution,
    )
    monkeypatch.setattr(
        withdrawal_module,
        "asset_route_matches",
        allow_test_route,
    )


async def _seed_withdrawal(
    session: AsyncSession,
    *,
    attempt_count: int = 1,
    attempted_at: datetime | None = None,
    operation_status: str = "uncertain",
    network_key: str = "ethereum_mainnet",
) -> SimpleNamespace:
    network = await session.scalar(
        select(SupportedNetwork).where(SupportedNetwork.key == network_key)
    )
    assert network is not None
    eth = await session.scalar(
        select(SupportedToken).where(
            SupportedToken.network_id == network.id,
            SupportedToken.symbol == network.native_symbol,
        )
    )
    usdt = await session.scalar(
        select(SupportedToken).where(
            SupportedToken.network_id == network.id,
            SupportedToken.symbol == "USDT",
        )
    )
    assert eth is not None and usdt is not None
    network_state_before = (network.is_active, network.confirmations)
    native_token_active_before = eth.is_active
    if network_key != "ethereum_mainnet":
        network.is_active = True
        network.confirmations = max(network.confirmations, 1)
        eth.is_active = True
    suffix = uuid4().hex
    sender = "0x" + "1" * 40
    recipient = "0x" + "2" * 40
    now = datetime.now(UTC)
    user = User(
        telegram_id=70_000_000_000 + int(suffix[:8], 16),
        username=f"evm_recovery_{suffix[:12]}",
        language="en",
        status=UserStatus.ACTIVE,
    )
    wallet = Wallet(
        user=user,
        network_id=network.id,
        asset_token_id=eth.id,
        mode=WalletMode.CUSTODIAL,
        label=f"{network_key}-{suffix[:8]}",
        status="active",
        wallet_type="custodial",
        is_selected=False,
        is_active=True,
    )
    session.add_all((user, wallet))
    await session.flush()
    address = WalletAddress(
        wallet_id=wallet.id,
        network_id=network.id,
        address=sender,
        last_scanned_block=300,
    )
    funding_transaction = Transaction(
        user_id=user.id,
        wallet_id=wallet.id,
        network_id=network.id,
        token_id=eth.id,
        direction=TxDirection.DEPOSIT,
        status=TxStatus.CONFIRMED,
        amount=Decimal("0.25"),
        asset_symbol=network.native_symbol,
        from_address="0x" + "4" * 40,
        to_address=sender,
        tx_hash="0x" + "d" * 64,
        block_number=300,
        block_hash="e" * 64,
        event_index=-1,
        confirmations=1,
    )
    session.add_all((address, funding_transaction))
    await session.flush()
    deposit = Deposit(
        transaction_id=funding_transaction.id,
        notified=False,
        contract_address=None,
    )
    session.add(deposit)
    await session.flush()
    ledger = FinancialLedgerService(session)
    wallet_account = await ledger._get_or_create_account(
        account_type="customer_wallet",
        wallet_id=wallet.id,
        network_id=network.id,
        asset_token_id=eth.id,
    )
    clearing_account = await ledger._get_or_create_account(
        account_type="deposit_clearing",
        wallet_id=None,
        network_id=network.id,
        asset_token_id=eth.id,
    )
    await ledger._post_journal(
        operation_id=None,
        journal_type="deposit",
        idempotency_key=f"recovery-funding-{suffix}",
        deposit_id=deposit.id,
        postings=(
            (clearing_account.id, "debit", Decimal("0.25")),
            (wallet_account.id, "credit", Decimal("0.25")),
        ),
    )
    deposit.ledger_state = "credited"
    deposit.credited_at = now
    await session.flush()
    quote = TransferQuote(
        user_id=user.id,
        wallet_id=wallet.id,
        operation_type="withdrawal",
        network_id=network.id,
        asset_token_id=eth.id,
        recipient_address=recipient,
        amount=Decimal("0.02"),
        recipient_amount=Decimal("0.02"),
        amount_usd=Decimal("60"),
        idempotency_key=f"recovery-quote-{suffix}",
        fee_token_id=usdt.id,
        platform_fee_amount=Decimal("0"),
        platform_fee_usd=Decimal("0"),
        network_fee_token_id=eth.id,
        estimated_network_fee=Decimal("0.001"),
        estimated_network_fee_usd=Decimal("3"),
        maximum_network_fee=Decimal("0.003"),
        maximum_network_fee_usd=Decimal("9"),
        price_provenance={"prices": {"network_fee": {"price_usd": "3000"}}},
        policy_version="test",
        request_fingerprint="0" * 64,
        status="confirmed",
        expires_at=now + timedelta(minutes=5),
        created_at=now,
        confirmed_at=now,
    )
    session.add(quote)
    await session.flush()
    operation = FinancialOperation(
        quote_id=quote.id,
        operation_type="withdrawal",
        idempotency_key=f"recovery-operation-{suffix}",
        status="reserved",
        review_status="approved",
    )
    session.add(operation)
    await session.flush()
    if operation_status != "reserved":
        operation.status = operation_status
        await session.flush()
    reserved_account = await ledger._get_or_create_account(
        account_type="customer_reserved",
        wallet_id=wallet.id,
        network_id=network.id,
        asset_token_id=eth.id,
    )
    await ledger._post_journal(
        operation_id=operation.id,
        journal_type="withdrawal_reservation",
        idempotency_key=f"recovery-reservation-{suffix}",
        postings=(
            (wallet_account.id, "debit", Decimal("0.023")),
            (reserved_account.id, "credit", Decimal("0.023")),
        ),
    )
    signed_hash = "0x" + "a" * 64
    transaction = Transaction(
        user_id=user.id,
        wallet_id=wallet.id,
        network_id=network.id,
        token_id=eth.id,
        direction=TxDirection.WITHDRAWAL,
        status=TxStatus.PENDING,
        amount=Decimal("0.02"),
        amount_usd=Decimal("60"),
        transfer_quote_id=quote.id,
        service_fee_token_id=usdt.id,
        service_fee_amount=Decimal("0"),
        service_fee_usd=Decimal("0"),
        asset_symbol=network.native_symbol,
        from_address=sender,
        to_address=recipient,
        tx_hash=signed_hash,
        idempotency_key=f"recovery-transaction-{suffix}",
    )
    session.add(transaction)
    await session.flush()
    execution = EthereumWithdrawalExecution(
        operation_id=operation.id,
        quote_id=quote.id,
        transaction_id=transaction.id,
        network_id=network.id,
        sender_address=sender,
        chain_id=network.chain_id,
        nonce=7 if attempt_count else None,
        signed_transaction_hash=signed_hash if attempt_count else None,
        signer_id="isolated-test-signer" if attempt_count else None,
        broadcast_attempt_count=attempt_count,
        broadcast_status="uncertain" if attempt_count else None,
        broadcast_attempted_at=attempted_at or (now if attempt_count else None),
        broadcast_finished_at=attempted_at or (now if attempt_count else None),
        broadcast_start_block=300 if attempt_count else None,
        recovery_status="broadcast_uncertain" if attempt_count else "awaiting_signature",
    )
    if attempt_count == 0:
        transaction.tx_hash = None
    session.add(execution)
    await session.flush()
    return SimpleNamespace(
        network=network,
        eth=eth,
        user=user,
        wallet=wallet,
        quote=quote,
        operation=operation,
        transaction=transaction,
        execution=execution,
        deposit=deposit,
        address=address,
        reserved_account=reserved_account,
        sender=sender,
        recipient=recipient,
        signed_hash=signed_hash,
        network_state_before=network_state_before,
        native_token_active_before=native_token_active_before,
    )


async def _seed_additional_broadcast_intent(
    session: AsyncSession,
    existing: SimpleNamespace,
) -> SimpleNamespace:
    suffix = uuid4().hex
    now = datetime.now(UTC)
    quote = TransferQuote(
        user_id=existing.user.id,
        wallet_id=existing.wallet.id,
        operation_type="withdrawal",
        network_id=existing.network.id,
        asset_token_id=existing.eth.id,
        recipient_address="0x" + "3" * 40,
        amount=Decimal("0.02"),
        recipient_amount=Decimal("0.02"),
        amount_usd=Decimal("60"),
        idempotency_key=f"parallel-quote-{suffix}",
        fee_token_id=existing.quote.fee_token_id,
        platform_fee_amount=Decimal("0"),
        platform_fee_usd=Decimal("0"),
        network_fee_token_id=existing.eth.id,
        estimated_network_fee=Decimal("0.001"),
        estimated_network_fee_usd=Decimal("3"),
        maximum_network_fee=Decimal("0.003"),
        maximum_network_fee_usd=Decimal("9"),
        price_provenance={"prices": {"network_fee": {"price_usd": "3000"}}},
        policy_version="test",
        request_fingerprint="1" * 64,
        status="confirmed",
        expires_at=now + timedelta(minutes=5),
        created_at=now,
        confirmed_at=now,
    )
    session.add(quote)
    await session.flush()
    operation = FinancialOperation(
        quote_id=quote.id,
        operation_type="withdrawal",
        idempotency_key=f"parallel-operation-{suffix}",
        status="reserved",
        review_status="approved",
    )
    session.add(operation)
    await session.flush()
    ledger = FinancialLedgerService(session)
    wallet_account = await ledger._get_or_create_account(
        account_type="customer_wallet",
        wallet_id=existing.wallet.id,
        network_id=existing.network.id,
        asset_token_id=existing.eth.id,
    )
    reserved_account = await ledger._get_or_create_account(
        account_type="customer_reserved",
        wallet_id=existing.wallet.id,
        network_id=existing.network.id,
        asset_token_id=existing.eth.id,
    )
    await ledger._post_journal(
        operation_id=operation.id,
        journal_type="withdrawal_reservation",
        idempotency_key=f"parallel-reservation-{suffix}",
        postings=(
            (wallet_account.id, "debit", Decimal("0.023")),
            (reserved_account.id, "credit", Decimal("0.023")),
        ),
    )
    transaction = Transaction(
        user_id=existing.user.id,
        wallet_id=existing.wallet.id,
        network_id=existing.network.id,
        token_id=existing.eth.id,
        direction=TxDirection.WITHDRAWAL,
        status=TxStatus.PENDING,
        amount=Decimal("0.02"),
        amount_usd=Decimal("60"),
        transfer_quote_id=quote.id,
        service_fee_token_id=existing.quote.fee_token_id,
        service_fee_amount=Decimal("0"),
        service_fee_usd=Decimal("0"),
        asset_symbol="ETH",
        from_address=existing.sender,
        to_address=quote.recipient_address,
        idempotency_key=f"parallel-transaction-{suffix}",
    )
    session.add(transaction)
    await session.flush()
    execution = EthereumWithdrawalExecution(
        operation_id=operation.id,
        quote_id=quote.id,
        transaction_id=transaction.id,
        network_id=existing.network.id,
        sender_address=existing.sender,
        chain_id=1,
        recovery_status="awaiting_signature",
    )
    session.add(execution)
    session.add(
        WithdrawalReviewDecision(
            operation_id=operation.id,
            action="approved",
            actor="admin:integration-test",
            idempotency_key=f"parallel-approval-{suffix}",
            reason="Isolated concurrent withdrawal test",
        )
    )
    await session.commit()
    return SimpleNamespace(
        network=existing.network,
        eth=existing.eth,
        user=existing.user,
        wallet=existing.wallet,
        quote=quote,
        operation=operation,
        transaction=transaction,
        execution=execution,
        reserved_account=reserved_account,
        sender=existing.sender,
        recipient=quote.recipient_address,
    )


def _adapter_for(data: SimpleNamespace, observation: EthereumWithdrawalObservation):
    adapter = StaticRecoveryAdapter(observation)
    adapter.sender = data.sender
    adapter.nonce = 7
    adapter.tx_hash = data.signed_hash
    return adapter


def _observation(
    *,
    original: dict[str, object] | None = None,
    replacement: dict[str, object] | None = None,
    consumed: bool = False,
    absent: bool = False,
    scan_complete: bool = True,
) -> EthereumWithdrawalObservation:
    return EthereumWithdrawalObservation(
        original_transaction=original,
        replacement_transaction=replacement,
        latest_block=500,
        nonce_consumed=consumed,
        absent_from_all_configured_mempools=absent,
        replacement_scan_complete=scan_complete,
    )


async def _prepare_broadcast_intent(
    session: AsyncSession,
    *,
    network_key: str = "ethereum_mainnet",
) -> SimpleNamespace:
    data = await _seed_withdrawal(
        session,
        attempt_count=0,
        operation_status="reserved",
        network_key=network_key,
    )
    session.add(
        WithdrawalReviewDecision(
            operation_id=data.operation.id,
            action="approved",
            actor="admin:integration-test",
            idempotency_key=f"broadcast-approval-{uuid4().hex}",
            reason="Isolated broadcaster integration test",
        )
    )
    await session.commit()
    return data


def _watcher_for(
    provider: StaticMainnetWatcherProvider,
    recovery_adapter: StaticRecoveryAdapter,
) -> WatcherService:
    watcher = WatcherService.__new__(WatcherService)
    watcher.settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
    )
    watcher.adapters = StaticAdapterRegistry(recovery_adapter)  # type: ignore[assignment]
    watcher._verified_evm_networks = set()
    watcher._ethereum_mainnet_provider = provider
    return watcher


def _broadcaster_for(session: AsyncSession) -> EthereumMainnetWithdrawalBroadcaster:
    return EthereumMainnetWithdrawalBroadcaster(
        session,
        Settings(_env_file=None, TELEGRAM_BOT_TOKEN="123456789:test"),
        StaticWalletService(),  # type: ignore[arg-type]
    )


async def _persist_signed_transaction(
    session: AsyncSession,
    data: SimpleNamespace,
    tx_hash: str,
    nonce: int | None,
    signer_id: str | None,
) -> None:
    execution = await session.scalar(
        select(EthereumWithdrawalExecution)
        .where(EthereumWithdrawalExecution.operation_id == data.operation.id)
        .with_for_update()
    )
    assert execution is not None
    assert execution.recovery_status == "signing"
    assert isinstance(nonce, int) and not isinstance(nonce, bool)
    assert signer_id == "isolated-test-signer"
    execution.nonce = nonce
    execution.signed_transaction_hash = tx_hash
    execution.signer_id = signer_id
    execution.recovery_status = "prepared"
    data.transaction.tx_hash = tx_hash
    await session.commit()


async def _broadcast(
    session: AsyncSession,
    data: SimpleNamespace,
    adapter: StaticBroadcastAdapter,
) -> BroadcastResult:
    return await _broadcaster_for(session).broadcast(
        quote_id=data.quote.id,
        operation_id=data.operation.id,
        transaction_id=data.transaction.id,
        adapter=adapter,  # type: ignore[arg-type]
        on_signed=lambda tx_hash, nonce, signer_id: _persist_signed_transaction(
            session,
            data,
            tx_hash,
            nonce,
            signer_id,
        ),
    )


@pytest.mark.asyncio
async def test_ethereum_broadcaster_persists_nonce_before_single_fake_broadcast(
    recovery_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_isolated_broadcast(monkeypatch)
    reservation_checks: list[tuple[UUID, UUID]] = []

    async def assert_reservation(
        _ledger: FinancialLedgerService,
        *,
        operation_id: UUID,
        quote_id: UUID,
    ) -> None:
        assert isinstance(_ledger, FinancialLedgerService)
        reservation_checks.append((operation_id, quote_id))

    monkeypatch.setattr(
        FinancialLedgerService,
        "assert_reviewed_withdrawal_reservation",
        assert_reservation,
    )
    tx_hash = "0x" + "e" * 64
    async with recovery_sessions() as session:
        data = await _prepare_broadcast_intent(session)
        adapter = StaticBroadcastAdapter(tx_hash=tx_hash)

        result = await _broadcast(session, data, adapter)

        assert result.tx_hash == tx_hash
        assert adapter.calls == 1
        assert reservation_checks == [(data.operation.id, data.quote.id)]
        assert data.transaction.tx_hash == tx_hash
        assert data.execution.nonce == 7
        assert data.execution.signed_transaction_hash == tx_hash
        assert data.execution.broadcast_attempt_count == 1
        assert data.execution.broadcast_status == "accepted"
        assert data.execution.broadcast_response_hash == tx_hash
        assert data.execution.recovery_status == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("network_key", "chain_id", "native_symbol"),
    (
        ("bsc_mainnet", 56, "BNB"),
        ("polygon_mainnet", 137, "POL"),
    ),
)
async def test_bsc_polygon_broadcaster_persists_chain_specific_execution(
    recovery_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    network_key: str,
    chain_id: int,
    native_symbol: str,
) -> None:
    _allow_isolated_broadcast(monkeypatch)

    async def assert_reservation(
        _ledger: FinancialLedgerService,
        *,
        operation_id: UUID,
        quote_id: UUID,
    ) -> None:
        assert operation_id.int > 0
        assert quote_id.int > 0

    monkeypatch.setattr(
        FinancialLedgerService,
        "assert_reviewed_withdrawal_reservation",
        assert_reservation,
    )
    tx_hash = "0x" + ("b" if network_key == "bsc_mainnet" else "c") * 64
    async with recovery_sessions() as session:
        data = await _prepare_broadcast_intent(
            session,
            network_key=network_key,
        )
        try:
            adapter = StaticBroadcastAdapter(tx_hash=tx_hash)

            result = await _broadcast(session, data, adapter)

            assert result.tx_hash == tx_hash
            assert adapter.calls == 1
            assert data.network.chain_id == chain_id
            assert data.eth.symbol == native_symbol
            assert data.execution.chain_id == chain_id
            assert data.execution.broadcast_attempt_count == 1
            assert data.execution.signed_transaction_hash == tx_hash
        finally:
            (
                data.network.is_active,
                data.network.confirmations,
            ) = data.network_state_before
            data.eth.is_active = data.native_token_active_before
            await session.commit()


@pytest.mark.asyncio
async def test_duplicate_signing_is_rejected_while_first_signer_is_in_flight(
    recovery_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_isolated_broadcast(monkeypatch)

    async def assert_reservation(
        _ledger: FinancialLedgerService,
        *,
        operation_id: UUID,
        quote_id: UUID,
    ) -> None:
        assert isinstance(_ledger, FinancialLedgerService)
        assert operation_id.int > 0
        assert quote_id.int > 0

    monkeypatch.setattr(
        FinancialLedgerService,
        "assert_reviewed_withdrawal_reservation",
        assert_reservation,
    )
    started = asyncio.Event()
    release = asyncio.Event()
    adapter = StaticBroadcastAdapter(
        tx_hash="0x" + "f" * 64,
        started=started,
        release=release,
    )
    async with recovery_sessions() as first_session:
        data = await _prepare_broadcast_intent(first_session)
        first_attempt = asyncio.create_task(
            _broadcast(first_session, data, adapter)
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=10)
            async with recovery_sessions() as duplicate_session:
                with pytest.raises(
                    FinancialLedgerConflict,
                    match="already has a signing or broadcast identity",
                ):
                    await _broadcast(duplicate_session, data, adapter)
            assert adapter.calls == 1
        finally:
            release.set()
        result = await asyncio.wait_for(first_attempt, timeout=10)
        assert result.tx_hash == adapter.tx_hash
        assert adapter.calls == 1


@pytest.mark.asyncio
async def test_restart_recovery_tracks_original_signed_transaction(
    recovery_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with recovery_sessions() as session:
        data = await _seed_withdrawal(session)
        observation = _observation(
            original={
                "hash": bytes.fromhex(data.signed_hash[2:]),
                "from": data.sender,
                "nonce": 7,
            }
        )
        adapter = _adapter_for(data, observation)
        await EthereumMainnetWithdrawalRecoveryService(
            session,
            Settings(_env_file=None, TELEGRAM_BOT_TOKEN="123456789:test"),
        ).reconcile(transaction=data.transaction, adapter=adapter)
        assert adapter.calls == 1
        assert data.execution.recovery_status == "pending"
        assert data.execution.broadcast_status == "accepted"
        assert data.execution.broadcast_response_hash == data.signed_hash
        assert data.transaction.tx_hash == data.signed_hash
        await session.commit()


@pytest.mark.asyncio
async def test_recovery_detects_approved_sender_nonce_replacement(
    recovery_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with recovery_sessions() as session:
        data = await _seed_withdrawal(session)
        replacement_hash = "0x" + "b" * 64
        adapter = _adapter_for(
            data,
            _observation(
                replacement={
                    "hash": bytes.fromhex(replacement_hash[2:]),
                    "from": data.sender,
                    "nonce": 7,
                    "chainId": 1,
                    "to": data.recipient,
                    "value": 20_000_000_000_000_000,
                    "input": b"",
                    "gas": 21_000,
                    "gasPrice": 1_000_000_000,
                },
                consumed=True,
            ),
        )
        await EthereumMainnetWithdrawalRecoveryService(
            session,
            Settings(_env_file=None, TELEGRAM_BOT_TOKEN="123456789:test"),
        ).reconcile(transaction=data.transaction, adapter=adapter)
        assert data.execution.replacement_tx_hash == replacement_hash
        assert data.execution.recovery_status == "replaced"
        assert data.transaction.tx_hash == replacement_hash
        await session.commit()


@pytest.mark.asyncio
async def test_recovery_rejects_unapproved_replacement_and_keeps_reservation(
    recovery_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with recovery_sessions() as session:
        data = await _seed_withdrawal(session)
        replacement_hash = "0x" + "c" * 64
        adapter = _adapter_for(
            data,
            _observation(
                replacement={
                    "hash": bytes.fromhex(replacement_hash[2:]),
                    "from": data.sender,
                    "nonce": 7,
                    "chainId": 1,
                    "to": "0x" + "3" * 40,
                    "value": 20_000_000_000_000_000,
                    "input": b"",
                    "gas": 21_000,
                    "gasPrice": 1_000_000_000,
                },
                consumed=True,
            ),
        )
        await EthereumMainnetWithdrawalRecoveryService(
            session,
            Settings(_env_file=None, TELEGRAM_BOT_TOKEN="123456789:test"),
        ).reconcile(transaction=data.transaction, adapter=adapter)
        journal_count = await session.scalar(
            select(func.count())
            .select_from(FinancialJournal)
            .where(
                FinancialJournal.operation_id == data.operation.id,
                FinancialJournal.journal_type.in_(
                    ("withdrawal_settlement", "withdrawal_release")
                ),
            )
        )
        assert data.execution.recovery_status == "manual_review"
        assert data.execution.replacement_tx_hash is None
        assert data.transaction.tx_hash == data.signed_hash
        assert data.operation.status == "uncertain"
        assert journal_count == 0
        await session.commit()


@pytest.mark.asyncio
async def test_recovery_marks_unknown_consumed_nonce_for_manual_review(
    recovery_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with recovery_sessions() as session:
        data = await _seed_withdrawal(session)
        adapter = _adapter_for(
            data,
            _observation(consumed=True, scan_complete=True),
        )
        await EthereumMainnetWithdrawalRecoveryService(
            session,
            Settings(_env_file=None, TELEGRAM_BOT_TOKEN="123456789:test"),
        ).reconcile(transaction=data.transaction, adapter=adapter)
        assert data.execution.recovery_status == "manual_review"
        assert data.operation.status == "uncertain"
        await session.commit()


@pytest.mark.asyncio
async def test_dropped_transaction_retains_ledger_reservation(
    recovery_sessions: async_sessionmaker[AsyncSession],
) -> None:
    attempted_at = datetime.now(UTC) - timedelta(hours=2)
    async with recovery_sessions() as session:
        data = await _seed_withdrawal(session, attempted_at=attempted_at)
        adapter = _adapter_for(
            data,
            _observation(absent=True),
        )
        await EthereumMainnetWithdrawalRecoveryService(
            session,
            Settings(_env_file=None, TELEGRAM_BOT_TOKEN="123456789:test"),
        ).reconcile(transaction=data.transaction, adapter=adapter)
        assert data.execution.recovery_status == "dropped"
        assert data.operation.status == "uncertain"
        ledger = FinancialLedgerService(session)
        assert await ledger._account_balance(data.reserved_account.id) == Decimal(
            "0.023"
        )
        await session.commit()


@pytest.mark.asyncio
async def test_restart_does_not_infer_or_broadcast_unattempted_transaction(
    recovery_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with recovery_sessions() as session:
        data = await _seed_withdrawal(session, attempt_count=0)
        adapter = _adapter_for(data, _observation())
        terminal = await EthereumMainnetWithdrawalRecoveryService(
            session,
            Settings(_env_file=None, TELEGRAM_BOT_TOKEN="123456789:test"),
        ).reconcile(transaction=data.transaction, adapter=adapter)
        assert terminal is False
        assert adapter.calls == 0
        assert data.execution.recovery_status == "awaiting_signature"
        assert data.operation.status == "uncertain"
        await session.commit()


@pytest.mark.asyncio
async def test_expired_unattempted_execution_releases_reservation(
    recovery_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with recovery_sessions() as session:
        data = await _seed_withdrawal(session, attempt_count=0)
        data.execution.created_at = datetime.now(UTC) - timedelta(hours=2)
        adapter = _adapter_for(data, _observation())
        terminal = await EthereumMainnetWithdrawalRecoveryService(
            session,
            Settings(_env_file=None, TELEGRAM_BOT_TOKEN="123456789:test"),
        ).reconcile(transaction=data.transaction, adapter=adapter)
        ledger = FinancialLedgerService(session)
        assert terminal is True
        assert adapter.calls == 0
        assert data.execution.recovery_status == "failed"
        assert data.transaction.status == TxStatus.FAILED
        assert data.operation.status == "failed"
        assert await ledger._account_balance(data.reserved_account.id) == Decimal("0")
        await session.commit()


@pytest.mark.asyncio
async def test_direct_broadcaster_serializes_different_withdrawals_for_one_sender(
    recovery_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_isolated_broadcast(monkeypatch)

    async def assert_reservation(
        _ledger: FinancialLedgerService,
        *,
        operation_id: UUID,
        quote_id: UUID,
    ) -> None:
        assert isinstance(_ledger, FinancialLedgerService)
        assert operation_id.int > 0
        assert quote_id.int > 0

    monkeypatch.setattr(
        FinancialLedgerService,
        "assert_reviewed_withdrawal_reservation",
        assert_reservation,
    )
    started = asyncio.Event()
    release = asyncio.Event()
    adapter = StaticBroadcastAdapter(
        tx_hash="0x" + "f" * 64,
        started=started,
        release=release,
    )
    async with recovery_sessions() as first_session:
        first = await _prepare_broadcast_intent(first_session)
        first_attempt = asyncio.create_task(_broadcast(first_session, first, adapter))
        try:
            await asyncio.wait_for(started.wait(), timeout=10)
            async with recovery_sessions() as second_session:
                second = await _seed_additional_broadcast_intent(
                    second_session,
                    first,
                )
                with pytest.raises(
                    FinancialLedgerConflict,
                    match="Another EVM Mainnet withdrawal for this sender is unresolved",
                ):
                    await _broadcast(second_session, second, adapter)
            assert adapter.calls == 1
        finally:
            release.set()
        result = await asyncio.wait_for(first_attempt, timeout=10)
        assert result.tx_hash == adapter.tx_hash
        assert adapter.calls == 1


@pytest.mark.asyncio
async def test_postgres_rejects_duplicate_active_sender_nonce(
    recovery_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with recovery_sessions() as session:
        first = await _seed_withdrawal(session)
        second = await _seed_additional_broadcast_intent(session, first)
        with pytest.raises(IntegrityError):
            async with session.begin_nested():
                second.execution.nonce = 7
                second.execution.signed_transaction_hash = "0x" + "c" * 64
                second.execution.signer_id = "isolated-test-signer"
                second.execution.recovery_status = "prepared"
                await session.flush()
        active_nonce_count = await session.scalar(
            select(func.count())
            .select_from(EthereumWithdrawalExecution)
            .where(
                EthereumWithdrawalExecution.network_id == first.network.id,
                EthereumWithdrawalExecution.sender_address == first.sender,
                EthereumWithdrawalExecution.nonce == 7,
                EthereumWithdrawalExecution.recovery_status.in_(
                    (
                        "prepared",
                        "broadcast_uncertain",
                        "pending",
                        "replaced",
                        "dropped",
                        "manual_review",
                    )
                ),
            )
        )
        assert active_nonce_count == 1


@pytest.mark.asyncio
async def test_watcher_confirms_and_settles_mainnet_withdrawal_after_restart(
    recovery_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with recovery_sessions() as session:
        data = await _seed_withdrawal(session)
        data.network.confirmations = 1
        provider = StaticMainnetWatcherProvider()
        provider.transaction_info = SimpleNamespace(
            status="success",
            confirmations=1,
            block_number=501,
            block_hash="b" * 64,
            network_fee=Decimal("0.001"),
            finalized=False,
        )
        recovery_adapter = _adapter_for(
            data,
            _observation(
                original={
                    "hash": bytes.fromhex(data.signed_hash[2:]),
                    "from": data.sender,
                    "nonce": 7,
                }
            ),
        )
        watcher = _watcher_for(provider, recovery_adapter)

        await watcher._update_pending(session)

        ledger = FinancialLedgerService(session)
        assert data.transaction.status == TxStatus.CONFIRMED
        assert data.transaction.network_fee_is_actual is True
        assert data.transaction.fee_amount == Decimal("0.001")
        assert data.transaction.network_fee_usd == Decimal("3.000")
        assert data.operation.status == "succeeded"
        assert data.execution.recovery_status == "confirmed"
        assert await ledger._account_balance(data.reserved_account.id) == Decimal("0")
        await session.commit()


@pytest.mark.asyncio
async def test_mainnet_watcher_scans_idempotently_and_handles_reorg_funds_safely(
    recovery_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_isolated_broadcast(monkeypatch)
    event_hash = "0x" + "c" * 64
    event = {
        "tx_hash": event_hash,
        "value_wei": 100_000_000_000_000_000,
        "from": "0x" + "4" * 40,
        "to": "0x" + "1" * 40,
        "block_number": 301,
        "block_hash": "d" * 64,
        "event_index": -1,
    }
    provider = StaticMainnetWatcherProvider()
    provider.native_event = event
    provider.transaction_info = SimpleNamespace(
        status="success",
        confirmations=1,
        block_number=301,
        block_hash="d" * 64,
        network_fee=None,
        finalized=False,
    )
    provider.canonical_hashes = {300: "e" * 64, 301: "d" * 64}

    async with recovery_sessions() as session:
        data = await _seed_withdrawal(
            session,
            attempt_count=0,
            operation_status="reserved",
        )
        data.network.confirmations = 1
        data.address.deposit_scan_state = "active"
        await session.flush()
        address = await session.scalar(
            select(WalletAddress)
            .options(
                selectinload(WalletAddress.network),
                selectinload(WalletAddress.wallet),
            )
            .where(WalletAddress.id == data.address.id)
        )
        assert address is not None
        watcher = _watcher_for(
            provider,
            _adapter_for(data, _observation()),
        )

        await watcher._scan_address(session, address)
        await watcher._scan_address(session, address)
        matching_transactions = await session.scalar(
            select(func.count())
            .select_from(Transaction)
            .where(
                Transaction.network_id == data.network.id,
                Transaction.tx_hash == event_hash,
            )
        )
        assert matching_transactions == 1

        await watcher._update_pending(session)
        await watcher._credit_confirmed_deposits(session)
        deposit = await session.scalar(
            select(Deposit)
            .join(Transaction, Deposit.transaction_id == Transaction.id)
            .where(Transaction.tx_hash == event_hash)
        )
        assert deposit is not None
        assert deposit.ledger_state == "credited"
        deposit_journal_count = await session.scalar(
            select(func.count())
            .select_from(FinancialJournal)
            .where(
                FinancialJournal.deposit_id == deposit.id,
                FinancialJournal.journal_type == "deposit",
            )
        )
        assert deposit_journal_count == 1

        provider.canonical_hashes[301] = "f" * 64
        await watcher._check_deposit_reorgs(session)
        assert deposit.ledger_state == "reversed"
        reversal_count = await session.scalar(
            select(func.count())
            .select_from(FinancialJournal)
            .where(
                FinancialJournal.deposit_id == deposit.id,
                FinancialJournal.journal_type == "deposit_reversal",
            )
        )
        assert reversal_count == 1

        provider.canonical_hashes[300] = "a" * 64
        await watcher._check_deposit_reorgs(session)
        assert data.deposit.ledger_state == "review_required"
        assert data.deposit.credit_error_code == "reorg_reversal_requires_review"
        assert data.transaction.status == TxStatus.PENDING
        funding_transaction = await session.get(Transaction, data.deposit.transaction_id)
        assert funding_transaction is not None
        assert funding_transaction.status == TxStatus.CONFIRMED
        funding_reversal_count = await session.scalar(
            select(func.count())
            .select_from(FinancialJournal)
            .where(
                FinancialJournal.deposit_id == data.deposit.id,
                FinancialJournal.journal_type == "deposit_reversal",
            )
        )
        assert funding_reversal_count == 0

        await FinancialLedgerService(session).settle_reviewed_withdrawal(
            quote_id=data.quote.id,
            succeeded=False,
        )
        await watcher._check_deposit_reorgs(session)
        assert data.deposit.ledger_state == "reversed"
        assert data.operation.status == "failed"
        funding_transaction = await session.get(Transaction, data.deposit.transaction_id)
        assert funding_transaction is not None
        assert funding_transaction.status == TxStatus.FAILED
        funding_reversal_count = await session.scalar(
            select(func.count())
            .select_from(FinancialJournal)
            .where(
                FinancialJournal.deposit_id == data.deposit.id,
                FinancialJournal.journal_type == "deposit_reversal",
            )
        )
        assert funding_reversal_count == 1
        await session.commit()
