from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.routes.wallets import TransferQuoteIn
from app.api.routes.admin import list_withdrawals_pending_review
from app.blockchain.adapters.base import BroadcastResult, FeeEstimate, TxInfo
from app.bot.handlers import send


async def _pin_verified_state(session: AsyncSession, user, quote_id) -> AsyncMock:
    user.withdrawal_pin_hash = "test-pin-hash"
    await session.commit()
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={"pin_verified_quote_id": str(quote_id)})
    state.set_state = AsyncMock()
    state.update_data = AsyncMock()
    return state
from app.core.config import Settings, get_settings
from app.database.enums import (
    AssetKind,
    CheckStatus,
    TxDirection,
    TxStatus,
    UserStatus,
    WalletMode,
)
from app.database.models import (
    AuditLog,
    Deposit,
    FeeAssessment,
    FeeRule,
    FeeRuleAuditEvent,
    FinancialAccount,
    FinancialJournal,
    FinancialOperation,
    FinancialPosting,
    LedgerEntry,
    PaymentCheck,
    PaymentCheckClaim,
    SupportedNetwork,
    SupportedToken,
    Transaction,
    TransferQuote,
    User,
    Wallet,
    WalletAddress,
    WithdrawalReviewDecision,
)
from app.services.fee_policy_service import FeePolicyService
from app.services.check_service import CheckService
from app.services.financial_ledger_service import FinancialLedgerConflict, FinancialLedgerService
from app.services.price_service import PriceService, VerifiedPrice
from app.services.reviewed_withdrawal_service import ReviewedWithdrawalService
from app.services.transaction_service import TransactionService
from app.services.transfer_quote_service import (
    POLICY_VERSION,
    TransferQuoteIntegrityError,
    TransferQuoteService,
    enforce_minimum_policy,
    validate_tron_mainnet_fee_reserve,
)
from app.services.wallet_service import WalletService
from app.services.watcher_service import WatcherService


@pytest.fixture
async def quote_session():
    database_url = os.environ.get("STAGE_2_8_FEE_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip(
            "Set STAGE_2_8_FEE_TEST_DATABASE_URL to an isolated local PostgreSQL database"
        )
    parsed = make_url(database_url)
    if (
        parsed.drivername != "postgresql+asyncpg"
        or parsed.host not in {"127.0.0.1", "localhost"}
        or parsed.database != "stage28_fee_test"
    ):
        pytest.fail("Refusing to use a non-local or non-dedicated Stage 28 test database")

    engine = create_async_engine(database_url, poolclass=NullPool)
    async with engine.connect() as connection:
        version = await connection.scalar(text("SELECT version_num FROM alembic_version"))
        if version != "0080_ledger_status_nonce_lock":
            pytest.fail(
                "Expected Stage 28 schema 0080_ledger_status_nonce_lock, "
                f"found {version!r}"
            )

    sessions = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with sessions() as session:
        await session.execute(text("TRUNCATE TABLE users CASCADE"))
        await session.commit()
        yield session
    await engine.dispose()


@dataclass
class QuoteFixtureData:
    user: User
    recipient: User
    wallet: Wallet
    recipient_wallet: Wallet
    network: SupportedNetwork
    asset: SupportedToken
    usdt: SupportedToken
    native: SupportedToken


class FakeRedis:
    def __init__(self, values: dict[str, str] | None = None) -> None:
        self.values = values or {}
        self.writes: list[tuple[str, str, int]] = []

    async def mget(self, *keys: str) -> list[str | None]:
        return [self.values.get(key) for key in keys]

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def setex(self, key: str, ttl: int, value: str) -> None:
        self.values[key] = value
        self.writes.append((key, value, ttl))


class FakeAdapter:
    def __init__(self, token_balance: Decimal = Decimal("100")) -> None:
        self.token_balance = token_balance
        self.send_calls = 0

    async def verify_network_identity(self) -> None:
        return None

    def validate_address(self, address: str) -> str:
        return address.lower()

    async def get_token_balance(
        self,
        address: str,
        contract: str,
        decimals: int,
    ) -> Decimal:
        assert address and contract and decimals >= 0
        return self.token_balance

    async def send_transaction(self, **_: object) -> None:
        self.send_calls += 1
        raise AssertionError("Quote creation must never send a transaction")


class LifecycleAdapter(FakeAdapter):
    def __init__(
        self,
        *,
        native_symbol: str = "ETH",
        estimated_fee: Decimal = Decimal("0.005"),
        tx_hash: str = "0x" + "a" * 64,
        preserve_address_case: bool = False,
        balance: Decimal = Decimal("1000"),
    ) -> None:
        super().__init__()
        self.broadcast_calls = 0
        self.fail_after_signing = False
        self.tx_info: TxInfo | None = None
        self.native_symbol = native_symbol
        self.estimated_fee = estimated_fee
        self.tx_hash = tx_hash
        self.preserve_address_case = preserve_address_case
        self.balance = balance

    def validate_address(self, address: str) -> str:
        return address if self.preserve_address_case else address.lower()

    async def get_balance(self, address: str) -> Decimal:
        assert address
        return self.balance

    async def estimate_fee(
        self,
        *,
        from_address: str,
        to_address: str,
        value: Decimal,
        token_contract: str | None = None,
        token_decimals: int = 18,
    ) -> FeeEstimate:
        assert from_address and to_address and value > 0
        return FeeEstimate(
            gas_limit=21_000,
            max_fee_per_gas_wei=2_000_000_000,
            max_priority_fee_per_gas_wei=1_000_000_000,
            estimated_fee_native=self.estimated_fee,
            native_symbol=self.native_symbol,
        )

    async def send_transaction(
        self,
        *,
        private_key: str,
        to_address: str,
        value: Decimal,
        token_contract: str | None = None,
        token_decimals: int = 18,
        maximum_fee_native: Decimal | None = None,
        on_signed: Callable[[str, int | None], Awaitable[None]] | None = None,
        execution_settings: Settings | None = None,
    ) -> BroadcastResult:
        assert private_key and to_address and value > 0
        self.broadcast_calls += 1
        if on_signed is not None:
            await on_signed(self.tx_hash, None)
        if self.fail_after_signing:
            raise TimeoutError("provider timed out after transaction signing")
        return BroadcastResult(self.tx_hash)

    async def get_transaction(self, tx_hash: str) -> TxInfo | None:
        if tx_hash != self.tx_hash:
            return None
        return self.tx_info


class FakePrices:
    def __init__(self) -> None:
        self.values = {
            "ethereum": Decimal("3000"),
            "binancecoin": Decimal("600"),
            "matic-network": Decimal("0.5"),
            "solana": Decimal("150"),
            "tether": Decimal("1"),
        }

    async def get_verified_usd_price_snapshot(self, price_id: str) -> VerifiedPrice | None:
        value = self.values.get(price_id)
        if value is None:
            return None
        return VerifiedPrice(
            value_usd=value,
            source="unit-test-price-source",
            retrieved_at=datetime.now(UTC),
        )


def test_tron_usdt_withdrawal_minimum_is_exact_principal() -> None:
    with pytest.raises(ValueError, match="at least 40 USDT"):
        enforce_minimum_policy(
            amount=Decimal("39.999999"),
            amount_usd=Decimal("40.5"),
            operation_type="withdrawal",
            network_key="tron_mainnet",
            symbol="USDT",
        )

    enforce_minimum_policy(
        amount=Decimal("40"),
        amount_usd=Decimal("39.6"),
        operation_type="withdrawal",
        network_key="tron_mainnet",
        symbol="USDT",
    )


def test_other_transfers_keep_the_usd_equivalent_minimum() -> None:
    with pytest.raises(ValueError, match="at least 40 USD equivalent"):
        enforce_minimum_policy(
            amount=Decimal("39.99"),
            amount_usd=Decimal("39.99"),
            operation_type="withdrawal",
            network_key="ethereum",
            symbol="USDT",
        )

    enforce_minimum_policy(
        amount=Decimal("40"),
        amount_usd=Decimal("40"),
        operation_type="ledger_transfer",
        network_key="tron_mainnet",
        symbol="USDT",
    )


def test_tron_mainnet_quote_requires_the_maximum_trx_fee_reserve() -> None:
    usdt_reserve = validate_tron_mainnet_fee_reserve(
        asset_symbol="USDT",
        principal=Decimal("40"),
        maximum_network_fee=Decimal("1"),
        available_trx=Decimal("1"),
    )
    assert usdt_reserve["required"] == "1"

    trx_reserve = validate_tron_mainnet_fee_reserve(
        asset_symbol="TRX",
        principal=Decimal("40"),
        maximum_network_fee=Decimal("1"),
        available_trx=Decimal("41"),
    )
    assert trx_reserve["required"] == "41"

    with pytest.raises(ValueError, match="reserved network fee"):
        validate_tron_mainnet_fee_reserve(
            asset_symbol="USDT",
            principal=Decimal("40"),
            maximum_network_fee=Decimal("1"),
            available_trx=Decimal("0.999999"),
        )
    with pytest.raises(ValueError, match="principal plus reserved network fee"):
        validate_tron_mainnet_fee_reserve(
            asset_symbol="TRX",
            principal=Decimal("40"),
            maximum_network_fee=Decimal("1"),
            available_trx=Decimal("40.999999"),
        )


@pytest.fixture
async def quote_data(quote_session: AsyncSession) -> QuoteFixtureData:
    suffix = uuid4().hex[:12]
    user = User(
        telegram_id=10_000_000_000 + int(suffix, 16),
        username=f"quote_{suffix}",
        language="en",
        status=UserStatus.ACTIVE,
    )
    recipient = User(
        telegram_id=20_000_000_000 + int(suffix, 16),
        username=f"recipient_{suffix}",
        language="en",
        status=UserStatus.ACTIVE,
    )
    network = SupportedNetwork(
        key=f"quote_{suffix}",
        name="Quote test EVM",
        network_family="evm",
        chain_id=31337,
        is_testnet=True,
        native_symbol="ETH",
        explorer_url="https://example.invalid",
        is_active=True,
        confirmations=1,
    )
    native = SupportedToken(
        network=network,
        symbol="ETH",
        name="Ether",
        kind=AssetKind.NATIVE,
        decimals=18,
        coingecko_id="ethereum",
        is_active=True,
    )
    usdt = SupportedToken(
        network=network,
        symbol="USDT",
        name="Tether USD",
        kind=AssetKind.ERC20,
        contract_address="0x" + "2" * 40,
        decimals=6,
        coingecko_id="tether",
        is_active=True,
    )
    wallet = Wallet(
        user=user,
        mode=WalletMode.CUSTODIAL,
        label=f"quote-{suffix}",
        status="active",
        wallet_type="custodial",
        is_selected=True,
        is_active=True,
    )
    quote_session.add_all([user, recipient, network, native, usdt, wallet])
    await quote_session.flush()
    recipient_wallet = Wallet(
        user_id=recipient.id,
        mode=WalletMode.CUSTODIAL,
        label=f"recipient-{suffix}",
        status="active",
        wallet_type="custodial",
        is_selected=True,
        is_active=True,
        network_id=network.id,
        asset_token_id=usdt.id,
    )
    quote_session.add(recipient_wallet)
    await quote_session.flush()
    quote_session.add(
        WalletAddress(
            wallet_id=wallet.id,
            network_id=network.id,
            address="0x" + "1" * 40,
            last_scanned_block=0,
        )
    )
    await quote_session.flush()
    data = QuoteFixtureData(
        user=user,
        recipient=recipient,
        wallet=wallet,
        recipient_wallet=recipient_wallet,
        network=network,
        asset=native,
        usdt=usdt,
        native=native,
    )
    await fund_posted_usdt_balance(quote_session, data)
    return data


async def fund_testnet_deposit_balance(
    session: AsyncSession,
    data: QuoteFixtureData,
    *,
    settings: Settings,
    amount: Decimal,
) -> None:
    address = await session.scalar(
        select(WalletAddress).where(
            WalletAddress.wallet_id == data.wallet.id,
            WalletAddress.network_id == data.network.id,
        )
    )
    assert address is not None
    transaction = Transaction(
        user_id=data.user.id,
        wallet_id=data.wallet.id,
        network_id=data.network.id,
        token_id=data.asset.id,
        direction=TxDirection.DEPOSIT,
        status=TxStatus.CONFIRMED,
        amount=amount,
        asset_symbol=data.asset.symbol,
        from_address="0x" + "3" * 40,
        to_address=address.address,
        tx_hash=uuid4().hex * 2,
        block_number=123,
        block_hash="b" * 64,
        event_index=0,
        confirmations=data.network.confirmations,
    )
    session.add(transaction)
    await session.flush()
    deposit = Deposit(transaction_id=transaction.id)
    session.add(deposit)
    await session.flush()
    await FinancialLedgerService(session).credit_testnet_deposit(
        deposit.id,
        settings=settings,
    )


def _payment_check_service(
    session: AsyncSession,
    settings: Settings,
    adapter: LifecycleAdapter,
    prices: FakePrices,
) -> tuple[CheckService, SimpleNamespace]:
    adapters = SimpleNamespace(get=lambda *_args, **_kwargs: adapter)
    wallets = WalletService(session, settings, adapters)  # type: ignore[arg-type]
    transactions = TransactionService(
        session,
        settings,
        adapters,  # type: ignore[arg-type]
        prices,  # type: ignore[arg-type]
    )
    return (
        CheckService(session, settings, wallets, SimpleNamespace(), transactions),  # type: ignore[arg-type]
        adapters,
    )


async def _create_claimable_check(
    session: AsyncSession,
    data: QuoteFixtureData,
    *,
    amount: Decimal,
    max_activations: int = 1,
) -> PaymentCheck:
    data.recipient_wallet.asset_token_id = data.asset.id
    address = await session.scalar(
        select(WalletAddress).where(
            WalletAddress.wallet_id == data.recipient_wallet.id,
            WalletAddress.network_id == data.network.id,
        )
    )
    if address is None:
        session.add(
            WalletAddress(
                wallet_id=data.recipient_wallet.id,
                network_id=data.network.id,
                address="0x" + "9" * 40,
                last_scanned_block=0,
            )
        )
    check = PaymentCheck(
        code=f"CHK{uuid4().hex[:12].upper()}",
        creator_user_id=data.user.id,
        creator_wallet_id=data.wallet.id,
        network_id=data.network.id,
        token_id=data.asset.id,
        asset_symbol=data.asset.symbol,
        amount=amount,
        status=CheckStatus.ACTIVE,
        max_activations=max_activations,
        activations_used=0,
    )
    session.add(check)
    await session.flush()
    return check


async def fund_posted_usdt_balance(
    session: AsyncSession,
    data: QuoteFixtureData,
    *,
    funding_amount: Decimal = Decimal("120"),
) -> None:
    quote = TransferQuote(
        user_id=data.user.id,
        wallet_id=data.wallet.id,
        operation_type="ledger_transfer",
        network_id=data.network.id,
        asset_token_id=data.usdt.id,
        recipient_address=None,
        recipient_user_id=data.recipient.id,
        recipient_wallet_id=data.recipient_wallet.id,
        amount=Decimal("1"),
        recipient_amount=Decimal("1"),
        amount_usd=Decimal("1"),
        idempotency_key=None,
        fee_token_id=data.usdt.id,
        platform_fee_amount=Decimal("20"),
        platform_fee_usd=Decimal("20"),
        network_fee_token_id=None,
        estimated_network_fee=Decimal("0"),
        estimated_network_fee_usd=Decimal("0"),
        maximum_network_fee=None,
        maximum_network_fee_usd=None,
        price_provenance={},
        policy_version=POLICY_VERSION,
        request_fingerprint="0" * 64,
        status="confirmed",
        expires_at=datetime.now(UTC) + timedelta(days=1),
        confirmed_at=datetime.now(UTC),
    )
    session.add(quote)
    await session.flush()
    operation = FinancialOperation(
        quote_id=quote.id,
        operation_type="ledger_transfer",
        idempotency_key=f"test-funding:{uuid4().hex}",
        status="reserved",
    )
    wallet_account = FinancialAccount(
        account_type="customer_wallet",
        wallet_id=data.wallet.id,
        network_id=data.network.id,
        asset_token_id=data.usdt.id,
    )
    reserved_account = FinancialAccount(
        account_type="customer_reserved",
        wallet_id=data.wallet.id,
        network_id=data.network.id,
        asset_token_id=data.usdt.id,
    )
    payable_account = await session.scalar(
        select(FinancialAccount).where(
            FinancialAccount.account_type == "platform_fee_payable",
            FinancialAccount.wallet_id.is_(None),
            FinancialAccount.network_id == data.network.id,
            FinancialAccount.asset_token_id == data.usdt.id,
        )
    )
    create_payable_account = payable_account is None
    if payable_account is None:
        payable_account = FinancialAccount(
            account_type="platform_fee_payable",
            wallet_id=None,
            network_id=data.network.id,
            asset_token_id=data.usdt.id,
        )
    session.add_all([operation, wallet_account, reserved_account])
    if create_payable_account:
        session.add(payable_account)
    await session.flush()
    session.add(
        FeeAssessment(
            operation_id=operation.id,
            network_id=data.network.id,
            fee_token_id=data.usdt.id,
            fee_amount=Decimal("20"),
            fee_usd_amount=Decimal("20"),
            status="reserved",
        )
    )
    await session.flush()

    funding_journal = FinancialJournal(
        operation_id=operation.id,
        journal_type="internal_transfer",
        idempotency_key=f"test-funding-journal:{uuid4().hex}",
        status="draft",
    )
    session.add(funding_journal)
    await session.flush()
    session.add_all(
        [
            FinancialPosting(
                journal_id=funding_journal.id,
                account_id=payable_account.id,
                side="debit",
                amount=funding_amount,
            ),
            FinancialPosting(
                journal_id=funding_journal.id,
                account_id=wallet_account.id,
                side="credit",
                amount=funding_amount,
            ),
        ]
    )
    await session.flush()
    funding_journal.status = "posted"
    funding_journal.posted_at = datetime.now(UTC)
    await session.flush()

    reservation_journal = FinancialJournal(
        operation_id=operation.id,
        journal_type="reservation",
        idempotency_key=f"test-funding-reservation:{uuid4().hex}",
        status="draft",
    )
    session.add(reservation_journal)
    await session.flush()
    session.add_all(
        [
            FinancialPosting(
                journal_id=reservation_journal.id,
                account_id=wallet_account.id,
                side="debit",
                amount=Decimal("20"),
            ),
            FinancialPosting(
                journal_id=reservation_journal.id,
                account_id=reserved_account.id,
                side="credit",
                amount=Decimal("20"),
            ),
        ]
    )
    await session.flush()
    reservation_journal.status = "posted"
    reservation_journal.posted_at = datetime.now(UTC)
    await session.flush()


def build_service(
    session: AsyncSession,
    data: QuoteFixtureData,
    *,
    token_balance: Decimal = Decimal("100"),
) -> tuple[TransferQuoteService, FakeAdapter]:
    settings = get_settings().model_copy(
        update={
            "custodial_enabled": True,
            "network_mode": "testnet",
            "price_max_age_seconds": 300,
        }
    )
    adapter = FakeAdapter(token_balance)
    adapters = SimpleNamespace(
        get=lambda *args, **kwargs: adapter if args or kwargs else None
    )
    service = TransferQuoteService(
        session,
        settings,
        adapters,  # type: ignore[arg-type]
        FakePrices(),  # type: ignore[arg-type]
    )
    fee_estimate = FeeEstimate(
        gas_limit=21_000,
        max_fee_per_gas_wei=2_000_000_000,
        max_priority_fee_per_gas_wei=1_000_000_000,
        estimated_fee_native=Decimal("0.005"),
        native_symbol="ETH",
    )
    service.transactions.estimate_withdrawal = AsyncMock(
        return_value=(
            data.network,
            data.asset,
            "0x" + "1" * 40,
            "0x" + "a" * 40,
            fee_estimate,
        )
    )
    return service, adapter


async def build_reviewed_route_data(
    session: AsyncSession,
    data: QuoteFixtureData,
    network_key: str,
    *,
    funding_amount: Decimal = Decimal("120"),
    fee_token_decimals: int = 6,
) -> QuoteFixtureData:
    identities = {
        "ethereum": ("evm", "Ethereum Sepolia", 11155111, "ETH", "ETH", 18, "ethereum"),
        "arbitrum": ("evm", "Arbitrum Sepolia", 421614, "ETH", "ETH", 18, "ethereum"),
        "base": ("evm", "Base Sepolia", 84532, "ETH", "ETH", 18, "ethereum"),
        "bsc": ("evm", "BSC Testnet", 97, "BNB", "BNB", 18, "binancecoin"),
        "polygon": ("evm", "Polygon Amoy", 80002, "POL", "POL", 18, "matic-network"),
        "solana": ("solana", "Solana Devnet", 103, "SOL", "SOL", 9, "solana"),
    }
    (
        family,
        name,
        chain_id,
        native_symbol,
        asset_symbol,
        decimals,
        price_id,
    ) = identities[network_key]
    network = await session.scalar(
        select(SupportedNetwork).where(SupportedNetwork.key == network_key)
    )
    if network is None:
        network = SupportedNetwork(
            key=network_key,
            name=name,
            network_family=family,
            chain_id=chain_id,
            is_testnet=True,
            native_symbol=native_symbol,
            explorer_url="https://example.invalid",
            is_active=True,
            confirmations=1,
        )
        session.add(network)
        await session.flush()
    else:
        assert (
            network.network_family,
            network.chain_id,
            network.native_symbol,
            network.is_testnet,
            network.is_active,
        ) == (family, chain_id, native_symbol, True, True)
        network.confirmations = 1

    native = await session.scalar(
        select(SupportedToken).where(
            SupportedToken.network_id == network.id,
            SupportedToken.symbol == asset_symbol,
        )
    )
    if native is None:
        native = SupportedToken(
            network_id=network.id,
            symbol=asset_symbol,
            name=asset_symbol,
            kind=AssetKind.NATIVE,
            decimals=decimals,
            coingecko_id=price_id,
            is_active=True,
        )
        session.add(native)

    usdt = await session.scalar(
        select(SupportedToken).where(
            SupportedToken.network_id == network.id,
            SupportedToken.symbol == "USDT",
        )
    )
    if usdt is None:
        usdt = SupportedToken(
            network_id=network.id,
            symbol="USDT",
            name="Test USDT fee ledger asset",
            kind=AssetKind.ERC20,
            decimals=fee_token_decimals,
            coingecko_id="tether",
            is_active=True,
        )
        session.add(usdt)
    elif usdt.decimals != fee_token_decimals:
        usdt.decimals = fee_token_decimals
    await session.flush()

    recipient_wallets = await session.scalars(
        select(Wallet).where(Wallet.user_id == data.recipient.id)
    )
    for existing_wallet in recipient_wallets:
        existing_wallet.is_selected = False
    recipient_wallet = Wallet(
        user_id=data.recipient.id,
        mode=WalletMode.CUSTODIAL,
        label=f"recipient-{uuid4().hex[:8]}",
        status="active",
        wallet_type="custodial",
        is_selected=True,
        is_active=True,
        network_id=network.id,
        asset_token_id=usdt.id,
    )
    session.add(recipient_wallet)
    await session.flush()

    address = (
        f"0x{uuid4().hex}{uuid4().hex[:8]}"
        if family == "evm"
        else f"S{uuid4().hex}{uuid4().hex}"
    )
    session.add(
        WalletAddress(
            wallet_id=data.wallet.id,
            network_id=network.id,
            address=address,
            last_scanned_block=0,
        )
    )
    await session.flush()
    route_data = QuoteFixtureData(
        user=data.user,
        recipient=data.recipient,
        wallet=data.wallet,
        recipient_wallet=recipient_wallet,
        network=network,
        asset=native,
        usdt=usdt,
        native=native,
    )
    await fund_posted_usdt_balance(
        session,
        route_data,
        funding_amount=funding_amount,
    )
    return route_data


async def create_telegram_reviewed_quote(
    session: AsyncSession,
    data: QuoteFixtureData,
    settings: Settings,
    adapter: LifecycleAdapter,
    monkeypatch: pytest.MonkeyPatch,
    amount: Decimal,
) -> tuple[UUID, SimpleNamespace, SimpleNamespace, SimpleNamespace]:
    adapters = SimpleNamespace(get=lambda *_args, **_kwargs: adapter)
    monkeypatch.setattr(
        "app.blockchain.services.registry.AdapterRegistry",
        lambda _settings: adapters,
    )
    monkeypatch.setattr(send, "get_redis", AsyncMock(return_value=FakeRedis()))
    monkeypatch.setattr(send, "PriceService", lambda *_args: FakePrices())

    state = SimpleNamespace(
        get_data=AsyncMock(
            return_value={
                "wallet_id": data.wallet.id,
                "network_key": data.network.key,
                "symbol": data.asset.symbol,
                "to_username": None,
                "to_telegram_id": None,
                "to_address": (
                    "SoRecipient" + uuid4().hex
                    if data.network.network_family == "solana"
                    else "0x" + "B" * 40
                ),
                "recipient_name": None,
            }
        ),
        clear=AsyncMock(),
        set_state=AsyncMock(),
        update_data=AsyncMock(),
    )
    message = SimpleNamespace(
        text=str(amount),
        from_user=SimpleNamespace(id=data.user.telegram_id),
        chat=SimpleNamespace(id=data.user.telegram_id),
        message_id=100 + uuid4().int % 100_000,
        answer=AsyncMock(),
    )
    wallet_service = WalletService(session, settings, adapters)  # type: ignore[arg-type]
    await send.send_amount(message, state, session, settings, wallet_service)
    assert message.answer.await_count == 1
    quote_id = UUID(state.update_data.await_args.kwargs["quote_id"])
    return quote_id, message, state, adapters


@pytest.mark.asyncio
async def test_external_quote_is_fixed_point_owned_and_immutable(
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, adapter = build_service(quote_session, quote_data)
    quote = await service.create_quote(
        user=quote_data.user,
        wallet_id=quote_data.wallet.id,
        operation_type="withdrawal",
        network_key=quote_data.network.key,
        symbol="eth",
        amount=Decimal("0.02"),
        recipient_address="0x" + "A" * 40,
    )

    assert quote.amount == Decimal("0.020000000000000000")
    assert quote.amount_usd == Decimal("60.000000000000000000")
    assert quote.platform_fee_amount == Decimal("20.000000000000000000")
    assert quote.platform_fee_usd == Decimal("20.000000000000000000")
    assert quote.estimated_network_fee == Decimal("0.005000000000000000")
    assert quote.estimated_network_fee_usd == Decimal("15.000000000000000000")
    assert quote.policy_version == POLICY_VERSION
    assert quote.recipient_address == "0x" + "a" * 40
    assert quote.status == "quoted"
    assert quote.expires_at > quote.created_at
    assert quote.price_provenance["prices"]["transfer_asset"]["source"] == (
        "unit-test-price-source"
    )
    assert "request_fingerprint" not in await service.response(quote)
    assert adapter.send_calls == 0
    assert (
        await quote_session.scalar(
            select(func.count())
            .select_from(LedgerEntry)
            .where(LedgerEntry.user_id == quote_data.user.id)
        )
        == 0
    )
    assert (
        await quote_session.scalar(
            select(func.count())
            .select_from(Transaction)
            .where(Transaction.user_id == quote_data.user.id)
        )
        == 0
    )
    assert (
        await quote_session.scalar(
            select(func.count())
            .select_from(FinancialOperation)
            .where(FinancialOperation.quote_id == quote.id)
        )
        == 0
    )

    response = await service.response(quote)
    assert response["review_required"] is True
    assert response["recipient_amount"] == "0.020000000000000000"
    assert response["total_cost_usd"] == "95.000000000000000000"
    assert response["platform_fee"]["amount"] == "20.000000"
    assert response["platform_fee"]["asset"] == "USDT"
    assert response["total_cost_by_asset"][1] == {
        "role": "platform_fee",
        "asset": "USDT",
        "amount": "20.000000000000000000",
    }
    assert response["total_debit_by_asset"] == [
        {"asset": "ETH", "amount": "0.025000000000000000"},
        {"asset": "USDT", "amount": "20.000000000000000000"},
    ]

    retrieved = await service.get_quote(quote_id=quote.id, user_id=quote_data.user.id)
    assert retrieved.request_fingerprint == quote.request_fingerprint
    quote_id = quote.id
    with pytest.raises(LookupError):
        await service.get_quote(quote_id=quote_id, user_id=quote_data.recipient.id)
    monkeypatch.setattr(
        TransferQuoteService,
        "_fingerprint",
        classmethod(lambda cls, *args, **kwargs: "f" * 64),
    )
    with pytest.raises(TransferQuoteIntegrityError):
        await service.get_quote(quote_id=quote_id, user_id=quote_data.user.id)

    monkeypatch.undo()
    with pytest.raises(DBAPIError):
        await quote_session.execute(
            update(TransferQuote)
            .where(TransferQuote.id == quote_id)
            .values(amount=Decimal("0.03"))
        )
    await quote_session.rollback()
    persisted = await quote_session.scalar(
        select(TransferQuote).where(TransferQuote.id == quote_id)
    )
    assert persisted is not None
    assert persisted.amount == Decimal("0.020000000000000000")
    assert adapter.send_calls == 0


@pytest.mark.asyncio
async def test_admin_fee_is_snapshotted_and_expired_quote_reprices(
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.services.transfer_quote_service as quote_module

    monkeypatch.setattr(quote_module, "QUOTE_TTL_SECONDS", 1)
    rule = FeeRule(
        network_id=quote_data.network.id,
        asset_token_id=quote_data.asset.id,
        transaction_type="withdrawal",
        percentage_rate=Decimal("2"),
        fixed_service_fee_usd=Decimal("0"),
        minimum_service_fee_usd=Decimal("0"),
        maximum_service_fee_usd=Decimal("25"),
        enabled=True,
        version=1,
        updated_by=777,
    )
    quote_session.add(rule)
    await quote_session.commit()
    service, _ = build_service(quote_session, quote_data)
    request = {
        "user": quote_data.user,
        "wallet_id": quote_data.wallet.id,
        "operation_type": "withdrawal",
        "network_key": quote_data.network.key,
        "symbol": "ETH",
        "amount": Decimal("0.02"),
        "recipient_address": "0x" + "A" * 40,
        "idempotency_key": "stage28-admin-fee",
    }

    original = await service.create_quote(**request)
    assert original.platform_fee_amount == Decimal("1.200000")
    assert original.platform_fee_usd == Decimal("1.200000000000000000")
    assert original.price_provenance["fee_policy"]["version"] == 1

    updated = await FeePolicyService(quote_session).update_rule(
        rule_id=rule.id,
        percentage_rate=Decimal("1"),
        fixed_service_fee_usd=Decimal("0"),
        minimum_service_fee_usd=Decimal("0"),
        maximum_service_fee_usd=Decimal("25"),
        enabled=True,
        admin_telegram_id=123,
        reason="test fee adjustment",
    )
    assert updated is not None
    assert updated.version == 2
    unchanged = await service.get_quote(
        quote_id=original.id,
        user_id=quote_data.user.id,
    )
    assert unchanged.platform_fee_amount == Decimal("1.200000")
    assert unchanged.price_provenance["fee_policy"]["version"] == 1

    await asyncio.sleep(1.05)
    recalculated = await service.create_quote(**request)
    assert recalculated.id != original.id
    assert recalculated.platform_fee_amount == Decimal("0.600000")
    assert recalculated.price_provenance["fee_policy"]["version"] == 2
    assert original.idempotency_key == "stage28-admin-fee"

    events = list(
        await quote_session.scalars(
            select(FeeRuleAuditEvent).where(
                FeeRuleAuditEvent.fee_rule_id == rule.id
            )
        )
    )
    assert len(events) == 1
    assert events[0].admin_telegram_id == 123
    assert events[0].old_configuration["version"] == 1
    assert events[0].new_configuration["version"] == 2
    assert events[0].reason == "test fee adjustment"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "chain_status",
        "expected_status",
        "operation_status",
        "journal_type",
        "service_fee_enabled",
    ),
    [
        ("success", TxStatus.CONFIRMED, "succeeded", "accrual", True),
        ("failed", TxStatus.FAILED, "failed", "release", True),
        ("success", TxStatus.CONFIRMED, "succeeded", "accrual", False),
        ("failed", TxStatus.FAILED, "failed", "release", False),
    ],
)
async def test_reviewed_withdrawal_lifecycle_is_idempotent_and_reconciled(
    allow_financial_execution: None,
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
    monkeypatch: pytest.MonkeyPatch,
    chain_status: str,
    expected_status: TxStatus,
    operation_status: str,
    journal_type: str,
    service_fee_enabled: bool,
) -> None:
    from app.core import financial_execution

    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    await fund_testnet_deposit_balance(
        quote_session,
        quote_data,
        settings=settings,
        amount=Decimal("0.1"),
    )
    adapter = LifecycleAdapter()
    adapters = SimpleNamespace(get=lambda *args, **kwargs: adapter)
    prices = FakePrices()
    if not service_fee_enabled:
        quote_session.add(
            FeeRule(
                network_id=quote_data.network.id,
                asset_token_id=quote_data.asset.id,
                transaction_type="withdrawal",
                percentage_rate=Decimal("0"),
                fixed_service_fee_usd=Decimal("0"),
                minimum_service_fee_usd=Decimal("0"),
                maximum_service_fee_usd=Decimal("25"),
                enabled=False,
                version=1,
                updated_by=777,
            )
        )
        await quote_session.flush()
    quote_service = TransferQuoteService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        prices,  # type: ignore[arg-type]
    )
    quote = await quote_service.create_quote(
        user=quote_data.user,
        wallet_id=quote_data.wallet.id,
        operation_type="withdrawal",
        network_key=quote_data.network.key,
        symbol="ETH",
        amount=Decimal("0.02"),
        recipient_address="0x" + "A" * 40,
        idempotency_key="stage30-reviewed-withdrawal",
    )
    assert quote.maximum_network_fee == quote.estimated_network_fee
    assert quote.platform_fee_amount == (
        Decimal("20") if service_fee_enabled else Decimal("0")
    )
    service = ReviewedWithdrawalService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        prices,  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        financial_execution,
        "assert_financial_execution_allowed",
        lambda _action: None,
    )
    monkeypatch.setattr(
        service.transactions.wallets,
        "unlock_private_key",
        lambda _wallet: "test-only-signing-key",
    )
    operation, confirmed_quote = await service.ledger.reserve_reviewed_withdrawal(
        quote_id=quote.id,
        user_id=quote_data.user.id,
        idempotency_key="stage30-confirm",
        expected_is_testnet=True,
    )
    network = await quote_session.get(SupportedNetwork, confirmed_quote.network_id)
    assert operation.status == "reserved"
    assert operation.review_status == "pending_review"
    assert confirmed_quote.status == "confirmed"
    wallet_account = await service.ledger._get_account(
        account_type="customer_wallet",
        wallet_id=quote_data.wallet.id,
        network_id=quote_data.network.id,
        asset_token_id=quote_data.asset.id,
    )
    reserved_account = await service.ledger._get_account(
        account_type="customer_reserved",
        wallet_id=quote_data.wallet.id,
        network_id=quote_data.network.id,
        asset_token_id=quote_data.asset.id,
    )
    assert wallet_account is not None and reserved_account is not None
    assert await service.ledger._account_balance(wallet_account.id) == Decimal("0.08")
    assert await service.ledger._account_balance(reserved_account.id) == Decimal("0.02")
    assert confirmed_quote.wallet_id == quote_data.wallet.id
    assert network is not None and network.network_family == "evm"
    assert network.is_active and network.is_testnet and settings.is_testnet
    assert confirmed_quote.recipient_address == adapter.validate_address(
        confirmed_quote.recipient_address
    )
    assert confirmed_quote.maximum_network_fee is not None

    assert adapter.broadcast_calls == 0
    first = await service.approve(
        quote_id=quote.id,
        actor="stage30-admin",
        idempotency_key="stage30-admin-approval",
    )
    duplicate = await service.approve(
        quote_id=quote.id,
        actor="stage30-admin",
        idempotency_key="stage30-admin-approval",
    )
    assert first.id == duplicate.id
    assert adapter.broadcast_calls == 1
    assert first.tx_hash == "0x" + "a" * 64
    assert first.transfer_quote_id == quote.id
    assert first.service_fee_amount == quote.platform_fee_amount
    assert first.service_fee_usd == quote.platform_fee_usd

    adapter.tx_info = TxInfo(
        tx_hash=first.tx_hash,
        status=chain_status,
        block_number=123,
        confirmations=1 if chain_status == "success" else 0,
        from_address=first.from_address,
        to_address=first.to_address,
        value_wei=20_000_000_000_000_000,
        network_fee=Decimal("0.004"),
    )
    watcher = WatcherService(
        settings,
        adapters,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
    )
    await watcher._update_pending(quote_session)
    await quote_session.commit()

    settled = await quote_session.get(Transaction, first.id)
    assert settled is not None
    assert settled.status == expected_status
    assert settled.network_fee_is_actual is True
    assert settled.fee_amount == Decimal("0.004")
    assert settled.network_fee_usd == Decimal("12.000000000000000000")

    operation = await quote_session.scalar(
        select(FinancialOperation).where(FinancialOperation.quote_id == quote.id)
    )
    assessment = await quote_session.scalar(
        select(FeeAssessment).where(FeeAssessment.operation_id == operation.id)
    )
    journal = await quote_session.scalar(
        select(FinancialJournal).where(
            FinancialJournal.operation_id == operation.id,
            FinancialJournal.journal_type == journal_type,
        )
    )
    assert operation.status == operation_status
    assert await service.ledger._account_balance(wallet_account.id) == (
        Decimal("0.08") if chain_status == "success" else Decimal("0.1")
    )
    assert await service.ledger._account_balance(reserved_account.id) == Decimal("0")
    if chain_status == "success":
        clearing_account = await service.ledger._get_account(
            account_type="withdrawal_clearing",
            wallet_id=None,
            network_id=quote_data.network.id,
            asset_token_id=quote_data.asset.id,
        )
        assert clearing_account is not None
        assert await service.ledger._account_balance(clearing_account.id) == Decimal("0.02")
    if service_fee_enabled:
        assert assessment is not None
        assert assessment.status == (
            "accrued" if operation_status == "succeeded" else "released"
        )
        assert journal is not None
    else:
        assert assessment is None
        assert journal is None


@pytest.mark.asyncio
async def test_admin_rejection_is_idempotent_and_releases_principal_and_fee(
    allow_financial_execution: None,
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
) -> None:
    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    await fund_testnet_deposit_balance(
        quote_session,
        quote_data,
        settings=settings,
        amount=Decimal("0.1"),
    )
    adapter = LifecycleAdapter()
    adapters = SimpleNamespace(get=lambda *args, **kwargs: adapter)
    prices = FakePrices()
    quote = await TransferQuoteService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        prices,  # type: ignore[arg-type]
    ).create_quote(
        user=quote_data.user,
        wallet_id=quote_data.wallet.id,
        operation_type="withdrawal",
        network_key=quote_data.network.key,
        symbol="ETH",
        amount=Decimal("0.02"),
        recipient_address="0x" + "E" * 40,
        idempotency_key=f"admin-reject-{uuid4()}",
    )
    service = ReviewedWithdrawalService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        prices,  # type: ignore[arg-type]
    )
    initial_balance = await service.ledger.wallet_account_balances(
        quote_data.wallet.id
    )

    operation, _ = await service.request_review(
        quote_id=quote.id,
        user_id=quote_data.user.id,
        idempotency_key="admin-reject-request",
    )
    duplicate_operation, _ = await service.request_review(
        quote_id=quote.id,
        user_id=quote_data.user.id,
        idempotency_key="admin-reject-request",
    )
    assert duplicate_operation.id == operation.id
    reserved_balance = await service.ledger.wallet_account_balances(
        quote_data.wallet.id
    )
    assert (quote_data.network.key, "ETH", Decimal("0.08")) in reserved_balance
    assert (quote_data.network.key, "USDT", Decimal("80")) in reserved_balance
    assert adapter.broadcast_calls == 0

    rejected = await service.reject(
        quote_id=quote.id,
        actor="stage30-admin",
        idempotency_key="admin-reject-decision",
        reason="Test-only rejection",
    )
    duplicate_rejection = await service.reject(
        quote_id=quote.id,
        actor="stage30-admin",
        idempotency_key="admin-reject-decision",
        reason="Test-only rejection",
    )
    assert duplicate_rejection.id == rejected.id
    assert rejected.review_status == "rejected"
    assert rejected.status == "failed"
    assert await service.ledger.wallet_account_balances(
        quote_data.wallet.id
    ) == initial_balance
    assert adapter.broadcast_calls == 0
    decision_count = await quote_session.scalar(
        select(func.count())
        .select_from(WithdrawalReviewDecision)
        .where(WithdrawalReviewDecision.operation_id == operation.id)
    )
    assert decision_count == 1
    journal_types = set(
        await quote_session.scalars(
            select(FinancialJournal.journal_type).where(
                FinancialJournal.operation_id == operation.id
            )
        )
    )
    assert "withdrawal_release" in journal_types


@pytest.mark.asyncio
async def test_reviewed_withdrawal_rejects_insufficient_posted_principal(
    allow_financial_execution: None,
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
) -> None:
    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    adapter = LifecycleAdapter()
    adapters = SimpleNamespace(get=lambda *args, **kwargs: adapter)
    prices = FakePrices()
    quote = await TransferQuoteService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        prices,  # type: ignore[arg-type]
    ).create_quote(
        user=quote_data.user,
        wallet_id=quote_data.wallet.id,
        operation_type="withdrawal",
        network_key=quote_data.network.key,
        symbol=quote_data.asset.symbol,
        amount=Decimal("0.02"),
        recipient_address="0x" + "D" * 40,
        idempotency_key=f"insufficient-principal-{uuid4()}",
    )
    service = ReviewedWithdrawalService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        prices,  # type: ignore[arg-type]
    )

    with pytest.raises(
        FinancialLedgerConflict,
        match="Insufficient posted balance for withdrawal principal and fee",
    ):
        await service.request_review(
            quote_id=quote.id,
            user_id=quote_data.user.id,
            idempotency_key=f"insufficient-principal-confirm-{uuid4()}",
        )

    assert adapter.broadcast_calls == 0
    assert await quote_session.scalar(
        select(FinancialOperation).where(FinancialOperation.quote_id == quote.id)
    ) is None
    assert await quote_session.scalar(
        select(Transaction).where(Transaction.transfer_quote_id == quote.id)
    ) is None
    persisted_quote = await quote_session.get(TransferQuote, quote.id)
    assert persisted_quote is not None and persisted_quote.status == "quoted"


@pytest.mark.asyncio
async def test_stale_unsigned_reviewed_withdrawal_releases_reserved_fee(
    allow_financial_execution: None,
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
) -> None:
    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    await fund_testnet_deposit_balance(
        quote_session,
        quote_data,
        settings=settings,
        amount=Decimal("0.1"),
    )
    adapter = LifecycleAdapter()
    adapters = SimpleNamespace(get=lambda *args, **kwargs: adapter)
    prices = FakePrices()
    quote = await TransferQuoteService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        prices,  # type: ignore[arg-type]
    ).create_quote(
        user=quote_data.user,
        wallet_id=quote_data.wallet.id,
        operation_type="withdrawal",
        network_key=quote_data.network.key,
        symbol="ETH",
        amount=Decimal("0.02"),
        recipient_address="0x" + "B" * 40,
        idempotency_key="stage30-unsigned-recovery",
    )
    service = ReviewedWithdrawalService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        prices,  # type: ignore[arg-type]
    )
    operation, confirmed_quote = await service.ledger.reserve_reviewed_withdrawal(
        quote_id=quote.id,
        user_id=quote_data.user.id,
        idempotency_key="stage30-unsigned-recovery-confirm",
        expected_is_testnet=True,
    )
    await service._record_decision(
        quote_id=quote.id,
        action="approved",
        actor="stage30-admin",
        idempotency_key="stage30-unsigned-recovery-approval",
        reason=None,
    )
    operation_id = operation.id
    tx = Transaction(
        user_id=quote_data.user.id,
        wallet_id=quote_data.wallet.id,
        network_id=quote_data.network.id,
        token_id=quote_data.asset.id,
        direction=TxDirection.WITHDRAWAL,
        status=TxStatus.PENDING,
        amount=Decimal("0.02"),
        amount_usd=Decimal("60"),
        fee_amount=confirmed_quote.estimated_network_fee,
        network_fee_usd=confirmed_quote.estimated_network_fee_usd,
        transfer_quote_id=quote.id,
        service_fee_token_id=confirmed_quote.fee_token_id,
        service_fee_amount=confirmed_quote.platform_fee_amount,
        service_fee_usd=confirmed_quote.platform_fee_usd,
        asset_symbol=quote_data.asset.symbol,
        from_address="0x" + "1" * 40,
        to_address=confirmed_quote.recipient_address,
        idempotency_key=f"stage30-unsigned-recovery-{uuid4()}",
        created_at=datetime.now(UTC) - timedelta(minutes=10),
    )
    quote_session.add(tx)
    await quote_session.commit()

    watcher = WatcherService(
        settings,
        adapters,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
    )
    await watcher._update_pending(quote_session)
    await quote_session.commit()

    recovered = await quote_session.get(Transaction, tx.id)
    operation = await quote_session.get(FinancialOperation, operation_id)
    assert operation is not None
    assessment = await quote_session.scalar(
        select(FeeAssessment).where(FeeAssessment.operation_id == operation.id)
    )
    release_journal = await quote_session.scalar(
        select(FinancialJournal).where(
            FinancialJournal.operation_id == operation.id,
            FinancialJournal.journal_type == "release",
        )
    )
    assert recovered is not None
    assert recovered.status == TxStatus.FAILED
    assert recovered.tx_hash is None
    assert "before its signed transaction identity" in recovered.error_message
    assert operation.status == "failed"
    assert assessment is not None and assessment.status == "released"
    assert release_journal is not None
    principal_balance = await FinancialLedgerService(
        quote_session
    ).wallet_account_balances(quote_data.wallet.id)
    assert (quote_data.network.key, "ETH", Decimal("0.1")) in principal_balance
    assert adapter.broadcast_calls == 0


@pytest.mark.asyncio
async def test_reviewed_withdrawal_does_not_broadcast_after_stale_recovery(
    allow_financial_execution: None,
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import financial_execution

    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    await fund_testnet_deposit_balance(
        quote_session,
        quote_data,
        settings=settings,
        amount=Decimal("0.1"),
    )
    adapter = LifecycleAdapter()
    adapters = SimpleNamespace(get=lambda *args, **kwargs: adapter)
    prices = FakePrices()
    quote = await TransferQuoteService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        prices,  # type: ignore[arg-type]
    ).create_quote(
        user=quote_data.user,
        wallet_id=quote_data.wallet.id,
        operation_type="withdrawal",
        network_key=quote_data.network.key,
        symbol="ETH",
        amount=Decimal("0.02"),
        recipient_address="0x" + "C" * 40,
        idempotency_key=f"stage30-stale-recovery-race-{uuid4()}",
    )
    service = ReviewedWithdrawalService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        prices,  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        financial_execution,
        "assert_financial_execution_allowed",
        lambda _action: None,
    )
    monkeypatch.setattr(
        service.transactions.wallets,
        "unlock_private_key",
        lambda _wallet: "test-only-signing-key",
    )
    service.transactions.audit.add = AsyncMock()
    watcher = WatcherService(
        settings,
        adapters,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
    )

    async def recover_then_try_sign(**kwargs: object) -> BroadcastResult:
        tx = await quote_session.scalar(
            select(Transaction).where(Transaction.transfer_quote_id == quote.id)
        )
        assert tx is not None
        tx.created_at = datetime.now(UTC) - timedelta(minutes=10)
        await quote_session.commit()
        await watcher._update_pending(quote_session)
        await quote_session.commit()
        on_signed = kwargs["on_signed"]
        assert callable(on_signed)
        await on_signed("0x" + "c" * 64, None)
        raise AssertionError("Recovered withdrawal must not be broadcast")

    adapter.send_transaction = recover_then_try_sign  # type: ignore[method-assign]
    await service.request_review(
        quote_id=quote.id,
        user_id=quote_data.user.id,
        idempotency_key=f"stage30-stale-recovery-race-request-{uuid4()}",
    )
    with pytest.raises(ValueError, match="not broadcast"):
        await service.approve(
            quote_id=quote.id,
            actor="stage30-admin",
            idempotency_key=f"stage30-stale-recovery-race-approve-{uuid4()}",
        )

    tx = await quote_session.scalar(
        select(Transaction).where(Transaction.transfer_quote_id == quote.id)
    )
    operation = await quote_session.scalar(
        select(FinancialOperation).where(FinancialOperation.quote_id == quote.id)
    )
    assert tx is not None and tx.status == TxStatus.FAILED and tx.tx_hash is None
    assert operation is not None and operation.status == "failed"
    assert adapter.broadcast_calls == 0
    principal_balance = await FinancialLedgerService(
        quote_session
    ).wallet_account_balances(quote_data.wallet.id)
    assert (quote_data.network.key, "ETH", Decimal("0.1")) in principal_balance


@pytest.mark.asyncio
async def test_expired_reviewed_withdrawal_is_not_broadcast(
    allow_financial_execution: None,
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.services.transfer_quote_service as quote_module
    from app.core import financial_execution

    monkeypatch.setattr(quote_module, "QUOTE_TTL_SECONDS", 1)
    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    adapter = LifecycleAdapter()
    adapters = SimpleNamespace(get=lambda *args, **kwargs: adapter)
    prices = FakePrices()
    quote_service = TransferQuoteService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        prices,  # type: ignore[arg-type]
    )
    quote = await quote_service.create_quote(
        user=quote_data.user,
        wallet_id=quote_data.wallet.id,
        operation_type="withdrawal",
        network_key=quote_data.network.key,
        symbol="ETH",
        amount=Decimal("0.02"),
        recipient_address="0x" + "A" * 40,
        idempotency_key="stage30-expired-withdrawal",
    )
    service = ReviewedWithdrawalService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        prices,  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        financial_execution,
        "assert_financial_execution_allowed",
        lambda _action: None,
    )
    await asyncio.sleep(1.05)

    with pytest.raises(FinancialLedgerConflict, match="expired"):
        await service.request_review(
            quote_id=quote.id,
            user_id=quote_data.user.id,
            idempotency_key="stage30-expired-confirm",
        )
    persisted = await quote_session.get(TransferQuote, quote.id)
    assert persisted is not None and persisted.status == "expired"
    assert adapter.broadcast_calls == 0


@pytest.mark.asyncio
async def test_ambiguous_reviewed_broadcast_is_not_submitted_twice(
    allow_financial_execution: None,
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import financial_execution

    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    await fund_testnet_deposit_balance(
        quote_session,
        quote_data,
        settings=settings,
        amount=Decimal("0.1"),
    )
    adapter = LifecycleAdapter()
    adapter.fail_after_signing = True
    adapters = SimpleNamespace(get=lambda *args, **kwargs: adapter)
    prices = FakePrices()
    quote_service = TransferQuoteService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        prices,  # type: ignore[arg-type]
    )
    quote = await quote_service.create_quote(
        user=quote_data.user,
        wallet_id=quote_data.wallet.id,
        operation_type="withdrawal",
        network_key=quote_data.network.key,
        symbol="ETH",
        amount=Decimal("0.02"),
        recipient_address="0x" + "A" * 40,
        idempotency_key="stage30-timeout-withdrawal",
    )
    service = ReviewedWithdrawalService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        prices,  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        financial_execution,
        "assert_financial_execution_allowed",
        lambda _action: None,
    )
    monkeypatch.setattr(
        service.transactions.wallets,
        "unlock_private_key",
        lambda _wallet: "test-only-signing-key",
    )

    await service.request_review(
        quote_id=quote.id,
        user_id=quote_data.user.id,
        idempotency_key="stage30-timeout-confirm",
    )
    first = await service.approve(
        quote_id=quote.id,
        actor="stage30-admin",
        idempotency_key="stage30-timeout-approval",
    )
    adapter.fail_after_signing = False
    retry = await service.approve(
        quote_id=quote.id,
        actor="stage30-admin",
        idempotency_key="stage30-timeout-approval",
    )
    operation = await quote_session.scalar(
        select(FinancialOperation).where(FinancialOperation.quote_id == quote.id)
    )
    assessment = await quote_session.scalar(
        select(FeeAssessment).where(FeeAssessment.operation_id == operation.id)
    )
    assert retry.id == first.id
    assert retry.tx_hash == first.tx_hash
    assert retry.status == TxStatus.PENDING
    assert adapter.broadcast_calls == 1
    assert operation.status == "uncertain"
    assert assessment is not None and assessment.status == "reserved"
    ledger = FinancialLedgerService(quote_session)
    principal_account = await ledger._get_account(
        account_type="customer_wallet",
        wallet_id=quote_data.wallet.id,
        network_id=quote_data.network.id,
        asset_token_id=quote_data.asset.id,
    )
    reserved_account = await ledger._get_account(
        account_type="customer_reserved",
        wallet_id=quote_data.wallet.id,
        network_id=quote_data.network.id,
        asset_token_id=quote_data.asset.id,
    )
    assert principal_account is not None and reserved_account is not None
    assert await ledger._account_balance(principal_account.id) == Decimal("0.08")
    assert await ledger._account_balance(reserved_account.id) == Decimal("0.02")


@pytest.mark.asyncio
async def test_internal_transfer_quote_has_no_network_fee(
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def posted_balances(
        _service: FinancialLedgerService,
        wallet_id: int,
    ) -> list[tuple[str, str, Decimal]]:
        assert wallet_id == quote_data.wallet.id
        return [(quote_data.network.key, "USDT", Decimal("100"))]

    monkeypatch.setattr(
        FinancialLedgerService,
        "wallet_account_balances",
        posted_balances,
    )
    service, adapter = build_service(quote_session, quote_data)
    quote = await service.create_quote(
        user=quote_data.user,
        wallet_id=quote_data.wallet.id,
        operation_type="ledger_transfer",
        network_key=quote_data.network.key,
        symbol="USDT",
        amount=Decimal("40"),
        recipient_username=quote_data.recipient.username,
        idempotency_key="internal-quote-no-network-fee",
    )

    assert quote.recipient_user_id == quote_data.recipient.id
    assert quote.recipient_wallet_id == quote_data.recipient_wallet.id
    assert quote.recipient_address is None
    assert quote.network_fee_token_id is None
    assert quote.estimated_network_fee == 0
    assert quote.estimated_network_fee_usd == 0
    assert service.transactions.estimate_withdrawal.await_count == 0
    assert adapter.send_calls == 0


@pytest.mark.asyncio
async def test_internal_quote_response_does_not_expose_recipient_wallet_id() -> None:
    now = datetime.now(UTC)
    quote = SimpleNamespace(
        id=uuid4(),
        network_id=1,
        asset_token_id=2,
        fee_token_id=3,
        network_fee_token_id=None,
        amount_usd=Decimal("40"),
        platform_fee_usd=Decimal("20"),
        estimated_network_fee_usd=Decimal("0"),
        amount=Decimal("40"),
        platform_fee_amount=Decimal("20"),
        estimated_network_fee=Decimal("0"),
        status="quoted",
        expires_at=now + timedelta(minutes=5),
        recipient_user_id=9,
        recipient_wallet_id=99,
        recipient_address=None,
        wallet_id=5,
        operation_type="ledger_transfer",
        recipient_amount=Decimal("40"),
        maximum_network_fee=None,
        maximum_network_fee_usd=None,
        price_provenance={},
        policy_version="test-policy",
        created_at=now,
    )
    session = SimpleNamespace(
        get=AsyncMock(
            side_effect=[
                SimpleNamespace(key="test-network"),
                SimpleNamespace(symbol="USDT", decimals=6),
                SimpleNamespace(symbol="USDT", decimals=6),
                SimpleNamespace(username="recipient"),
            ]
        ),
        scalar=AsyncMock(return_value=None),
    )
    service = TransferQuoteService.__new__(TransferQuoteService)
    service.session = session

    response = await service.response(quote)

    assert response["recipient"] == {
        "type": "user",
        "user_id": 9,
        "username": "recipient",
    }


@pytest.mark.asyncio
async def test_quote_creation_idempotency_recovers_and_rejects_parameter_changes(
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
) -> None:
    service, adapter = build_service(quote_session, quote_data)
    parameters = {
        "user": quote_data.user,
        "wallet_id": quote_data.wallet.id,
        "operation_type": "withdrawal",
        "network_key": quote_data.network.key,
        "symbol": "ETH",
        "amount": Decimal("0.02"),
        "recipient_address": "0x" + "a" * 40,
        "idempotency_key": "telegram:quote-retry",
    }

    original = await service.create_quote(**parameters)
    recovered = await service.create_quote(**parameters)

    assert recovered.id == original.id
    assert recovered.request_fingerprint == original.request_fingerprint
    assert (
        await quote_session.scalar(
            select(func.count())
            .select_from(TransferQuote)
            .where(
                TransferQuote.user_id == quote_data.user.id,
                TransferQuote.idempotency_key == "telegram:quote-retry",
            )
        )
        == 1
    )
    with pytest.raises(LookupError, match="Wallet not found"):
        await service.create_quote(
            **{**parameters, "wallet_id": quote_data.wallet.id + 1000}
        )
    with pytest.raises(ValueError, match="already bound"):
        await service.create_quote(
            **{**parameters, "amount": Decimal("0.03")}
        )
    assert adapter.send_calls == 0


@pytest.mark.asyncio
async def test_concurrent_quote_retries_return_one_persisted_quote(
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
) -> None:
    sessions = async_sessionmaker(
        quote_session.bind,
        expire_on_commit=False,
        class_=AsyncSession,
    )
    parameters = {
        "user": quote_data.user,
        "wallet_id": quote_data.wallet.id,
        "operation_type": "withdrawal",
        "network_key": quote_data.network.key,
        "symbol": "ETH",
        "amount": Decimal("0.02"),
        "recipient_address": "0x" + "a" * 40,
        "idempotency_key": "telegram:concurrent-quote",
    }
    await quote_session.commit()

    async def create() -> TransferQuote:
        async with sessions() as session:
            service, _ = build_service(session, quote_data)
            return await service.create_quote(**parameters)

    first, second = await asyncio.gather(create(), create())

    assert first.id == second.id
    assert (
        await quote_session.scalar(
            select(func.count())
            .select_from(TransferQuote)
            .where(
                TransferQuote.user_id == quote_data.user.id,
                TransferQuote.idempotency_key == "telegram:concurrent-quote",
            )
        )
        == 1
    )


@pytest.mark.asyncio
async def test_usdt_transfer_requires_principal_plus_platform_fee(
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    balances = iter(
        [
            [(quote_data.network.key, "USDT", Decimal("59.99"))],
            [(quote_data.network.key, "USDT", Decimal("60"))],
        ]
    )

    async def posted_balances(
        _service: FinancialLedgerService,
        _wallet_id: int,
    ) -> list[tuple[str, str, Decimal]]:
        return next(balances)

    monkeypatch.setattr(
        FinancialLedgerService,
        "wallet_account_balances",
        posted_balances,
    )
    poor_service, _ = build_service(
        quote_session,
        quote_data,
        token_balance=Decimal("59.99"),
    )
    with pytest.raises(ValueError, match="Insufficient posted USDT"):
        await poor_service.create_quote(
            user=quote_data.user,
            wallet_id=quote_data.wallet.id,
            operation_type="ledger_transfer",
            network_key=quote_data.network.key,
            symbol="USDT",
            amount=Decimal("40"),
            recipient_username=quote_data.recipient.username,
            idempotency_key="internal-quote-underfunded",
        )

    funded_service, _ = build_service(
        quote_session,
        quote_data,
        token_balance=Decimal("60"),
    )
    quote = await funded_service.create_quote(
        user=quote_data.user,
        wallet_id=quote_data.wallet.id,
        operation_type="ledger_transfer",
        network_key=quote_data.network.key,
        symbol="USDT",
        amount=Decimal("40"),
        recipient_username=quote_data.recipient.username,
        idempotency_key="internal-quote-funded",
    )
    assert quote.amount_usd == Decimal("40.000000000000000000")
    assert quote.platform_fee_amount == Decimal("20.000000000000000000")
    response = await funded_service.response(quote)
    assert response["total_debit_by_asset"] == [
        {"asset": "USDT", "amount": "60.000000000000000000"}
    ]


@pytest.mark.asyncio
async def test_quote_rejects_under_minimum_and_insufficient_usdt(
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _ = build_service(quote_session, quote_data)
    with pytest.raises(ValueError, match="at least 40 USD"):
        await service.create_quote(
            user=quote_data.user,
            wallet_id=quote_data.wallet.id,
            operation_type="withdrawal",
            network_key=quote_data.network.key,
            symbol="ETH",
            amount=Decimal("0.01"),
            recipient_address="0x" + "a" * 40,
        )

    async def insufficient_fee_balance(
        _service: FinancialLedgerService,
        _wallet_id: int,
    ) -> list[tuple[str, str, Decimal]]:
        return [(quote_data.network.key, "USDT", Decimal("19.99"))]

    monkeypatch.setattr(
        FinancialLedgerService,
        "wallet_account_balances",
        insufficient_fee_balance,
    )
    poor_service, _ = build_service(quote_session, quote_data)
    with pytest.raises(ValueError, match="available USDT"):
        await poor_service.create_quote(
            user=quote_data.user,
            wallet_id=quote_data.wallet.id,
            operation_type="withdrawal",
            network_key=quote_data.network.key,
            symbol="ETH",
            amount=Decimal("0.02"),
            recipient_address="0x" + "a" * 40,
        )
    assert (
        await quote_session.scalar(
            select(TransferQuote.id).where(
                TransferQuote.user_id == quote_data.user.id,
                TransferQuote.operation_type == "withdrawal",
            )
        )
        is None
    )


@pytest.mark.asyncio
async def test_active_checks_are_reserved_from_available_usdt(
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quote_session.add(
        PaymentCheck(
            code=f"q{uuid4().hex[:30]}",
            creator_user_id=quote_data.user.id,
            creator_wallet_id=quote_data.wallet.id,
            network_id=quote_data.network.id,
            token_id=quote_data.usdt.id,
            asset_symbol="USDT",
            amount=Decimal("1"),
            status=CheckStatus.ACTIVE,
            max_activations=1,
            activations_used=0,
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )
    )
    async def available_ledger_balance(
        _service: FinancialLedgerService,
        _wallet_id: int,
    ) -> list[tuple[str, str, Decimal]]:
        return [(quote_data.network.key, "USDT", Decimal("20"))]

    monkeypatch.setattr(
        FinancialLedgerService,
        "wallet_account_balances",
        available_ledger_balance,
    )
    service, _ = build_service(
        quote_session,
        quote_data,
        token_balance=Decimal("20"),
    )

    with pytest.raises(ValueError, match="available USDT"):
        await service.create_quote(
            user=quote_data.user,
            wallet_id=quote_data.wallet.id,
            operation_type="withdrawal",
            network_key=quote_data.network.key,
            symbol="ETH",
            amount=Decimal("0.02"),
            recipient_address="0x" + "a" * 40,
        )


@pytest.mark.asyncio
async def test_quote_expires_on_retrieval(
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.services.transfer_quote_service as quote_module

    monkeypatch.setattr(quote_module, "QUOTE_TTL_SECONDS", 1)
    service, _ = build_service(quote_session, quote_data)
    quote = await service.create_quote(
        user=quote_data.user,
        wallet_id=quote_data.wallet.id,
        operation_type="withdrawal",
        network_key=quote_data.network.key,
        symbol="ETH",
        amount=Decimal("0.02"),
        recipient_address="0x" + "a" * 40,
    )
    await asyncio.sleep(1.05)

    retrieved = await service.get_quote(quote_id=quote.id, user_id=quote_data.user.id)
    assert retrieved.status == "expired"
    assert retrieved.request_fingerprint == quote.request_fingerprint


def test_quote_request_rejects_client_fingerprint() -> None:
    with pytest.raises(ValueError):
        TransferQuoteIn.model_validate(
            {
                "wallet_id": 1,
                "operation_type": "ledger_transfer",
                "network_key": "ethereum",
                "symbol": "ETH",
                "amount": "0.02",
                "recipient_username": "recipient",
                "request_fingerprint": "client-controlled",
            }
        )


def test_token_precision_rejects_unrepresentable_amount() -> None:
    token = SimpleNamespace(symbol="USDT", decimals=6)

    TransferQuoteService._validate_token_precision(Decimal("0.000001"), token)
    with pytest.raises(ValueError, match="more than 6 decimal places"):
        TransferQuoteService._validate_token_precision(
            Decimal("0.0000001"),
            token,
        )


@pytest.mark.parametrize("age_seconds", [-301, 60])
async def test_verified_price_refreshes_stale_or_future_redis_data(
    age_seconds: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.services.price_service as price_module

    monkeypatch.setattr(price_module, "_VERIFIED_MEM", {})
    stale_timestamp = str(time.time() + age_seconds)
    redis = FakeRedis(
        {
            "verified_price:ethereum": json.dumps(
                {
                    "value_usd": "2500",
                    "source": "https://api.coingecko.com/api/v3",
                    "retrieved_at": datetime.fromtimestamp(
                        float(stale_timestamp),
                        UTC,
                    ).isoformat(),
                }
            ),
        }
    )
    settings = get_settings().model_copy(update={"price_max_age_seconds": 300})
    service = PriceService(settings, redis)  # type: ignore[arg-type]
    service._fetch = AsyncMock(return_value={"ethereum": Decimal("3000")})  # type: ignore[method-assign]

    snapshot = await service.get_verified_usd_price_snapshot("ethereum")

    assert snapshot is not None
    assert snapshot.value_usd == Decimal("3000")
    assert snapshot.source == "https://api.coingecko.com/api/v3"
    assert len(redis.writes) == 4
    service._fetch.assert_awaited_once_with(["ethereum"])


@pytest.mark.asyncio
async def test_verified_price_does_not_refresh_cache_age_on_read() -> None:
    import app.services.price_service as price_module

    price_module._VERIFIED_MEM.clear()
    timestamp = datetime.fromtimestamp(time.time() - 30, UTC).isoformat()
    redis = FakeRedis(
        {
            "verified_price:ethereum": json.dumps(
                {
                    "value_usd": "3000",
                    "source": "https://api.coingecko.com/api/v3",
                    "retrieved_at": timestamp,
                }
            ),
        }
    )
    settings = get_settings().model_copy(update={"price_max_age_seconds": 300})
    service = PriceService(settings, redis)  # type: ignore[arg-type]
    service._fetch = AsyncMock(return_value={})  # type: ignore[method-assign]

    snapshot = await service.get_verified_usd_price_snapshot("ethereum")

    assert snapshot is not None
    assert snapshot.value_usd == Decimal("3000")
    assert snapshot.retrieved_at.isoformat() == timestamp
    assert redis.writes == []
    service._fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_price_fetch_preserves_decimal_precision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.services.price_service as price_module

    class FakeHttpClient:
        def __init__(self, **kwargs: object) -> None:
            assert kwargs

        async def __aenter__(self) -> FakeHttpClient:
            return self

        async def __aexit__(self, *_args: object) -> None:
            assert len(_args) == 3
            return None

        async def get(self, url: str, **kwargs: object) -> httpx.Response:
            assert url.endswith("/simple/price")
            assert kwargs
            return httpx.Response(
                200,
                request=httpx.Request("GET", url),
                content=b'{"ethereum":{"usd":1.123456789012345678}}',
            )

    monkeypatch.setattr(price_module.httpx, "AsyncClient", FakeHttpClient)
    service = PriceService(get_settings(), FakeRedis())  # type: ignore[arg-type]

    prices = await service._fetch(["ethereum"])

    assert prices["ethereum"] == Decimal("1.123456789012345678")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("network_key", "amount", "native_symbol", "fee", "preserve_address_case"),
    [
        ("ethereum", Decimal("0.02"), "ETH", Decimal("0.005"), False),
        ("arbitrum", Decimal("0.02"), "ETH", Decimal("0.005"), False),
        ("base", Decimal("0.02"), "ETH", Decimal("0.005"), False),
        ("polygon", Decimal("100"), "POL", Decimal("0.005"), False),
        ("solana", Decimal("0.3"), "SOL", Decimal("0.000005"), True),
    ],
)
async def test_telegram_reviewed_withdrawal_confirmation_lifecycle(
    allow_financial_execution: None,
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
    monkeypatch: pytest.MonkeyPatch,
    network_key: str,
    amount: Decimal,
    native_symbol: str,
    fee: Decimal,
    preserve_address_case: bool,
) -> None:
    from app.core import financial_execution

    data = await build_reviewed_route_data(quote_session, quote_data, network_key)
    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    await fund_testnet_deposit_balance(
        quote_session,
        data,
        settings=settings,
        amount=Decimal("1000"),
    )
    tx_hash = f"offline-{network_key}-{uuid4().hex}"
    adapter = LifecycleAdapter(
        native_symbol=native_symbol,
        estimated_fee=fee,
        tx_hash=tx_hash,
        preserve_address_case=preserve_address_case,
    )
    quote_id, message, _state, adapters = await create_telegram_reviewed_quote(
        quote_session,
        data,
        settings,
        adapter,
        monkeypatch,
        amount,
    )
    quote_text = message.answer.await_args.args[0]
    assert "<b>Комиссии</b>" in quote_text
    assert "Сервис · <b>" in quote_text
    assert quote_text.count("Сеть · <b>") >= 2
    assert "USDT" in quote_text
    assert adapter.broadcast_calls == 0

    monkeypatch.setattr(send, "_safe_edit", AsyncMock())
    review_callback = SimpleNamespace(
        data=f"quote:review:{quote_id}",
        from_user=SimpleNamespace(id=data.user.telegram_id),
        answer=AsyncMock(),
    )
    await send.review_transfer_quote(review_callback, quote_session, settings)
    review_keyboard = send._safe_edit.await_args.args[2]
    review_callbacks = [
        button.callback_data
        for row in review_keyboard.inline_keyboard
        for button in row
    ]
    assert f"quote:confirm-reviewed:{quote_id}" in review_callbacks
    assert "send:start" in review_callbacks


    assert financial_execution.FINANCIAL_EXECUTION_ENABLED is False
    monkeypatch.setattr(
        financial_execution,
        "assert_financial_execution_allowed",
        lambda _operation: None,
    )
    monkeypatch.setattr(
        WalletService,
        "unlock_private_key",
        lambda _self, _wallet: "offline-test-only-key",
    )
    monkeypatch.setattr(
        WalletService,
        "unlock_solana_key",
        lambda _self, _wallet: "offline-test-only-solana-key",
    )
    initial_balance = await FinancialLedgerService(
        quote_session
    ).wallet_account_balances(data.wallet.id)
    assert (network_key, "USDT", Decimal("100")) in initial_balance

    confirmation_callback = SimpleNamespace(
        data=f"quote:confirm-reviewed:{quote_id}",
        from_user=SimpleNamespace(id=data.user.telegram_id),
        answer=AsyncMock(),
    )
    data.user.withdrawal_pin_hash = "test-pin-hash"
    await quote_session.commit()
    pin_state = AsyncMock()
    pin_state.get_data = AsyncMock(
        return_value={"pin_verified_quote_id": str(quote_id)}
    )
    await send.confirm_reviewed_withdrawal(
        confirmation_callback,
        quote_session,
        settings,
        pin_state,
    )
    operation = await quote_session.scalar(
        select(FinancialOperation).where(FinancialOperation.quote_id == quote_id)
    )
    transaction = await quote_session.scalar(
        select(Transaction).where(Transaction.transfer_quote_id == quote_id)
    )
    assert operation is not None and operation.review_status == "pending_review"
    assert transaction is None
    assert adapter.broadcast_calls == 0
    assert "ОЖИДАЕТ ПРОВЕРКИ" in send._safe_edit.await_args.args[1]
    reserved_balance = await FinancialLedgerService(
        quote_session
    ).wallet_account_balances(data.wallet.id)
    assert (network_key, "USDT", Decimal("80")) in reserved_balance
    assert (network_key, data.asset.symbol, Decimal("1000") - amount) in reserved_balance

    transaction = await ReviewedWithdrawalService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        FakePrices(),  # type: ignore[arg-type]
    ).approve(
        quote_id=quote_id,
        actor="stage30-admin",
        idempotency_key=f"telegram-lifecycle-approval-{quote_id}",
    )
    assert transaction.status == TxStatus.BROADCASTED
    assert transaction.tx_hash == tx_hash
    assert transaction.service_fee_amount == Decimal("20")
    assert transaction.service_fee_usd == Decimal("20")
    assert transaction.fee_amount == fee
    assert adapter.broadcast_calls == 1
    reserved_balance = await FinancialLedgerService(
        quote_session
    ).wallet_account_balances(data.wallet.id)
    assert (network_key, "USDT", Decimal("80")) in reserved_balance

    await send.confirm_reviewed_withdrawal(
        confirmation_callback,
        quote_session,
        settings,
        pin_state,
    )
    assert adapter.broadcast_calls == 1

    adapter.tx_info = TxInfo(
        tx_hash=tx_hash,
        status="success",
        block_number=123,
        confirmations=1,
        from_address=transaction.from_address,
        to_address=transaction.to_address,
        value_wei=1,
        network_fee=fee * Decimal("0.8"),
        finalized=network_key == "solana",
    )
    watcher = WatcherService(settings, adapters, None)  # type: ignore[arg-type]
    await watcher._update_pending(quote_session)
    await quote_session.commit()
    await quote_session.refresh(transaction)
    assert transaction.status == TxStatus.CONFIRMED

@pytest.mark.asyncio
async def test_payment_check_claim_reserves_once_and_waits_for_review(
    allow_financial_execution: None,
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
) -> None:
    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    await fund_testnet_deposit_balance(
        quote_session,
        quote_data,
        settings=settings,
        amount=Decimal("0.1"),
    )
    adapter = LifecycleAdapter()
    check = await _create_claimable_check(
        quote_session,
        quote_data,
        amount=Decimal("0.001"),
    )
    service, _ = _payment_check_service(
        quote_session,
        settings,
        adapter,
        FakePrices(),
    )

    first = await service.claim_after_channel_ok(
        check=check,
        claimer=quote_data.recipient,
    )
    duplicate = await service.claim_after_channel_ok(
        check=check,
        claimer=quote_data.recipient,
    )

    assert first.claim.id == duplicate.claim.id
    assert first.status == "pending_review"
    assert first.operation.review_status == "pending_review"
    assert first.quote.amount == Decimal("0.001")
    assert first.quote.platform_fee_amount == Decimal("0")
    assert first.quote.status == "confirmed"
    assert adapter.broadcast_calls == 0
    assert await quote_session.scalar(
        select(func.count(PaymentCheckClaim.id)).where(
            PaymentCheckClaim.payment_check_id == check.id
        )
    ) == 1
    ledger = FinancialLedgerService(quote_session)
    wallet_account = await ledger._get_account(
        account_type="customer_wallet",
        wallet_id=quote_data.wallet.id,
        network_id=quote_data.network.id,
        asset_token_id=quote_data.asset.id,
    )
    reserved_account = await ledger._get_account(
        account_type="customer_reserved",
        wallet_id=quote_data.wallet.id,
        network_id=quote_data.network.id,
        asset_token_id=quote_data.asset.id,
    )
    assert wallet_account is not None and reserved_account is not None
    assert await ledger._account_balance(wallet_account.id) == Decimal("0.099")
    assert await ledger._account_balance(reserved_account.id) == Decimal("0.001")
    pending = await list_withdrawals_pending_review(
        limit=50,
        offset=0,
        session=quote_session,
    )
    payment_check_item = next(
        item
        for item in pending["items"]
        if item["quote_id"] == str(first.quote.id)
    )
    assert payment_check_item["source"] == "payment_check"
    assert payment_check_item["payment_check"]["code"] == check.code
    assert (
        payment_check_item["payment_check"]["claimant_user_id"]
        == quote_data.recipient.id
    )
    assert payment_check_item["recipient_address"] == "0x" + "9" * 40


@pytest.mark.asyncio
async def test_payment_check_claim_rejection_releases_principal(
    allow_financial_execution: None,
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
) -> None:
    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    await fund_testnet_deposit_balance(
        quote_session,
        quote_data,
        settings=settings,
        amount=Decimal("0.1"),
    )
    adapter = LifecycleAdapter()
    check = await _create_claimable_check(
        quote_session,
        quote_data,
        amount=Decimal("0.02"),
    )
    check_service, adapters = _payment_check_service(
        quote_session,
        settings,
        adapter,
        FakePrices(),
    )
    submission = await check_service.claim_after_channel_ok(
        check=check,
        claimer=quote_data.recipient,
    )
    reviewed = ReviewedWithdrawalService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        FakePrices(),  # type: ignore[arg-type]
    )

    first = await reviewed.reject(
        quote_id=submission.quote.id,
        actor="stage28-admin",
        idempotency_key="payment-check-reject",
    )
    duplicate = await reviewed.reject(
        quote_id=submission.quote.id,
        actor="stage28-admin",
        idempotency_key="payment-check-reject",
    )

    assert first.id == duplicate.id
    assert first.review_status == "rejected"
    assert first.status == "failed"
    assert adapter.broadcast_calls == 0
    assert check.activations_used == 0
    claim = await quote_session.get(PaymentCheckClaim, submission.claim.id)
    assert claim is not None and claim.completed_at is None
    ledger = FinancialLedgerService(quote_session)
    wallet_account = await ledger._get_account(
        account_type="customer_wallet",
        wallet_id=quote_data.wallet.id,
        network_id=quote_data.network.id,
        asset_token_id=quote_data.asset.id,
    )
    reserved_account = await ledger._get_account(
        account_type="customer_reserved",
        wallet_id=quote_data.wallet.id,
        network_id=quote_data.network.id,
        asset_token_id=quote_data.asset.id,
    )
    assert wallet_account is not None and reserved_account is not None
    assert await ledger._account_balance(wallet_account.id) == Decimal("0.1")
    assert await ledger._account_balance(reserved_account.id) == Decimal("0")


@pytest.mark.asyncio
async def test_payment_check_claim_rejects_insufficient_posted_principal(
    allow_financial_execution: None,
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
) -> None:
    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    await fund_testnet_deposit_balance(
        quote_session,
        quote_data,
        settings=settings,
        amount=Decimal("0.01"),
    )
    check = await _create_claimable_check(
        quote_session,
        quote_data,
        amount=Decimal("0.02"),
    )
    service, _ = _payment_check_service(
        quote_session,
        settings,
        LifecycleAdapter(),
        FakePrices(),
    )
    existing_operation_ids = set(
        (
            await quote_session.scalars(
                select(FinancialOperation.id)
                .join(
                    TransferQuote,
                    TransferQuote.id == FinancialOperation.quote_id,
                )
                .where(TransferQuote.user_id == quote_data.user.id)
            )
        ).all()
    )

    with pytest.raises(
        FinancialLedgerConflict,
        match="Insufficient posted balance for withdrawal principal",
    ):
        await service.claim_after_channel_ok(
            check=check,
            claimer=quote_data.recipient,
        )

    assert await quote_session.scalar(
        select(func.count(PaymentCheckClaim.id)).where(
            PaymentCheckClaim.payment_check_id == check.id
        )
    ) == 0
    operation_ids = set(
        (
            await quote_session.scalars(
                select(FinancialOperation.id)
                .join(
                    TransferQuote,
                    TransferQuote.id == FinancialOperation.quote_id,
                )
                .where(TransferQuote.user_id == quote_data.user.id)
            )
        ).all()
    )
    assert operation_ids == existing_operation_ids


@pytest.mark.asyncio
async def test_payment_check_claim_settles_only_after_confirmed_execution(
    allow_financial_execution: None,
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    await fund_testnet_deposit_balance(
        quote_session,
        quote_data,
        settings=settings,
        amount=Decimal("0.1"),
    )
    adapter = LifecycleAdapter()
    check = await _create_claimable_check(
        quote_session,
        quote_data,
        amount=Decimal("0.02"),
    )
    check_service, adapters = _payment_check_service(
        quote_session,
        settings,
        adapter,
        FakePrices(),
    )
    submission = await check_service.claim_after_channel_ok(
        check=check,
        claimer=quote_data.recipient,
    )
    reviewed = ReviewedWithdrawalService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        FakePrices(),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        reviewed.transactions.wallets,
        "unlock_private_key",
        lambda _wallet: "test-only-signing-key",
    )

    transaction = await reviewed.approve(
        quote_id=submission.quote.id,
        actor="stage28-admin",
        idempotency_key="payment-check-approve",
    )
    assert adapter.broadcast_calls == 1
    assert check.activations_used == 0
    assert transaction.status == TxStatus.BROADCASTED
    claim = await quote_session.get(PaymentCheckClaim, submission.claim.id)
    assert claim is not None and claim.completed_at is None

    adapter.tx_info = TxInfo(
        tx_hash=transaction.tx_hash or "",
        status="success",
        block_number=123,
        confirmations=1,
        from_address=transaction.from_address,
        to_address=transaction.to_address,
        value_wei=20_000_000_000_000_000,
        network_fee=Decimal("0.004"),
    )
    watcher = WatcherService(
        settings,
        adapters,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
    )
    await watcher._update_pending(quote_session)
    await quote_session.commit()
    await quote_session.refresh(check)
    await quote_session.refresh(claim)

    assert check.activations_used == 1
    assert check.status == CheckStatus.CLAIMED
    assert claim.completed_at is not None
    assert check.claim_tx_id == transaction.id
    operation = await quote_session.scalar(
        select(FinancialOperation).where(
            FinancialOperation.quote_id == submission.quote.id
        )
    )
    assert operation is not None and operation.status == "succeeded"
    ledger = FinancialLedgerService(quote_session)
    reserved_account = await ledger._get_account(
        account_type="customer_reserved",
        wallet_id=quote_data.wallet.id,
        network_id=quote_data.network.id,
        asset_token_id=quote_data.asset.id,
    )
    clearing_account = await ledger._get_account(
        account_type="withdrawal_clearing",
        wallet_id=None,
        network_id=quote_data.network.id,
        asset_token_id=quote_data.asset.id,
    )
    assert reserved_account is not None and clearing_account is not None
    assert await ledger._account_balance(reserved_account.id) == Decimal("0")
    assert await ledger._account_balance(clearing_account.id) == Decimal("0.02")


@pytest.mark.asyncio
async def test_failed_payment_check_broadcast_releases_principal(
    allow_financial_execution: None,
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    await fund_testnet_deposit_balance(
        quote_session,
        quote_data,
        settings=settings,
        amount=Decimal("0.1"),
    )
    adapter = LifecycleAdapter()
    check = await _create_claimable_check(
        quote_session,
        quote_data,
        amount=Decimal("0.02"),
    )
    check_service, adapters = _payment_check_service(
        quote_session,
        settings,
        adapter,
        FakePrices(),
    )
    submission = await check_service.claim_after_channel_ok(
        check=check,
        claimer=quote_data.recipient,
    )
    reviewed = ReviewedWithdrawalService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        FakePrices(),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        reviewed.transactions.wallets,
        "unlock_private_key",
        lambda _wallet: "test-only-signing-key",
    )

    async def fail_before_signing(**_kwargs: object) -> BroadcastResult:
        raise ValueError("mock broadcast rejected before signing")

    monkeypatch.setattr(adapter, "send_transaction", fail_before_signing)
    with pytest.raises(
        ValueError,
        match="Transaction was not broadcast; create a new quote to retry",
    ):
        await reviewed.approve(
            quote_id=submission.quote.id,
            actor="stage28-admin",
            idempotency_key="payment-check-failed-approval",
        )

    operation = await quote_session.scalar(
        select(FinancialOperation).where(
            FinancialOperation.quote_id == submission.quote.id
        )
    )
    assert operation is not None and operation.status == "failed"
    assert check.activations_used == 0
    ledger = FinancialLedgerService(quote_session)
    wallet_account = await ledger._get_account(
        account_type="customer_wallet",
        wallet_id=quote_data.wallet.id,
        network_id=quote_data.network.id,
        asset_token_id=quote_data.asset.id,
    )
    reserved_account = await ledger._get_account(
        account_type="customer_reserved",
        wallet_id=quote_data.wallet.id,
        network_id=quote_data.network.id,
        asset_token_id=quote_data.asset.id,
    )
    assert wallet_account is not None and reserved_account is not None
    assert await ledger._account_balance(wallet_account.id) == Decimal("0.1")
    assert await ledger._account_balance(reserved_account.id) == Decimal("0")


@pytest.mark.asyncio
async def test_payment_check_uncertain_broadcast_keeps_reservation_and_retry_does_not_broadcast(
    allow_financial_execution: None,
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    await fund_testnet_deposit_balance(
        quote_session,
        quote_data,
        settings=settings,
        amount=Decimal("0.1"),
    )
    adapter = LifecycleAdapter()
    adapter.fail_after_signing = True
    check = await _create_claimable_check(
        quote_session,
        quote_data,
        amount=Decimal("0.02"),
    )
    check_service, adapters = _payment_check_service(
        quote_session,
        settings,
        adapter,
        FakePrices(),
    )
    submission = await check_service.claim_after_channel_ok(
        check=check,
        claimer=quote_data.recipient,
    )
    reviewed = ReviewedWithdrawalService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        FakePrices(),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        reviewed.transactions.wallets,
        "unlock_private_key",
        lambda _wallet: "test-only-signing-key",
    )

    first = await reviewed.approve(
        quote_id=submission.quote.id,
        actor="stage28-admin",
        idempotency_key="payment-check-uncertain-approval",
    )
    retry = await reviewed.approve(
        quote_id=submission.quote.id,
        actor="stage28-admin",
        idempotency_key="payment-check-uncertain-approval",
    )

    assert first.id == retry.id
    assert adapter.broadcast_calls == 1
    operation = await quote_session.scalar(
        select(FinancialOperation).where(
            FinancialOperation.quote_id == submission.quote.id
        )
    )
    assert operation is not None and operation.status == "uncertain"
    assert check.activations_used == 0
    claim = await quote_session.get(PaymentCheckClaim, submission.claim.id)
    assert claim is not None and claim.completed_at is None
    ledger = FinancialLedgerService(quote_session)
    wallet_account = await ledger._get_account(
        account_type="customer_wallet",
        wallet_id=quote_data.wallet.id,
        network_id=quote_data.network.id,
        asset_token_id=quote_data.asset.id,
    )
    reserved_account = await ledger._get_account(
        account_type="customer_reserved",
        wallet_id=quote_data.wallet.id,
        network_id=quote_data.network.id,
        asset_token_id=quote_data.asset.id,
    )
    assert wallet_account is not None and reserved_account is not None
    assert await ledger._account_balance(wallet_account.id) == Decimal("0.08")
    assert await ledger._account_balance(reserved_account.id) == Decimal("0.02")


@pytest.mark.asyncio
async def test_process_restart_marks_signed_missing_withdrawal_uncertain_without_release(
    allow_financial_execution: None,
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    await fund_testnet_deposit_balance(
        quote_session,
        quote_data,
        settings=settings,
        amount=Decimal("0.1"),
    )
    adapter = LifecycleAdapter()
    check = await _create_claimable_check(
        quote_session,
        quote_data,
        amount=Decimal("0.02"),
    )
    check_service, adapters = _payment_check_service(
        quote_session,
        settings,
        adapter,
        FakePrices(),
    )
    submission = await check_service.claim_after_channel_ok(
        check=check,
        claimer=quote_data.recipient,
    )
    reviewed = ReviewedWithdrawalService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        FakePrices(),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        reviewed.transactions.wallets,
        "unlock_private_key",
        lambda _wallet: "test-only-signing-key",
    )

    async def interrupt_after_signing(
        *,
        on_signed: Callable[[str, int | None], Awaitable[None]] | None = None,
        **_kwargs: object,
    ) -> BroadcastResult:
        adapter.broadcast_calls += 1
        assert on_signed is not None
        await on_signed(adapter.tx_hash, None)
        raise SystemExit("simulated process termination after signing")

    monkeypatch.setattr(adapter, "send_transaction", interrupt_after_signing)
    with pytest.raises(SystemExit, match="simulated process termination"):
        await reviewed.approve(
            quote_id=submission.quote.id,
            actor="stage28-admin",
            idempotency_key="payment-check-process-interruption",
        )

    tx_id = await quote_session.scalar(
        select(Transaction.id).where(
            Transaction.transfer_quote_id == submission.quote.id
        )
    )
    assert tx_id is not None
    await quote_session.execute(
        update(Transaction)
        .where(Transaction.id == tx_id)
        .values(created_at=datetime.now(UTC) - timedelta(minutes=6))
    )
    await quote_session.commit()

    sessions = async_sessionmaker(
        quote_session.bind,
        expire_on_commit=False,
        class_=AsyncSession,
    )
    async with sessions() as restarted_session:
        restarted_review = ReviewedWithdrawalService(
            restarted_session,
            settings,
            adapters,  # type: ignore[arg-type]
            FakePrices(),  # type: ignore[arg-type]
        )
        monkeypatch.setattr(
            restarted_review.transactions.wallets,
            "unlock_private_key",
            lambda _wallet: "test-only-signing-key",
        )
        watcher = WatcherService(
            settings,
            adapters,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
        )
        await watcher._update_pending(restarted_session)
        await restarted_session.commit()

        operation = await restarted_session.scalar(
            select(FinancialOperation).where(
                FinancialOperation.quote_id == submission.quote.id
            )
        )
        transaction = await restarted_session.get(Transaction, tx_id)
        assert operation is not None and operation.status == "uncertain"
        assert transaction is not None and transaction.status == TxStatus.PENDING
        assert transaction.error_message == (
            "Broadcast status could not be verified; do not resubmit"
        )
        audit_event = await restarted_session.scalar(
            select(AuditLog).where(
                AuditLog.action == "withdrawal_reconciliation_uncertain",
                AuditLog.details == f"tx_id={tx_id}",
            )
        )
        assert audit_event is not None
        await restarted_session.execute(
            update(Transaction)
            .where(Transaction.id == tx_id)
            .values(idempotency_key=f"legacy-withdrawal-{uuid4()}")
        )
        await restarted_session.commit()

        retried = await restarted_review.approve(
            quote_id=submission.quote.id,
            actor="stage28-admin",
            idempotency_key="payment-check-process-interruption",
        )
        assert retried.id == tx_id
        assert adapter.broadcast_calls == 1
        ledger = FinancialLedgerService(restarted_session)
        wallet_account = await ledger._get_account(
            account_type="customer_wallet",
            wallet_id=quote_data.wallet.id,
            network_id=quote_data.network.id,
            asset_token_id=quote_data.asset.id,
        )
        reserved_account = await ledger._get_account(
            account_type="customer_reserved",
            wallet_id=quote_data.wallet.id,
            network_id=quote_data.network.id,
            asset_token_id=quote_data.asset.id,
        )
        assert wallet_account is not None and reserved_account is not None
        assert await ledger._account_balance(wallet_account.id) == Decimal("0.08")
        assert await ledger._account_balance(reserved_account.id) == Decimal("0.02")


@pytest.mark.asyncio
async def test_broadcast_rejects_approved_operation_without_ledger_reservation(
    allow_financial_execution: None,
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
) -> None:
    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    adapter = LifecycleAdapter()
    check = await _create_claimable_check(
        quote_session,
        quote_data,
        amount=Decimal("0.02"),
    )
    check_service, adapters = _payment_check_service(
        quote_session,
        settings,
        adapter,
        FakePrices(),
    )
    creator = await quote_session.get(User, check.creator_user_id)
    creator_wallet = await quote_session.get(Wallet, check.creator_wallet_id)
    network = await quote_session.get(SupportedNetwork, check.network_id)
    token = await quote_session.get(SupportedToken, check.token_id)
    assert creator is not None and creator_wallet is not None
    assert network is not None and token is not None
    quote = await TransferQuoteService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        FakePrices(),  # type: ignore[arg-type]
    ).create_payment_check_quote(
        user=creator,
        wallet_id=creator_wallet.id,
        network_key=network.key,
        symbol=token.symbol,
        amount=Decimal(str(check.amount)),
        recipient_address="0x" + "9" * 40,
        idempotency_key="check-without-reservation",
    )
    quote.status = "confirmed"
    quote.confirmed_at = datetime.now(UTC)
    await quote_session.flush()
    operation = FinancialOperation(
        quote_id=quote.id,
        operation_type="withdrawal",
        idempotency_key="operation-without-reservation",
        status="reserved",
        review_status="approved",
    )
    quote_session.add(operation)
    await quote_session.flush()
    quote_session.add(
        WithdrawalReviewDecision(
            operation_id=operation.id,
            action="approved",
            actor="stage28-admin",
            idempotency_key="approval-without-reservation",
        )
    )
    await quote_session.commit()

    service = TransactionService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        FakePrices(),  # type: ignore[arg-type]
    )
    with pytest.raises(
        ValueError,
        match="valid principal and fee ledger reservation is required",
    ):
        await service.create_and_broadcast(
            user_id=creator.id,
            wallet=creator_wallet,
            network_key=network.key,
            symbol=token.symbol,
            to_address="0x" + "9" * 40,
            amount=Decimal(str(check.amount)),
            idempotency_key=f"reviewed-withdrawal:{quote.id}",
            transfer_quote_id=quote.id,
            financial_operation_id=operation.id,
        )

    assert adapter.broadcast_calls == 0
    assert await quote_session.scalar(
        select(Transaction.id).where(
            Transaction.transfer_quote_id == quote.id
        )
    ) is None


@pytest.mark.asyncio
async def test_broadcast_rejects_missing_withdrawal_fee_reservation(
    allow_financial_execution: None,
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    await fund_testnet_deposit_balance(
        quote_session,
        quote_data,
        settings=settings,
        amount=Decimal("0.1"),
    )
    adapter = LifecycleAdapter()
    adapters = SimpleNamespace(get=lambda *args, **kwargs: adapter)
    prices = FakePrices()
    quote = await TransferQuoteService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        prices,  # type: ignore[arg-type]
    ).create_quote(
        user=quote_data.user,
        wallet_id=quote_data.wallet.id,
        operation_type="withdrawal",
        network_key=quote_data.network.key,
        symbol=quote_data.asset.symbol,
        amount=Decimal("0.02"),
        recipient_address="0x" + "9" * 40,
        idempotency_key=f"missing-fee-reservation-{uuid4()}",
    )
    assert quote.platform_fee_amount > 0
    service = ReviewedWithdrawalService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        prices,  # type: ignore[arg-type]
    )
    operation, confirmed_quote = await service.request_review(
        quote_id=quote.id,
        user_id=quote_data.user.id,
        idempotency_key=f"missing-fee-review-{uuid4()}",
    )
    await service._record_decision(
        quote_id=quote.id,
        action="approved",
        actor="stage28-admin",
        idempotency_key=f"missing-fee-approval-{uuid4()}",
        reason=None,
    )

    original_get_journal = FinancialLedgerService._get_journal

    async def omit_fee_reservation(
        ledger: FinancialLedgerService,
        operation_id: UUID,
        journal_type: str,
    ) -> FinancialJournal | None:
        if journal_type == "reservation":
            return None
        return await original_get_journal(ledger, operation_id, journal_type)

    monkeypatch.setattr(
        FinancialLedgerService,
        "_get_journal",
        omit_fee_reservation,
    )
    with pytest.raises(
        ValueError,
        match="valid principal and fee ledger reservation is required",
    ):
        await service.transactions.create_and_broadcast(
            user_id=quote_data.user.id,
            wallet=quote_data.wallet,
            network_key=quote_data.network.key,
            symbol=quote_data.asset.symbol,
            to_address=confirmed_quote.recipient_address or "",
            amount=Decimal(str(confirmed_quote.amount)),
            idempotency_key=f"reviewed-withdrawal:{confirmed_quote.id}",
            transfer_quote_id=confirmed_quote.id,
            financial_operation_id=operation.id,
        )

    assert adapter.broadcast_calls == 0


@pytest.mark.asyncio
async def test_expired_payment_check_claim_releases_pending_reservation(
    allow_financial_execution: None,
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
) -> None:
    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    await fund_testnet_deposit_balance(
        quote_session,
        quote_data,
        settings=settings,
        amount=Decimal("0.1"),
    )
    adapter = LifecycleAdapter()
    check = await _create_claimable_check(
        quote_session,
        quote_data,
        amount=Decimal("0.02"),
    )
    check_service, _ = _payment_check_service(
        quote_session,
        settings,
        adapter,
        FakePrices(),
    )
    submission = await check_service.claim_after_channel_ok(
        check=check,
        claimer=quote_data.recipient,
    )
    check.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await quote_session.commit()

    expired_count = await check_service.expire_due()

    assert expired_count == 1
    await quote_session.refresh(check)
    claim = await quote_session.get(PaymentCheckClaim, submission.claim.id)
    operation = await quote_session.scalar(
        select(FinancialOperation).where(
            FinancialOperation.quote_id == submission.quote.id
        )
    )
    assert check.status == CheckStatus.EXPIRED
    assert claim is not None and claim.terminal_reason == "expired"
    assert operation is not None
    assert operation.review_status == "rejected"
    assert operation.status == "failed"


@pytest.mark.asyncio
async def test_concurrent_payment_check_claims_do_not_exceed_activation_capacity(
    allow_financial_execution: None,
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
) -> None:
    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    await fund_testnet_deposit_balance(
        quote_session,
        quote_data,
        settings=settings,
        amount=Decimal("0.1"),
    )
    other_user = User(
        telegram_id=30_000_000_000 + int(uuid4().hex[:8], 16),
        username=f"other_{uuid4().hex[:8]}",
        language="en",
        status=UserStatus.ACTIVE,
    )
    other_wallet = Wallet(
        user=other_user,
        mode=WalletMode.CUSTODIAL,
        label=f"other-{uuid4().hex[:8]}",
        status="active",
        wallet_type="custodial",
        is_selected=True,
        is_active=True,
        network_id=quote_data.network.id,
        asset_token_id=quote_data.asset.id,
    )
    quote_session.add_all([other_user, other_wallet])
    await quote_session.flush()
    quote_session.add(
        WalletAddress(
            wallet_id=other_wallet.id,
            network_id=quote_data.network.id,
            address="0x" + "8" * 40,
            last_scanned_block=0,
        )
    )
    check = await _create_claimable_check(
        quote_session,
        quote_data,
        amount=Decimal("0.02"),
        max_activations=1,
    )
    check_id = check.id
    first_user_id = quote_data.recipient.id
    other_user_id = other_user.id
    await quote_session.commit()

    sessions = async_sessionmaker(
        quote_session.bind,
        expire_on_commit=False,
        class_=AsyncSession,
    )
    adapter = LifecycleAdapter()

    async def submit_claim(user_id: int) -> object:
        async with sessions() as session:
            user = await session.get(User, user_id)
            locked_check = await session.get(PaymentCheck, check_id)
            assert user is not None and locked_check is not None
            service, _ = _payment_check_service(
                session,
                settings,
                adapter,
                FakePrices(),
            )
            try:
                return await service.claim_after_channel_ok(
                    check=locked_check,
                    claimer=user,
                )
            except ValueError as exc:
                return exc

    results = await asyncio.gather(
        submit_claim(first_user_id),
        submit_claim(other_user_id),
    )
    submissions = [item for item in results if not isinstance(item, ValueError)]
    errors = [item for item in results if isinstance(item, ValueError)]

    assert len(submissions) == 1
    assert len(errors) == 1
    assert "активации" in str(errors[0]).lower()
    claims = list(
        await quote_session.scalars(
            select(PaymentCheckClaim).where(
                PaymentCheckClaim.payment_check_id == check_id
            )
        )
    )
    assert len(claims) == 1
    assert adapter.broadcast_calls == 0


@pytest.mark.asyncio
async def test_bsc_withdrawal_with_18_decimal_usdt_fee_token_is_not_confirmable(
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = await build_reviewed_route_data(
        quote_session,
        quote_data,
        "bsc",
        fee_token_decimals=18,
    )
    assert data.usdt.decimals == 18
    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    adapter = LifecycleAdapter(native_symbol="BNB")
    quote_id, message, _state, _adapters = await create_telegram_reviewed_quote(
        quote_session,
        data,
        settings,
        adapter,
        monkeypatch,
        Decimal("0.1"),
    )
    keyboard = message.answer.await_args.kwargs["reply_markup"]
    callbacks = [
        button.callback_data
        for row in keyboard.inline_keyboard
        for button in row
        if button.callback_data
    ]
    assert f"quote:confirm-reviewed:{quote_id}" not in callbacks
    assert adapter.broadcast_calls == 0

    callback = SimpleNamespace(
        data=f"quote:confirm-reviewed:{quote_id}",
        from_user=SimpleNamespace(id=data.user.telegram_id),
        answer=AsyncMock(),
    )
    await send.confirm_reviewed_withdrawal(callback, quote_session, settings)

    transaction = await quote_session.scalar(
        select(Transaction).where(Transaction.transfer_quote_id == quote_id)
    )
    assert transaction is None
    assert callback.answer.await_args.kwargs["show_alert"] is True
    assert adapter.broadcast_calls == 0


@pytest.mark.asyncio
async def test_telegram_reviewed_withdrawal_keeps_runtime_gate_closed(
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import financial_execution

    data = await build_reviewed_route_data(quote_session, quote_data, "ethereum")
    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    adapter = LifecycleAdapter()
    quote_id, _message, _state, _adapters = await create_telegram_reviewed_quote(
        quote_session,
        data,
        settings,
        adapter,
        monkeypatch,
        Decimal("0.02"),
    )
    monkeypatch.setattr(send, "_safe_edit", AsyncMock())
    callback = SimpleNamespace(
        data=f"quote:confirm-reviewed:{quote_id}",
        from_user=SimpleNamespace(id=data.user.telegram_id),
        answer=AsyncMock(),
    )
    starting_balance = await FinancialLedgerService(
        quote_session
    ).wallet_account_balances(data.wallet.id)

    assert financial_execution.FINANCIAL_EXECUTION_ENABLED is False
    await send.confirm_reviewed_withdrawal(
        callback,
        quote_session,
        settings,
        await _pin_verified_state(quote_session, data.user, quote_id),
    )

    assert callback.answer.await_args.kwargs["show_alert"] is True
    assert "Средства не зарезервированы" in callback.answer.await_args.args[0]
    assert adapter.broadcast_calls == 0
    assert (
        await quote_session.scalar(
            select(FinancialOperation).where(
                FinancialOperation.quote_id == quote_id
            )
        )
        is None
    )
    assert (
        await quote_session.scalar(
            select(Transaction).where(Transaction.transfer_quote_id == quote_id)
        )
        is None
    )
    assert await FinancialLedgerService(
        quote_session
    ).wallet_account_balances(data.wallet.id) == starting_balance


@pytest.mark.asyncio
async def test_telegram_reviewed_withdrawal_rejects_foreign_and_expired_quotes(
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = await build_reviewed_route_data(quote_session, quote_data, "ethereum")
    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    import app.services.transfer_quote_service as quote_module

    monkeypatch.setattr(quote_module, "QUOTE_TTL_SECONDS", 1)
    adapter = LifecycleAdapter()
    quote_id, _message, _state, _adapters = await create_telegram_reviewed_quote(
        quote_session,
        data,
        settings,
        adapter,
        monkeypatch,
        Decimal("0.02"),
    )
    monkeypatch.setattr(send, "_safe_edit", AsyncMock())

    foreign_callback = SimpleNamespace(
        data=f"quote:confirm-reviewed:{quote_id}",
        from_user=SimpleNamespace(id=data.recipient.telegram_id),
        answer=AsyncMock(),
    )
    await send.confirm_reviewed_withdrawal(
        foreign_callback,
        quote_session,
        settings,
    )
    assert "не найдена" in foreign_callback.answer.await_args.args[0]
    assert adapter.broadcast_calls == 0

    await asyncio.sleep(1.05)
    expired_callback = SimpleNamespace(
        data=f"quote:confirm-reviewed:{quote_id}",
        from_user=SimpleNamespace(id=data.user.telegram_id),
        answer=AsyncMock(),
    )
    await send.confirm_reviewed_withdrawal(
        expired_callback,
        quote_session,
        settings,
    )
    assert "недоступна" in expired_callback.answer.await_args.args[0]
    assert adapter.broadcast_calls == 0
    assert (
        await quote_session.scalar(
            select(FinancialOperation).where(
                FinancialOperation.quote_id == quote_id
            )
        )
        is None
    )


@pytest.mark.asyncio
async def test_telegram_reviewed_withdrawal_rejects_insufficient_usdt_fee_balance(
    allow_financial_execution: None,
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import financial_execution

    data = await build_reviewed_route_data(quote_session, quote_data, "ethereum")
    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    await fund_testnet_deposit_balance(
        quote_session,
        data,
        settings=settings,
        amount=Decimal("0.1"),
    )
    adapter = LifecycleAdapter()
    quote_id, _message, _state, _adapters = await create_telegram_reviewed_quote(
        quote_session,
        data,
        settings,
        adapter,
        monkeypatch,
        Decimal("0.02"),
    )
    monkeypatch.setattr(
        financial_execution,
        "assert_financial_execution_allowed",
        lambda _operation: None,
    )
    internal_service, _ = build_service(quote_session, data)
    internal_quote = await internal_service.create_quote(
        user=data.user,
        wallet_id=data.wallet.id,
        operation_type="ledger_transfer",
        network_key=data.network.key,
        symbol="USDT",
        amount=Decimal("70"),
        recipient_username=data.recipient.username,
        idempotency_key=f"test-fee-balance-race:{uuid4().hex}",
    )
    assert internal_quote.idempotency_key is not None
    await FinancialLedgerService(quote_session).execute_internal_transfer(
        quote_id=internal_quote.id,
        user_id=data.user.id,
        idempotency_key=internal_quote.idempotency_key,
        expected_is_testnet=True,
    )
    callback = SimpleNamespace(
        data=f"quote:confirm-reviewed:{quote_id}",
        from_user=SimpleNamespace(id=data.user.telegram_id),
        answer=AsyncMock(),
    )
    available = await FinancialLedgerService(
        quote_session
    ).wallet_account_balances(data.wallet.id)
    assert (data.network.key, "USDT", Decimal("10")) in available

    await send.confirm_reviewed_withdrawal(
        callback,
        quote_session,
        settings,
        await _pin_verified_state(quote_session, data.user, quote_id),
    )

    assert "Insufficient posted USDT balance" in callback.answer.await_args.args[0]
    assert adapter.broadcast_calls == 0
    assert (
        await quote_session.scalar(
            select(FinancialOperation).where(
                FinancialOperation.quote_id == quote_id
            )
        )
        is None
    )


@pytest.mark.asyncio
async def test_admin_approval_releases_reservation_when_signing_fails(
    allow_financial_execution: None,
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import financial_execution

    data = await build_reviewed_route_data(quote_session, quote_data, "ethereum")
    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    await fund_testnet_deposit_balance(
        quote_session,
        data,
        settings=settings,
        amount=Decimal("0.1"),
    )
    adapter = LifecycleAdapter()
    quote_id, _message, _state, adapters = await create_telegram_reviewed_quote(
        quote_session,
        data,
        settings,
        adapter,
        monkeypatch,
        Decimal("0.02"),
    )
    monkeypatch.setattr(
        financial_execution,
        "assert_financial_execution_allowed",
        lambda _operation: None,
    )
    monkeypatch.setattr(
        WalletService,
        "unlock_private_key",
        lambda _self, _wallet: (_ for _ in ()).throw(
            ValueError("isolated signing failure")
        ),
    )
    monkeypatch.setattr(send, "_safe_edit", AsyncMock())
    callback = SimpleNamespace(
        data=f"quote:confirm-reviewed:{quote_id}",
        from_user=SimpleNamespace(id=data.user.telegram_id),
        answer=AsyncMock(),
    )

    await send.confirm_reviewed_withdrawal(
        callback,
        quote_session,
        settings,
        await _pin_verified_state(quote_session, data.user, quote_id),
    )

    pending_operation = await quote_session.scalar(
        select(FinancialOperation).where(FinancialOperation.quote_id == quote_id)
    )
    assert pending_operation is not None
    assert pending_operation.review_status == "pending_review"
    assert adapter.broadcast_calls == 0

    with pytest.raises(ValueError, match="Transaction was not broadcast"):
        await ReviewedWithdrawalService(
            quote_session,
            settings,
            adapters,  # type: ignore[arg-type]
            FakePrices(),  # type: ignore[arg-type]
        ).approve(
            quote_id=quote_id,
            actor="stage30-admin",
            idempotency_key=f"admin-signing-failure-{quote_id}",
        )

    transaction = await quote_session.scalar(
        select(Transaction).where(Transaction.transfer_quote_id == quote_id)
    )
    operation = await quote_session.scalar(
        select(FinancialOperation).where(FinancialOperation.quote_id == quote_id)
    )
    assert transaction is not None and transaction.status == TxStatus.FAILED
    assert operation is not None
    assert operation.status == "failed"
    assert operation.review_status == "approved"
    assessment = await quote_session.scalar(
        select(FeeAssessment).where(FeeAssessment.operation_id == operation.id)
    )
    assert transaction.tx_hash is None
    assert assessment is not None and assessment.status == "released"
    assert adapter.broadcast_calls == 0
    assert "ОЖИДАЕТ ПРОВЕРКИ" in send._safe_edit.await_args.args[1]
    assert "передана администратору" in callback.answer.await_args.args[0]
    balances = await FinancialLedgerService(
        quote_session
    ).wallet_account_balances(data.wallet.id)
    assert (data.network.key, "USDT", Decimal("100")) in balances
    assert (data.network.key, data.asset.symbol, Decimal("0.1")) in balances


@pytest.mark.asyncio
async def test_telegram_reviewed_withdrawal_timeout_keeps_hash_and_never_rebroadcasts(
    allow_financial_execution: None,
    quote_session: AsyncSession,
    quote_data: QuoteFixtureData,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import financial_execution

    data = await build_reviewed_route_data(quote_session, quote_data, "ethereum")
    settings = get_settings().model_copy(
        update={"custodial_enabled": True, "network_mode": "testnet"}
    )
    await fund_testnet_deposit_balance(
        quote_session,
        data,
        settings=settings,
        amount=Decimal("0.1"),
    )
    tx_hash = f"offline-timeout-{uuid4().hex}"
    adapter = LifecycleAdapter(tx_hash=tx_hash)
    adapter.fail_after_signing = True
    quote_id, _message, _state, adapters = await create_telegram_reviewed_quote(
        quote_session,
        data,
        settings,
        adapter,
        monkeypatch,
        Decimal("0.02"),
    )
    monkeypatch.setattr(
        financial_execution,
        "assert_financial_execution_allowed",
        lambda _operation: None,
    )
    monkeypatch.setattr(
        WalletService,
        "unlock_private_key",
        lambda _self, _wallet: "offline-test-only-key",
    )
    monkeypatch.setattr(send, "_safe_edit", AsyncMock())
    callback = SimpleNamespace(
        data=f"quote:confirm-reviewed:{quote_id}",
        from_user=SimpleNamespace(id=data.user.telegram_id),
        answer=AsyncMock(),
    )

    pin_state = await _pin_verified_state(quote_session, data.user, quote_id)
    await send.confirm_reviewed_withdrawal(
        callback,
        quote_session,
        settings,
        pin_state,
    )

    operation = await quote_session.scalar(
        select(FinancialOperation).where(FinancialOperation.quote_id == quote_id)
    )
    assert operation is not None
    assert operation.review_status == "pending_review"
    assert operation.status == "reserved"
    assert adapter.broadcast_calls == 0
    assert "ОЖИДАЕТ ПРОВЕРКИ" in send._safe_edit.await_args.args[1]

    transaction = await ReviewedWithdrawalService(
        quote_session,
        settings,
        adapters,  # type: ignore[arg-type]
        FakePrices(),  # type: ignore[arg-type]
    ).approve(
        quote_id=quote_id,
        actor="stage30-admin",
        idempotency_key=f"admin-timeout-approval-{quote_id}",
    )
    operation = await quote_session.scalar(
        select(FinancialOperation).where(FinancialOperation.quote_id == quote_id)
    )
    assert transaction.tx_hash == tx_hash
    assert transaction.status == TxStatus.PENDING
    assert operation is not None and operation.status == "uncertain"
    assert operation.review_status == "approved"
    assert adapter.broadcast_calls == 1

    await send.confirm_reviewed_withdrawal(
        callback,
        quote_session,
        settings,
        pin_state,
    )
    assert adapter.broadcast_calls == 1
    assert transaction.tx_hash == tx_hash
    assert "ТРЕБУЕТ СВЕРКИ" in send._safe_edit.await_args.args[1]

    transaction = await quote_session.scalar(
        select(Transaction).where(Transaction.transfer_quote_id == quote_id)
    )
    assert transaction is not None
    assert transaction.tx_hash == tx_hash

    adapter.fail_after_signing = False
    adapter.tx_info = TxInfo(
        tx_hash=tx_hash,
        status="success",
        block_number=124,
        confirmations=1,
        from_address=transaction.from_address,
        to_address=transaction.to_address,
        value_wei=1,
        network_fee=Decimal("0.004"),
    )
    watcher = WatcherService(settings, adapters, None)  # type: ignore[arg-type]
    await watcher._update_pending(quote_session)
    await quote_session.commit()
    await quote_session.refresh(transaction)
    assert transaction.status == TxStatus.CONFIRMED
