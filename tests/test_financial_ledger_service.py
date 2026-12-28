from __future__ import annotations

import asyncio
import hashlib
import os
import subprocess
import sys
from collections.abc import AsyncGenerator, Generator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, tzinfo
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import case, func, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from tronpy.keys import to_base58check_address

from app.blockchain.adapters.evm import EvmAdapter
from app.blockchain.adapters.solana import SolanaAdapter
from app.blockchain.adapters.tron import TronAdapter
from app.blockchain.adapters.tron_mainnet_readonly import (
    TronMainnetProviderPair,
    TronMainnetReadOnlyProvider,
)
from app.blockchain.adapters.tron_treasury_liquidity import (
    TronTreasuryLiquidityEvidence,
)
from app.core import financial_execution
from app.core.config import get_settings
from app.core.treasury_infrastructure import approved_infrastructure_matches
from app.core.tron_mainnet import TRON_MAINNET_USDT_CONTRACT
from app.database.enums import AssetKind, UserStatus, WalletMode
from app.database.models import (
    BingxPayoutDestinationApproval,
    BingxPayoutDestinationApprovalEvent,
    BingxPayoutDestinationAuditEvent,
    BingxPayoutDestinationVersion,
    FeeAssessment,
    FeePayout,
    FeePayoutAuditEvent,
    FeePayoutOutbox,
    EthereumWithdrawalExecution,
    FinancialAccount,
    FinancialJournal,
    FinancialOperation,
    FinancialPosting,
    LedgerEntry,
    SupportedNetwork,
    SupportedToken,
    TransferQuote,
    TreasuryAccount,
    TreasuryApprovalPolicy,
    TreasuryCrossNetworkClearing,
    TreasuryCrossNetworkClearingEvent,
    TreasuryDestinationAllowlist,
    TreasuryLiquidityEvent,
    TreasuryLiquidityPosition,
    TreasuryLiquidityReservation,
    TreasurySettlement,
    TreasurySettlementIntent,
    TreasurySettlementItem,
    TreasuryTronPayoutExecution,
    TreasuryTrxFeeReservation,
    TreasuryWorkerStatus,
    User,
    Wallet,
)
from app.services.bingx_destination_approval import (
    BingxDestinationApprovalError,
    BingxDestinationApprovalService,
)
from app.services.fee_payout_creation import FeePayoutCreationWorker
from app.services.financial_ledger_service import (
    FeePayoutDestinationUnavailable,
    FinancialLedgerConflict,
    FinancialLedgerService,
    InternalTransferResult,
)
from app.services.transfer_quote_service import (
    POLICY_VERSION,
    TransferQuoteService,
)
from app.services.treasury_chain_reconciliation import (
    TREASURY_CHAIN_RECONCILIATION_WORKER,
    TreasuryChainReconciliationWorker,
)
from app.services.treasury_liquidity import (
    TreasuryLiquidityError,
    TreasuryLiquidityService,
)
from app.services.treasury_outbox_worker import TreasuryOutboxRecoveryWorker
from app.services.tron_treasury_payout import (
    TreasuryTronPayoutError,
    TreasuryTronPayoutLifecycleService,
)
from app.services.trusted_fee_payout_loader import (
    TrustedFeePayoutLoader,
    TrustedPayoutLoadError,
)


@pytest.fixture
async def ledger_sessions() -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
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
        version = await connection.scalar(text("SELECT version_num FROM alembic_version"))
        if version != "0080_ledger_status_nonce_lock":
            pytest.fail(
                "Expected schema 0080_ledger_status_nonce_lock, "
                f"found {version!r}"
            )
    sessions = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with sessions() as session:
        await session.execute(text("TRUNCATE TABLE users CASCADE"))
        await session.commit()
    yield sessions
    await engine.dispose()


@pytest.fixture(autouse=True)
def fail_closed_broadcasters(
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[None, None, None]:
    calls: list[str] = []

    async def blocked(self: object, *args: object, **kwargs: object) -> None:
        del args, kwargs
        calls.append(type(self).__name__)
        raise AssertionError("Ledger accounting must never invoke a broadcaster")

    for adapter_type in (EvmAdapter, SolanaAdapter, TronAdapter):
        monkeypatch.setattr(adapter_type, "send_transaction", blocked)
    yield
    assert calls == []


@pytest.fixture(autouse=True)
def configured_destination_admins(
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[None, None, None]:
    from app.core.config import get_settings

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:isolated-test-token")
    monkeypatch.setenv("ADMIN_IDS", "91001,91002")
    monkeypatch.setenv("TRON_WITHDRAWAL_MAX_FEE_SUN", "5000000")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@dataclass(frozen=True)
class LedgerFixture:
    wallet_id: int
    network_id: int
    usdt_id: int
    operation_id: UUID


@dataclass(frozen=True)
class InternalTransferFixture:
    quote_id: UUID
    user_id: int
    recipient_user_id: int
    wallet_id: int
    recipient_wallet_id: int
    network_id: int
    usdt_id: int
    idempotency_key: str


@dataclass(frozen=True)
class DeterministicTronLiquidityProvider:
    treasury_address: str
    usdt_balance_base_units: int
    trx_balance_sun: int
    block_number: int
    network_key: str = "tron_mainnet"
    contract_address: str = TRON_MAINNET_USDT_CONTRACT
    token_decimals: int = 6
    primary_provider_id: str = "test-primary"
    secondary_provider_id: str = "test-secondary"

    async def observe(
        self,
        *,
        treasury_address: str,
    ) -> TronTreasuryLiquidityEvidence:
        if treasury_address != self.treasury_address:
            raise AssertionError("Provider was asked for a different Treasury address")
        block_id = hashlib.sha256(
            f"liquidity-block:{self.block_number}".encode()
        ).hexdigest()
        return TronTreasuryLiquidityEvidence(
            network_key=self.network_key,
            treasury_address=self.treasury_address,
            contract_address=self.contract_address,
            token_decimals=self.token_decimals,
            usdt_balance_base_units=self.usdt_balance_base_units,
            trx_balance_sun=self.trx_balance_sun,
            solidified_block_number=self.block_number,
            solidified_block_id=block_id,
            observed_at=datetime.now(UTC),
            primary_provider_id=self.primary_provider_id,
            secondary_provider_id=self.secondary_provider_id,
        )


@dataclass(frozen=True)
class FixedTronLiquidityProvider:
    evidence: TronTreasuryLiquidityEvidence

    async def observe(
        self,
        *,
        treasury_address: str,
    ) -> TronTreasuryLiquidityEvidence:
        del treasury_address
        return self.evidence


async def _create_context(session: AsyncSession) -> tuple[Wallet, SupportedNetwork, SupportedToken]:
    suffix = uuid4().hex[:12]
    user = User(
        telegram_id=30_000_000_000 + int(suffix, 16),
        username=f"ledger_{suffix}",
        language="en",
        status=UserStatus.ACTIVE,
    )
    network = SupportedNetwork(
        key=f"ledger_{suffix}",
        name="Ledger isolated test network",
        network_family="evm",
        chain_id=100_000_000 + int(suffix[:6], 16),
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
        contract_address="0x" + suffix * 3 + suffix[:4],
        decimals=6,
        coingecko_id="tether",
        is_active=True,
    )
    wallet = Wallet(
        user=user,
        mode=WalletMode.CUSTODIAL,
        label=f"ledger-{suffix}",
        status="active",
        wallet_type="custodial",
        is_selected=True,
        is_active=True,
    )
    session.add_all([user, network, native, usdt, wallet])
    await session.flush()
    return wallet, network, usdt


async def _seed_internal_transfer(
    sessions: async_sessionmaker[AsyncSession],
) -> InternalTransferFixture:
    async with sessions() as session:
        async with session.begin():
            sender_wallet, network, usdt = await _create_context(session)
            suffix = uuid4().hex[:12]
            recipient = User(
                telegram_id=40_000_000_000 + int(suffix, 16),
                username=f"transfer_{suffix}",
                language="en",
                status=UserStatus.ACTIVE,
            )
            recipient_wallet = Wallet(
                user=recipient,
                mode=WalletMode.CUSTODIAL,
                label=f"transfer-recipient-{suffix}",
                status="active",
                wallet_type="custodial",
                is_selected=True,
                is_active=True,
            )
            session.add_all([recipient, recipient_wallet])
            await session.flush()

            funding_operation_id = await _create_operation(
                session,
                sender_wallet,
                network,
                usdt,
            )
            service = FinancialLedgerService(session)
            await service.reserve_fee(
                funding_operation_id,
                idempotency_key=f"transfer-funding-reserve-{suffix}",
            )
            sender_account = await service._get_or_create_account(
                account_type="customer_wallet",
                wallet_id=sender_wallet.id,
                network_id=network.id,
                asset_token_id=usdt.id,
                token_locked=True,
            )
            revenue_account = await service._get_or_create_account(
                account_type="platform_revenue",
                wallet_id=None,
                network_id=network.id,
                asset_token_id=usdt.id,
                token_locked=True,
            )
            await service._post_journal(
                operation_id=funding_operation_id,
                journal_type="internal_transfer",
                idempotency_key=f"transfer-test-funding-{suffix}",
                postings=(
                    (revenue_account.id, "debit", Decimal("120")),
                    (sender_account.id, "credit", Decimal("120")),
                ),
            )

            now = datetime.now(UTC)
            quote = TransferQuote(
                user_id=sender_wallet.user_id,
                wallet_id=sender_wallet.id,
                operation_type="ledger_transfer",
                network_id=network.id,
                asset_token_id=usdt.id,
                recipient_address=None,
                recipient_user_id=recipient.id,
                recipient_wallet_id=recipient_wallet.id,
                amount=Decimal("40"),
                recipient_amount=Decimal("40"),
                amount_usd=Decimal("40"),
                idempotency_key=f"internal-transfer-{suffix}",
                fee_token_id=usdt.id,
                platform_fee_amount=Decimal("20"),
                platform_fee_usd=Decimal("20"),
                network_fee_token_id=None,
                estimated_network_fee=Decimal("0"),
                estimated_network_fee_usd=Decimal("0"),
                maximum_network_fee=None,
                maximum_network_fee_usd=None,
                price_provenance={
                    "prices": {
                        "transfer_asset": {"price_usd": "1", "source": "isolated-test"},
                        "platform_fee": {"price_usd": "1", "source": "isolated-test"},
                    }
                },
                policy_version=POLICY_VERSION,
                request_fingerprint="0" * 64,
                status="quoted",
                created_at=now,
                expires_at=now + timedelta(minutes=5),
            )
            quote.request_fingerprint = TransferQuoteService._fingerprint(
                quote,
                network=network,
                token=usdt,
                fee_token=usdt,
                network_fee_token=None,
            )
            session.add(quote)
            await session.flush()
            result = InternalTransferFixture(
                quote_id=quote.id,
                user_id=sender_wallet.user_id,
                recipient_user_id=recipient.id,
                wallet_id=sender_wallet.id,
                recipient_wallet_id=recipient_wallet.id,
                network_id=network.id,
                usdt_id=usdt.id,
                idempotency_key=quote.idempotency_key or "",
            )
    return result


async def _create_operation(
    session: AsyncSession,
    wallet: Wallet,
    network: SupportedNetwork,
    usdt: SupportedToken,
    *,
    amount_usd: Decimal = Decimal("60"),
    policy_version: str = POLICY_VERSION,
) -> UUID:
    native = await session.scalar(
        select(SupportedToken).where(
            SupportedToken.network_id == network.id,
            SupportedToken.symbol == "ETH",
        )
    )
    assert native is not None
    now = datetime.now(UTC)
    quote = TransferQuote(
        user_id=wallet.user_id,
        wallet_id=wallet.id,
        operation_type="withdrawal",
        network_id=network.id,
        asset_token_id=native.id,
        recipient_address="0x" + "a" * 40,
        amount=Decimal("0.02"),
        recipient_amount=Decimal("0.02"),
        amount_usd=amount_usd,
        fee_token_id=usdt.id,
        platform_fee_amount=Decimal("20.000000"),
        platform_fee_usd=Decimal("20"),
        network_fee_token_id=native.id,
        estimated_network_fee=Decimal("0.001"),
        estimated_network_fee_usd=Decimal("3"),
        maximum_network_fee=Decimal("0.002"),
        maximum_network_fee_usd=Decimal("6"),
        price_provenance={
            "prices": {
                "transfer_asset": {"price_usd": "3000", "source": "isolated-test"},
                "fee_asset": {"price_usd": "1", "source": "isolated-test"},
            }
        },
        policy_version=policy_version,
        request_fingerprint="a" * 64,
        status="quoted",
        created_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(hours=1),
    )
    session.add(quote)
    await session.flush()
    quote.status = "confirmed"
    quote.confirmed_at = now
    await session.flush()
    operation = FinancialOperation(
        quote_id=quote.id,
        operation_type=quote.operation_type,
        idempotency_key=f"ledger-operation-{uuid4().hex}",
        status="reserved",
    )
    session.add(operation)
    await session.flush()
    return operation.id


async def _seed_reserved_operation(
    sessions: async_sessionmaker[AsyncSession],
) -> LedgerFixture:
    async with sessions() as session:
        async with session.begin():
            wallet, network, usdt = await _create_context(session)
            operation_id = await _create_operation(session, wallet, network, usdt)
            await FinancialLedgerService(session).reserve_fee(
                operation_id,
                idempotency_key="seed-reservation",
            )
            result = LedgerFixture(wallet.id, network.id, usdt.id, operation_id)
    return result


async def _set_operation_status(
    session: AsyncSession,
    operation_id: UUID,
    status: str,
) -> FinancialOperation:
    operation = await session.scalar(
        select(FinancialOperation).where(FinancialOperation.id == operation_id).with_for_update()
    )
    assert operation is not None
    operation.status = status
    await session.flush()
    return operation


async def _account_balance(
    session: AsyncSession,
    *,
    account_type: str,
    wallet_id: int | None,
    network_id: int,
    asset_token_id: int,
) -> Decimal:
    account = await session.scalar(
        select(FinancialAccount).where(
            FinancialAccount.account_type == account_type,
            FinancialAccount.wallet_id == wallet_id,
            FinancialAccount.network_id == network_id,
            FinancialAccount.asset_token_id == asset_token_id,
        )
    )
    if account is None:
        return Decimal("0")
    result = await session.scalar(
        select(
            func.coalesce(
                func.sum(
                    case(
                        (FinancialPosting.side == "credit", FinancialPosting.amount),
                        else_=-FinancialPosting.amount,
                    )
                ),
                0,
            )
        )
        .join(FinancialJournal, FinancialJournal.id == FinancialPosting.journal_id)
        .where(
            FinancialPosting.account_id == account.id,
            FinancialJournal.status == "posted",
        )
    )
    return Decimal(str(result or 0))


@pytest.mark.asyncio
async def test_internal_transfer_posts_balanced_journal_and_replays_once(
    ledger_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        financial_execution,
        "assert_financial_execution_allowed",
        lambda _operation: None,
    )
    data = await _seed_internal_transfer(ledger_sessions)

    async with ledger_sessions() as session:
        bound_wallet = await session.get(Wallet, data.recipient_wallet_id)
        assert bound_wallet is not None
        bound_wallet.is_selected = False
        alternate_wallet = Wallet(
            user_id=data.recipient_user_id,
            mode=WalletMode.CUSTODIAL,
            label=f"alternate-{uuid4().hex[:8]}",
            status="active",
            wallet_type="custodial",
            is_selected=True,
            is_active=True,
            network_id=data.network_id,
            asset_token_id=data.usdt_id,
        )
        session.add(alternate_wallet)
        await session.flush()
        service = FinancialLedgerService(session)
        first = await service.execute_internal_transfer(
            quote_id=data.quote_id,
            user_id=data.user_id,
            idempotency_key=data.idempotency_key,
            expected_is_testnet=True,
        )
        replay = await service.execute_internal_transfer(
            quote_id=data.quote_id,
            user_id=data.user_id,
            idempotency_key=data.idempotency_key,
            expected_is_testnet=True,
        )
        sender_balances = await service.wallet_account_balances(data.wallet_id)
        recipient_balances = await service.wallet_account_balances(
            data.recipient_wallet_id
        )
        operation = await session.scalar(
            select(FinancialOperation).where(
                FinancialOperation.quote_id == data.quote_id
            )
        )
        journal_count = await session.scalar(
            select(func.count())
            .select_from(FinancialJournal)
            .where(
                FinancialJournal.operation_id == first.operation_id,
                FinancialJournal.journal_type == "internal_transfer",
            )
        )
        assessment = await session.scalar(
            select(FeeAssessment).where(
                FeeAssessment.operation_id == first.operation_id
            )
        )

    assert first.status == replay.status == "completed"
    assert first.operation_id == replay.operation_id
    assert operation is not None and operation.status == "succeeded"
    assert operation.recipient_user_id == data.recipient_user_id
    assert operation.recipient_wallet_id == data.recipient_wallet_id
    assert journal_count == 1
    assert assessment is not None and assessment.status == "accrued"
    assert len(sender_balances) == 1
    assert sender_balances[0][1:] == (
        "USDT",
        Decimal("40.000000000000000000"),
    )
    assert len(recipient_balances) == 1
    assert recipient_balances[0][1:] == (
        "USDT",
        Decimal("40.000000000000000000"),
    )


@pytest.mark.asyncio
async def test_concurrent_internal_transfer_confirmations_post_once(
    ledger_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        financial_execution,
        "assert_financial_execution_allowed",
        lambda _operation: None,
    )
    data = await _seed_internal_transfer(ledger_sessions)

    async def confirm() -> InternalTransferResult:
        async with ledger_sessions() as session:
            return await FinancialLedgerService(session).execute_internal_transfer(
                quote_id=data.quote_id,
                user_id=data.user_id,
                idempotency_key=data.idempotency_key,
                expected_is_testnet=True,
            )

    first, second = await asyncio.gather(confirm(), confirm())
    assert first.status == second.status == "completed"
    assert first.operation_id == second.operation_id

    async with ledger_sessions() as session:
        operation_count = await session.scalar(
            select(func.count())
            .select_from(FinancialOperation)
            .where(FinancialOperation.quote_id == data.quote_id)
        )
        journal_count = await session.scalar(
            select(func.count())
            .select_from(FinancialJournal)
            .where(
                FinancialJournal.operation_id == first.operation_id,
                FinancialJournal.journal_type == "internal_transfer",
            )
        )
    assert operation_count == 1
    assert journal_count == 1


@pytest.mark.asyncio
async def test_internal_transfer_insufficient_balance_leaves_quote_unconfirmed(
    ledger_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        financial_execution,
        "assert_financial_execution_allowed",
        lambda _operation: None,
    )
    data = await _seed_internal_transfer(ledger_sessions)

    async with ledger_sessions() as session:
        async with session.begin():
            sender_wallet = await session.get(Wallet, data.wallet_id)
            network = await session.get(SupportedNetwork, data.network_id)
            usdt = await session.get(SupportedToken, data.usdt_id)
            assert sender_wallet is not None and network is not None and usdt is not None
            spend_operation_id = await _create_operation(
                session,
                sender_wallet,
                network,
                usdt,
            )
            service = FinancialLedgerService(session)
            await service.reserve_fee(
                spend_operation_id,
                idempotency_key=f"transfer-spend-reserve-{uuid4().hex}",
            )
            sender_account = await service._get_or_create_account(
                account_type="customer_wallet",
                wallet_id=sender_wallet.id,
                network_id=network.id,
                asset_token_id=usdt.id,
                token_locked=True,
            )
            revenue_account = await service._get_or_create_account(
                account_type="platform_revenue",
                wallet_id=None,
                network_id=network.id,
                asset_token_id=usdt.id,
                token_locked=True,
            )
            await service._post_journal(
                operation_id=spend_operation_id,
                journal_type="internal_transfer",
                idempotency_key=f"transfer-test-spend-{uuid4().hex}",
                postings=(
                    (sender_account.id, "debit", Decimal("30")),
                    (revenue_account.id, "credit", Decimal("30")),
                ),
            )

    async with ledger_sessions() as session:
        service = FinancialLedgerService(session)
        result = await service.execute_internal_transfer(
            quote_id=data.quote_id,
            user_id=data.user_id,
            idempotency_key=data.idempotency_key,
            expected_is_testnet=True,
        )
        quote = await session.get(TransferQuote, data.quote_id)
        operation = await session.scalar(
            select(FinancialOperation).where(
                FinancialOperation.quote_id == data.quote_id
            )
        )
        sender_balances = await service.wallet_account_balances(data.wallet_id)

    assert result.status == "failed"
    assert result.operation_id is None
    assert quote is not None and quote.status == "quoted"
    assert operation is None
    assert sender_balances[0][2] == Decimal("50.000000000000000000")


@pytest.mark.asyncio
async def test_internal_transfer_database_rollback_is_retryable(
    ledger_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        financial_execution,
        "assert_financial_execution_allowed",
        lambda _operation: None,
    )
    data = await _seed_internal_transfer(ledger_sessions)

    async with ledger_sessions() as session:
        service = FinancialLedgerService(session)
        original_post = service._post_journal

        async def post_then_fail(**kwargs):
            journal = await original_post(**kwargs)
            if kwargs["journal_type"] == "internal_transfer":
                raise RuntimeError("injected internal transfer posting failure")
            return journal

        monkeypatch.setattr(service, "_post_journal", post_then_fail)
        with pytest.raises(RuntimeError, match="injected internal transfer"):
            await service.execute_internal_transfer(
                quote_id=data.quote_id,
                user_id=data.user_id,
                idempotency_key=data.idempotency_key,
                expected_is_testnet=True,
            )
        await session.rollback()

    async with ledger_sessions() as session:
        quote = await session.get(TransferQuote, data.quote_id)
        operation_count = await session.scalar(
            select(func.count())
            .select_from(FinancialOperation)
            .where(FinancialOperation.quote_id == data.quote_id)
        )
        assert quote is not None and quote.status == "quoted"
        assert operation_count == 0

    async with ledger_sessions() as session:
        result = await FinancialLedgerService(session).execute_internal_transfer(
            quote_id=data.quote_id,
            user_id=data.user_id,
            idempotency_key=data.idempotency_key,
            expected_is_testnet=True,
        )
    assert result.status == "completed"


@pytest.mark.asyncio
async def test_reservation_is_balanced_idempotent_and_does_not_mutate_legacy_ledger(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _seed_reserved_operation(ledger_sessions)
    async with ledger_sessions() as session:
        async with session.begin():
            ledger_before = await session.scalar(select(func.count()).select_from(LedgerEntry))
            assessment = await FinancialLedgerService(session).reserve_fee(
                data.operation_id,
                idempotency_key="different-retry-key",
            )
            reservation_count = await session.scalar(
                select(func.count())
                .select_from(FinancialJournal)
                .where(
                    FinancialJournal.operation_id == data.operation_id,
                    FinancialJournal.journal_type == "reservation",
                )
            )
            postings = list(
                (
                    await session.scalars(
                        select(FinancialPosting)
                        .join(
                            FinancialJournal,
                            FinancialJournal.id == FinancialPosting.journal_id,
                        )
                        .where(
                            FinancialJournal.operation_id == data.operation_id,
                            FinancialJournal.journal_type == "reservation",
                        )
                    )
                ).all()
            )
            ledger_after = await session.scalar(select(func.count()).select_from(LedgerEntry))
            assert assessment.status == "reserved"
            assert assessment.fee_amount == Decimal("20.000000000000000000")
            assert reservation_count == 1
            assert len(postings) == 2
            assert (
                sum(Decimal(item.amount) for item in postings if item.side == "debit")
                == sum(Decimal(item.amount) for item in postings if item.side == "credit")
                == Decimal("20")
            )
            assert ledger_before == ledger_after


@pytest.mark.asyncio
async def test_accrual_and_duplicate_callbacks_post_one_original_journal(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _seed_reserved_operation(ledger_sessions)
    async with ledger_sessions() as session:
        async with session.begin():
            await _set_operation_status(session, data.operation_id, "succeeded")
            service = FinancialLedgerService(session)
            first = await service.accrue_fee(
                data.operation_id,
                idempotency_key="accrual-callback-1",
            )
            retry = await service.accrue_fee(
                data.operation_id,
                idempotency_key="accrual-callback-2",
            )
            assessment = await session.scalar(
                select(FeeAssessment).where(FeeAssessment.operation_id == data.operation_id)
            )
            count = await session.scalar(
                select(func.count())
                .select_from(FinancialJournal)
                .where(
                    FinancialJournal.operation_id == data.operation_id,
                    FinancialJournal.journal_type == "accrual",
                )
            )
            assert assessment is not None and assessment.status == "accrued"
            assert first.id == retry.id
            assert count == 1
            assert first.status == "posted"


@pytest.mark.asyncio
async def test_release_returns_reserved_fee_after_operation_failure(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _seed_reserved_operation(ledger_sessions)
    async with ledger_sessions() as session:
        async with session.begin():
            await _set_operation_status(session, data.operation_id, "failed")
            service = FinancialLedgerService(session)
            first = await service.release_fee(
                data.operation_id,
                idempotency_key="release-callback",
            )
            retry = await service.release_fee(
                data.operation_id,
                idempotency_key="release-retry",
            )
            assessment = await session.scalar(
                select(FeeAssessment).where(FeeAssessment.operation_id == data.operation_id)
            )
            assert first.id == retry.id
            assert assessment is not None and assessment.status == "released"
            assert await _account_balance(
                session,
                account_type="customer_wallet",
                wallet_id=data.wallet_id,
                network_id=data.network_id,
                asset_token_id=data.usdt_id,
            ) == Decimal("0")
            assert await _account_balance(
                session,
                account_type="customer_reserved",
                wallet_id=data.wallet_id,
                network_id=data.network_id,
                asset_token_id=data.usdt_id,
            ) == Decimal("0")


@pytest.mark.asyncio
async def test_accrual_reversal_is_append_only_and_exact(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _seed_reserved_operation(ledger_sessions)
    async with ledger_sessions() as session:
        async with session.begin():
            await _set_operation_status(session, data.operation_id, "succeeded")
            service = FinancialLedgerService(session)
            accrual = await service.accrue_fee(
                data.operation_id,
                idempotency_key="reversal-accrual",
            )
            original_postings = [
                (item.account_id, item.side, Decimal(item.amount))
                for item in await service._journal_postings(accrual.id)
            ]
            reversal = await service.reverse_accrual(
                data.operation_id,
                idempotency_key="reversal-callback",
            )
            retry = await service.reverse_accrual(
                data.operation_id,
                idempotency_key="reversal-retry",
            )
            reversed_postings = [
                (item.account_id, item.side, Decimal(item.amount))
                for item in await service._journal_postings(reversal.id)
            ]
            assessment = await session.scalar(
                select(FeeAssessment).where(FeeAssessment.operation_id == data.operation_id)
            )
            assert reversal.id == retry.id
            assert assessment is not None and assessment.status == "reversed"
            assert sorted(
                [
                    (
                        account_id,
                        "credit" if side == "debit" else "debit",
                        amount,
                    )
                    for account_id, side, amount in original_postings
                ],
                key=str,
            ) == sorted(reversed_postings, key=str)
            assert (
                await session.scalar(
                    select(FinancialJournal.status).where(FinancialJournal.id == accrual.id)
                )
                == "posted"
            )


async def _accrue_operation(
    sessions: async_sessionmaker[AsyncSession],
    operation_id: UUID,
) -> None:
    async with sessions() as session:
        async with session.begin():
            await _set_operation_status(session, operation_id, "succeeded")
            await FinancialLedgerService(session).accrue_fee(
                operation_id,
                idempotency_key=f"concurrent-accrual-{uuid4().hex}",
            )


@pytest.mark.asyncio
async def test_concurrent_accrual_callbacks_serialize_on_operation(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _seed_reserved_operation(ledger_sessions)
    await asyncio.gather(
        _accrue_operation(ledger_sessions, data.operation_id),
        _accrue_operation(ledger_sessions, data.operation_id),
    )
    async with ledger_sessions() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(FinancialJournal)
            .where(
                FinancialJournal.operation_id == data.operation_id,
                FinancialJournal.journal_type == "accrual",
            )
        )
        assessment = await session.scalar(
            select(FeeAssessment).where(FeeAssessment.operation_id == data.operation_id)
        )
        assert count == 1
        assert assessment is not None and assessment.status == "accrued"


@pytest.mark.asyncio
async def test_concurrent_reservations_reuse_one_reservation_journal(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _seed_reserved_operation(ledger_sessions)

    async def retry(key: str) -> UUID:
        async with ledger_sessions() as session:
            async with session.begin():
                assessment = await FinancialLedgerService(session).reserve_fee(
                    data.operation_id,
                    idempotency_key=key,
                )
                return assessment.id

    first, second = await asyncio.gather(
        retry("reserve-concurrent-a"),
        retry("reserve-concurrent-b"),
    )
    async with ledger_sessions() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(FinancialJournal)
            .where(
                FinancialJournal.operation_id == data.operation_id,
                FinancialJournal.journal_type == "reservation",
            )
        )
    assert first == second
    assert count == 1


@pytest.mark.asyncio
async def test_database_failure_rolls_back_release_journal_and_fee_state(
    ledger_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = await _seed_reserved_operation(ledger_sessions)

    async with ledger_sessions() as session:
        with pytest.raises(RuntimeError, match="injected accounting failure"):
            async with session.begin():
                await _set_operation_status(session, data.operation_id, "failed")
                service = FinancialLedgerService(session)
                original_post = service._post_journal

                async def post_then_fail(**kwargs):
                    await original_post(**kwargs)
                    raise RuntimeError("injected accounting failure")

                monkeypatch.setattr(
                    service,
                    "_post_journal",
                    post_then_fail,
                )
                await service.release_fee(
                    data.operation_id,
                    idempotency_key="injected-release",
                )

    async with ledger_sessions() as session:
        operation = await session.get(FinancialOperation, data.operation_id)
        assessment = await session.scalar(
            select(FeeAssessment).where(FeeAssessment.operation_id == data.operation_id)
        )
        release_count = await session.scalar(
            select(func.count())
            .select_from(FinancialJournal)
            .where(
                FinancialJournal.operation_id == data.operation_id,
                FinancialJournal.journal_type == "release",
            )
        )
        assert operation is not None and operation.status == "reserved"
        assert assessment is not None and assessment.status == "reserved"
        assert release_count == 0


async def _create_accrued_operation(
    sessions: async_sessionmaker[AsyncSession],
    shared: tuple[Wallet, SupportedNetwork, SupportedToken] | None = None,
    *,
    with_approved_destination: bool = False,
) -> LedgerFixture:
    async with sessions() as session:
        async with session.begin():
            if shared is None:
                wallet, network, usdt = await _create_context(session)
            else:
                wallet_id, network_id, usdt_id = (
                    shared[0].id,
                    shared[1].id,
                    shared[2].id,
                )
                wallet = await session.get(Wallet, wallet_id)
                network = await session.get(SupportedNetwork, network_id)
                usdt = await session.get(SupportedToken, usdt_id)
                assert wallet is not None and network is not None and usdt is not None
            operation_id = await _create_operation(session, wallet, network, usdt)
            await FinancialLedgerService(session).reserve_fee(
                operation_id,
                idempotency_key=f"seed-reservation-{uuid4().hex}",
            )
            await _set_operation_status(session, operation_id, "succeeded")
            if with_approved_destination:
                await _register_test_payout_destination(
                    session,
                    idempotency_key=f"automatic-payout-destination-{uuid4().hex}",
                )
            else:
                await _suspend_active_mainnet_destination(session)
            await FinancialLedgerService(session).accrue_fee(
                operation_id,
                idempotency_key=f"seed-accrual-{uuid4().hex}",
            )
            data = LedgerFixture(wallet.id, network.id, usdt.id, operation_id)
    return data


async def _register_test_payout_destination(
    session: AsyncSession,
    *,
    idempotency_key: str,
    network_key: str = "tron_mainnet",
    address: str | None = None,
) -> BingxPayoutDestinationVersion:
    network = await session.scalar(
        select(SupportedNetwork).where(SupportedNetwork.key == network_key)
    )
    if network is None:
        is_mainnet = network_key == "tron_mainnet"
        network = SupportedNetwork(
            key=network_key,
            name=f"Isolated {network_key} test network",
            network_family="tron",
            chain_id=None,
            is_testnet=not is_mainnet,
            native_symbol="TRX",
            explorer_url="https://example.invalid",
            is_active=not is_mainnet,
            confirmations=0 if is_mainnet else 1,
        )
        session.add(network)
        await session.flush()
    token = await session.scalar(
        select(SupportedToken).where(
            SupportedToken.network_id == network.id,
            SupportedToken.symbol == "USDT",
        )
    )
    if token is None:
        is_mainnet = network_key == "tron_mainnet"
        token = SupportedToken(
            network_id=network.id,
            symbol="USDT",
            name=f"Isolated {network_key} USDT",
            kind=AssetKind.TRC20,
            contract_address=(
                TRON_MAINNET_USDT_CONTRACT
                if is_mainnet
                else "41" + "ab" * 20
            ),
            decimals=6,
            coingecko_id="tether",
            is_active=not is_mainnet,
        )
        session.add(token)
        await session.flush()
    if address is None:
        address_bytes = hashlib.sha256(idempotency_key.encode("utf-8")).digest()[:20]
        address = to_base58check_address(bytes([0x41]) + address_bytes)
    reference = f"isolated-test-evidence:{idempotency_key}"
    approval_service = BingxDestinationApprovalService(session)
    destination = await approval_service.propose(
        address=address,
        actor_telegram_id=91001,
        confirmed_asset="USDT",
        confirmed_network=network_key,
        evidence_reference=reference,
        reason="Isolated PostgreSQL destination approval test",
        idempotency_key=idempotency_key,
    )
    return await approval_service.approve(
        destination_version_id=destination.id,
        actor_telegram_id=91002,
        confirmed_address=address,
        confirmed_asset="USDT",
        confirmed_network=network_key,
        evidence_reference=reference,
        reason="Independent isolated PostgreSQL reviewer confirmation",
        idempotency_key=f"{idempotency_key}:reviewer",
    )


async def _suspend_active_mainnet_destination(session: AsyncSession) -> None:
    destination = await session.scalar(
        select(BingxPayoutDestinationVersion)
        .join(
            SupportedNetwork,
            SupportedNetwork.id == BingxPayoutDestinationVersion.network_id,
        )
        .where(
            SupportedNetwork.key == "tron_mainnet",
            BingxPayoutDestinationVersion.status == "active",
        )
        .with_for_update()
    )
    if destination is None:
        return
    proposer = await session.scalar(
        select(BingxPayoutDestinationApproval).where(
            BingxPayoutDestinationApproval.destination_version_id == destination.id,
            BingxPayoutDestinationApproval.approval_role == "proposer",
        )
    )
    assert proposer is not None
    await BingxDestinationApprovalService(session).invalidate_approval(
        approval_id=proposer.id,
        actor_telegram_id=91002,
        event_type="revoked",
        reason="Isolated test clears the active Mainnet payout destination",
        idempotency_key=f"test-mainnet-destination-revoke:{destination.id}",
    )


async def _seed_treasury_payout_source(
    session: AsyncSession,
    payout: FeePayout,
    *,
    expires_at: datetime,
    estimated_network_fee: Decimal = Decimal("1.234567890123456789"),
    liquidity_base_units: int = 1_000_000_000,
    daily_limit: Decimal | None = None,
) -> tuple[TreasuryTronPayoutLifecycleService, TreasuryTronPayoutExecution]:
    destination = await session.get(
        BingxPayoutDestinationVersion,
        payout.destination_version_id,
    )
    assert destination is not None
    network = await session.get(SupportedNetwork, destination.network_id)
    token = await session.get(SupportedToken, destination.asset_token_id)
    assert network is not None and token is not None

    treasury = await session.scalar(
        select(TreasuryAccount).where(
            TreasuryAccount.network_id == network.id,
            TreasuryAccount.asset_token_id == token.id,
        )
    )
    if treasury is None:
        financial_account = FinancialAccount(
            account_type="treasury",
            wallet_id=None,
            network_id=network.id,
            asset_token_id=token.id,
        )
        session.add(financial_account)
        await session.flush()
        treasury = TreasuryAccount(
            id=uuid4(),
            financial_account_id=financial_account.id,
            network_id=network.id,
            asset_token_id=token.id,
            address=to_base58check_address(b"\x41" + b"\x7f" * 20),
            status="active",
        )
        session.add(treasury)
        await session.flush()

    policy = await session.scalar(
        select(TreasuryApprovalPolicy).where(
            TreasuryApprovalPolicy.treasury_account_id == treasury.id
        )
    )
    if policy is None:
        policy = TreasuryApprovalPolicy(
            id=uuid4(),
            treasury_account_id=treasury.id,
            network_id=network.id,
            asset_token_id=token.id,
            requires_two_approvers=False,
            per_transaction_limit=Decimal("1000"),
            daily_limit=Decimal("1000"),
            network_limit=Decimal("1000"),
            asset_limit=Decimal("1000"),
            status="active",
        )
        session.add(policy)
    else:
        policy.requires_two_approvers = False
        policy.status = "active"
    if daily_limit is not None:
        policy.daily_limit = daily_limit
    allowlist = await session.scalar(
        select(TreasuryDestinationAllowlist).where(
            TreasuryDestinationAllowlist.treasury_account_id == treasury.id,
            TreasuryDestinationAllowlist.destination_address
            == destination.destination_address,
        )
    )
    if allowlist is None:
        session.add(
            TreasuryDestinationAllowlist(
                id=uuid4(),
                treasury_account_id=treasury.id,
                network_id=network.id,
                asset_token_id=token.id,
                destination_address=destination.destination_address,
                status="active",
            )
        )
    await session.flush()

    trx_token = await session.scalar(
        select(SupportedToken).where(
            SupportedToken.network_id == network.id,
            SupportedToken.symbol == "TRX",
        )
    )
    assert trx_token is not None
    trx_treasury = await session.scalar(
        select(TreasuryAccount).where(
            TreasuryAccount.network_id == network.id,
            TreasuryAccount.asset_token_id == trx_token.id,
        )
    )
    if trx_treasury is None:
        trx_financial_account = FinancialAccount(
            account_type="treasury",
            wallet_id=None,
            network_id=network.id,
            asset_token_id=trx_token.id,
        )
        session.add(trx_financial_account)
        await session.flush()
        trx_treasury = TreasuryAccount(
            id=uuid4(),
            financial_account_id=trx_financial_account.id,
            network_id=network.id,
            asset_token_id=trx_token.id,
            address=treasury.address,
            status="active",
        )
        session.add(trx_treasury)
        await session.flush()
    existing_positions = list(
        (
            await session.scalars(
                select(TreasuryLiquidityPosition).where(
                    TreasuryLiquidityPosition.treasury_account_id.in_(
                        [treasury.id, trx_treasury.id]
                    )
                )
            )
        ).all()
    )
    block_number = max(
        (position.observed_block_number for position in existing_positions),
        default=-1,
    ) + 1
    liquidity_provider = DeterministicTronLiquidityProvider(
        treasury_address=treasury.address or "",
        usdt_balance_base_units=liquidity_base_units,
        trx_balance_sun=100_000_000,
        block_number=block_number,
    )
    await FinancialLedgerService(session).refresh_verified_treasury_liquidity(
        treasury_account_id=treasury.id,
        provider=liquidity_provider,
    )

    lifecycle = TreasuryTronPayoutLifecycleService(
        session,
        admin_ids={91001, 91002},
        liquidity_provider=liquidity_provider,
    )
    execution = await lifecycle.create_approval_source(
        payout_id=payout.id,
        treasury_account_id=treasury.id,
        owner_identity="payout-owner",
        idempotency_key=f"test-payout-intent-{uuid4().hex}",
        expires_at=expires_at,
        estimated_network_fee=estimated_network_fee,
    )
    return lifecycle, execution


@pytest.mark.asyncio
async def test_treasury_queue_does_not_create_liquidity_before_reconciliation(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    first = await _create_accrued_operation(ledger_sessions)
    second = await _create_accrued_operation(
        ledger_sessions,
        shared=await _get_wallet_network_token(ledger_sessions, first),
    )
    assessment_ids: tuple[UUID, ...]
    async with ledger_sessions() as session:
        async with session.begin():
            batch_key = f"treasury-batch-{uuid4().hex}"
            assessment_ids = tuple(
                (
                    await session.scalars(
                        select(FeeAssessment.id).where(
                            FeeAssessment.operation_id.in_(
                                [first.operation_id, second.operation_id]
                            )
                        )
                    )
                ).all()
            )
            ledger_count = await session.scalar(select(func.count()).select_from(LedgerEntry))
            service = FinancialLedgerService(session)
            settlement = await service.queue_settlement(
                assessment_ids,
                idempotency_key=batch_key,
            )
            retry = await service.queue_settlement(
                assessment_ids,
                idempotency_key=batch_key,
            )
            expected_balance = await service.expected_treasury_balance(
                network_id=first.network_id,
                asset_token_id=first.usdt_id,
            )
            assert settlement.id == retry.id
            assert settlement.expected_amount == Decimal("40.000000000000000000")
            assert settlement.expected_usd_amount == Decimal("40.000000000000000000")
            assert settlement.status == "queued"
            assert expected_balance == Decimal("0")
            assert await session.scalar(select(func.count()).select_from(LedgerEntry)) == (
                ledger_count
            )

    async with ledger_sessions() as session:
        treasury = await session.scalar(
            select(TreasuryAccount).where(
                TreasuryAccount.network_id == first.network_id,
                TreasuryAccount.asset_token_id == first.usdt_id,
            )
        )
        assert treasury is not None
        assert treasury.address is None
        assert treasury.status == "unconfigured"


async def _get_wallet_network_token(
    sessions: async_sessionmaker[AsyncSession],
    data: LedgerFixture,
) -> tuple[Wallet, SupportedNetwork, SupportedToken]:
    async with sessions() as session:
        wallet = await session.get(Wallet, data.wallet_id)
        network = await session.get(SupportedNetwork, data.network_id)
        usdt = await session.get(SupportedToken, data.usdt_id)
        assert wallet is not None and network is not None and usdt is not None
        return wallet, network, usdt


@pytest.mark.asyncio
async def test_settlement_mismatch_is_rejected_and_matching_evidence_is_idempotent(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _create_accrued_operation(ledger_sessions)
    batch_key = f"reconcile-batch-{uuid4().hex}"
    async with ledger_sessions() as session:
        async with session.begin():
            assessment_id = await session.scalar(
                select(FeeAssessment.id).where(FeeAssessment.operation_id == data.operation_id)
            )
            assert assessment_id is not None
            service = FinancialLedgerService(session)
            settlement = await service.queue_settlement(
                (assessment_id,),
                idempotency_key=batch_key,
            )
            with pytest.raises(FinancialLedgerConflict, match="does not match"):
                await service.record_reconciliation(
                    settlement.id,
                    transaction_hash="test-hash",
                    amount=Decimal("19"),
                    network_id=data.network_id,
                    asset_token_id=data.usdt_id,
                )
            assert settlement.status == "queued"

    async with ledger_sessions() as session:
        async with session.begin():
            settlement = await session.scalar(
                select(TreasurySettlement).where(TreasurySettlement.idempotency_key == batch_key)
            )
            assert settlement is not None
            service = FinancialLedgerService(session)
            reconciled = await service.record_reconciliation(
                settlement.id,
                transaction_hash="test-only-external-evidence",
                amount=Decimal("20"),
                network_id=data.network_id,
                asset_token_id=data.usdt_id,
            )
            retry = await service.record_reconciliation(
                settlement.id,
                transaction_hash="test-only-external-evidence",
                amount=Decimal("20"),
                network_id=data.network_id,
                asset_token_id=data.usdt_id,
            )
            assert reconciled.id == retry.id
            assert reconciled.status == "reconciled"
            assert reconciled.reconciled_amount == Decimal("20")
            assert await service.expected_treasury_balance(
                network_id=data.network_id,
                asset_token_id=data.usdt_id,
            ) == Decimal("20.000000000000000000")


@pytest.mark.asyncio
async def test_concurrent_treasury_settlements_do_not_duplicate_assessments(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    first = await _create_accrued_operation(ledger_sessions)
    second = await _create_accrued_operation(
        ledger_sessions,
        shared=await _get_wallet_network_token(ledger_sessions, first),
    )
    async with ledger_sessions() as session:
        assessments = tuple(
            (
                await session.scalars(
                    select(FeeAssessment.id).where(
                        FeeAssessment.operation_id.in_([first.operation_id, second.operation_id])
                    )
                )
            ).all()
        )

    async def queue(key: str) -> UUID:
        async with ledger_sessions() as session:
            async with session.begin():
                result = await FinancialLedgerService(session).queue_settlement(
                    assessments,
                    idempotency_key=key,
                )
                return result.id

    first_id, second_id = await asyncio.gather(
        queue(f"treasury-concurrent-a-{uuid4().hex}"),
        queue(f"treasury-concurrent-b-{uuid4().hex}"),
    )
    async with ledger_sessions() as session:
        item_count = await session.scalar(
            select(func.count())
            .select_from(TreasurySettlementItem)
            .where(TreasurySettlementItem.fee_assessment_id.in_(assessments))
        )
        settlement_count = await session.scalar(
            select(func.count())
            .select_from(TreasurySettlement)
            .where(TreasurySettlement.id.in_([first_id, second_id]))
        )
    assert first_id == second_id
    assert item_count == 2
    assert settlement_count == 1


@pytest.mark.asyncio
async def test_concurrent_independent_treasury_batches_share_one_account(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    first = await _create_accrued_operation(ledger_sessions)
    second = await _create_accrued_operation(
        ledger_sessions,
        shared=await _get_wallet_network_token(ledger_sessions, first),
    )
    async with ledger_sessions() as session:
        assessment_ids = list(
            (
                await session.scalars(
                    select(FeeAssessment.id).where(
                        FeeAssessment.operation_id.in_([first.operation_id, second.operation_id])
                    )
                )
            ).all()
        )
    assert len(assessment_ids) == 2

    async def queue_one(assessment_id: UUID, key: str) -> UUID:
        async with ledger_sessions() as session:
            async with session.begin():
                settlement = await FinancialLedgerService(session).queue_settlement(
                    (assessment_id,),
                    idempotency_key=key,
                )
                return settlement.id

    settlement_ids = await asyncio.gather(
        queue_one(assessment_ids[0], f"parallel-batch-{uuid4().hex}"),
        queue_one(assessment_ids[1], f"parallel-batch-{uuid4().hex}"),
    )
    async with ledger_sessions() as session:
        treasury_count = await session.scalar(
            select(func.count())
            .select_from(TreasuryAccount)
            .where(
                TreasuryAccount.network_id == first.network_id,
                TreasuryAccount.asset_token_id == first.usdt_id,
            )
        )
        expected_balance = await FinancialLedgerService(session).expected_treasury_balance(
            network_id=first.network_id,
            asset_token_id=first.usdt_id,
        )
    assert settlement_ids[0] != settlement_ids[1]
    assert treasury_count == 1
    assert expected_balance == Decimal("0")


@pytest.mark.parametrize(
    ("amount_usd", "policy_version"),
    [
        (Decimal("39.99"), POLICY_VERSION),
        (Decimal("60"), "unapproved-policy-version"),
    ],
)
@pytest.mark.asyncio
async def test_invalid_quote_cannot_enter_fee_accrual_or_payout_eligibility(
    ledger_sessions: async_sessionmaker[AsyncSession],
    amount_usd: Decimal,
    policy_version: str,
) -> None:
    with pytest.raises(FinancialLedgerConflict, match="approved fee policy"):
        async with ledger_sessions() as session:
            async with session.begin():
                wallet, network, usdt = await _create_context(session)
                operation_id = await _create_operation(
                    session,
                    wallet,
                    network,
                    usdt,
                    amount_usd=amount_usd,
                    policy_version=policy_version,
                )
                await FinancialLedgerService(session).reserve_fee(
                    operation_id,
                    idempotency_key="invalid-payout-eligibility",
                )


@pytest.mark.asyncio
async def test_payout_idempotency_and_destination_rotation_preserve_original_version(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _create_accrued_operation(ledger_sessions)
    async with ledger_sessions() as session:
        async with session.begin():
            destination_v1 = await _register_test_payout_destination(
                session,
                idempotency_key=f"destination-v1-{uuid4().hex}",
            )
            assessment_id = await session.scalar(
                select(FeeAssessment.id).where(FeeAssessment.operation_id == data.operation_id)
            )
            assert assessment_id is not None
            payout = await FinancialLedgerService(session).queue_fee_payout(assessment_id)
            assert payout.amount_base_units == 20_000_000
            assert payout.destination_version_id == destination_v1.id
            assert payout.status == "queued"

    async with ledger_sessions() as session:
        async with session.begin():
            destination_v2 = await _register_test_payout_destination(
                session,
                idempotency_key=f"destination-v2-{uuid4().hex}",
            )
            assert destination_v2.version_number == destination_v1.version_number + 1
            assert destination_v2.destination_address != destination_v1.destination_address

    async with ledger_sessions() as session:
        async with session.begin():
            assessment_id = await session.scalar(
                select(FeeAssessment.id).where(FeeAssessment.operation_id == data.operation_id)
            )
            assert assessment_id is not None
            retry = await FinancialLedgerService(session).queue_fee_payout(assessment_id)
            assert retry.id == payout.id
            assert retry.destination_version_id == destination_v1.id

    async with ledger_sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FeePayout)
                .where(FeePayout.fee_assessment_id == assessment_id)
            )
            == 1
        )
        outbox = await session.get(FeePayoutOutbox, payout.id)
        assert outbox is not None
        assert outbox.status == "blocked"
        assert outbox.block_reason == "treasury_funding_reconciliation_required"
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FeePayoutAuditEvent)
                .where(
                    FeePayoutAuditEvent.payout_id == payout.id,
                    FeePayoutAuditEvent.event_type == "queued",
                )
            )
            == 1
        )
        retired = await session.get(BingxPayoutDestinationVersion, destination_v1.id)
        assert retired is not None and retired.status == "retired"
        with pytest.raises(DBAPIError):
            async with session.begin_nested():
                retired.retirement_reason = "Mutated retirement history"
                await session.flush()
        assert (
            await session.scalar(
                select(func.count())
                .select_from(BingxPayoutDestinationAuditEvent)
                .where(
                    BingxPayoutDestinationAuditEvent.destination_version_id.in_(
                        [destination_v1.id, destination_v2.id]
                    )
                )
            )
            == 7
        )


@pytest.mark.asyncio
async def test_treasury_source_registration_persists_network_scoped_clearing(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _create_accrued_operation(
        ledger_sessions,
        with_approved_destination=True,
    )
    async with ledger_sessions() as session:
        async with session.begin():
            assessment = await session.scalar(
                select(FeeAssessment).where(
                    FeeAssessment.operation_id == data.operation_id
                )
            )
            assert assessment is not None
            payout = await FinancialLedgerService(session).queue_fee_payout(
                assessment.id
            )
            _, execution = await _seed_treasury_payout_source(
                session,
                payout,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
            clearing = await session.scalar(
                select(TreasuryCrossNetworkClearing).where(
                    TreasuryCrossNetworkClearing.destination_execution_id
                    == execution.id
                )
            )
            assert clearing is not None
            assert clearing.source_network_id == data.network_id
            assert clearing.destination_network_id != data.network_id
            assert clearing.source_asset_token_id == data.usdt_id
            assert clearing.source_amount_base_units == Decimal(20_000_000)
            assert clearing.destination_amount_base_units == Decimal(20_000_000)
            assert clearing.reconciliation_status == "PENDING"
            assert clearing.network_fee_reservation_id is None
            assert clearing.evidence_fingerprint
            assert clearing.source_receivable_account_id != (
                clearing.destination_clearing_account_id
            )
            assert clearing.source_fee_payable_account_id
            assert clearing.destination_payable_account_id
            event_count = await session.scalar(
                select(func.count())
                .select_from(TreasuryCrossNetworkClearingEvent)
                .where(TreasuryCrossNetworkClearingEvent.clearing_id == clearing.id)
            )
            assert event_count == 1


@pytest.mark.asyncio
async def test_source_fee_reversal_cancels_unbroadcast_approved_payout(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _create_accrued_operation(
        ledger_sessions,
        with_approved_destination=True,
    )
    async with ledger_sessions() as session:
        async with session.begin():
            assessment = await session.scalar(
                select(FeeAssessment).where(
                    FeeAssessment.operation_id == data.operation_id
                )
            )
            assert assessment is not None
            payout = await FinancialLedgerService(session).queue_fee_payout(
                assessment.id
            )
            lifecycle, execution = await _seed_treasury_payout_source(
                session,
                payout,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
            await lifecycle.approve(
                payout_id=payout.id,
                actor_identity="telegram:91001",
                idempotency_key=f"approval-one:{execution.id}",
            )
            await lifecycle.approve(
                payout_id=payout.id,
                actor_identity="telegram:91002",
                idempotency_key=f"approval-two:{execution.id}",
            )
            intent = await session.get(
                TreasurySettlementIntent,
                execution.treasury_intent_id,
            )
            assert intent is not None
            clearing = await session.scalar(
                select(TreasuryCrossNetworkClearing).where(
                    TreasuryCrossNetworkClearing.destination_execution_id
                    == execution.id
                )
            )
            reservation = await session.scalar(
                select(TreasuryLiquidityReservation).where(
                    TreasuryLiquidityReservation.execution_id == execution.id
                )
            )
            trx_reservation = await session.scalar(
                select(TreasuryTrxFeeReservation).where(
                    TreasuryTrxFeeReservation.execution_id == execution.id
                )
            )
            assert clearing is not None
            assert clearing.reconciliation_status == "BACKED"
            assert clearing.backing_evidence_hash
            assert clearing.network_fee_evidence_hash
            assert reservation is not None and reservation.status == "reserved"
            assert clearing.backing_reservation_id == reservation.id
            assert trx_reservation is not None and trx_reservation.status == "reserved"
            reserved_usdt = await session.scalar(
                select(
                    func.coalesce(
                        func.sum(TreasuryLiquidityReservation.amount_base_units),
                        0,
                    )
                ).where(
                    TreasuryLiquidityReservation.treasury_account_id
                    == intent.treasury_account_id,
                    TreasuryLiquidityReservation.status == "reserved",
                )
            )
            usdt_available = await TreasuryLiquidityService(
                session
            ).available_base_units(treasury_account_id=intent.treasury_account_id)
            assert usdt_available == 1_000_000_000 - int(reserved_usdt or 0)
            assert int(reserved_usdt or 0) >= int(reservation.amount_base_units)
            trx_position = await session.get(
                TreasuryLiquidityPosition,
                trx_reservation.position_id,
            )
            assert trx_position is not None
            assert int(Decimal(trx_position.verified_balance_base_units)) > (
                trx_reservation.reserved_amount_sun
            )
            reversal = await FinancialLedgerService(session).reverse_accrual(
                data.operation_id,
                idempotency_key=f"reverse-approved-payout:{execution.id}",
            )
            await session.refresh(assessment)
            await session.refresh(payout)
            await session.refresh(execution)
            outbox = await session.get(FeePayoutOutbox, payout.id)
            clearing = await session.scalar(
                select(TreasuryCrossNetworkClearing).where(
                    TreasuryCrossNetworkClearing.destination_execution_id
                    == execution.id
                )
            )
            reservation = await session.scalar(
                select(TreasuryLiquidityReservation).where(
                    TreasuryLiquidityReservation.execution_id == execution.id
                )
            )
            trx_reservation = await session.scalar(
                select(TreasuryTrxFeeReservation).where(
                    TreasuryTrxFeeReservation.execution_id == execution.id
                )
            )
            assert reversal.journal_type == "reversal"
            assert assessment.status == "reversed"
            assert payout.status == "cancelled"
            assert outbox is not None and outbox.status == "cancelled"
            assert execution.status == "cancelled"
            assert reservation is not None and reservation.status == "released"
            assert trx_reservation is not None
            assert trx_reservation.status == "released"
            assert clearing is not None
            assert clearing.reconciliation_status == "REVERSED"


@pytest.mark.asyncio
async def test_verified_tron_liquidity_is_recorded_and_journaled_once(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with ledger_sessions() as session:
        async with session.begin():
            network = await session.scalar(
                select(SupportedNetwork).where(
                    SupportedNetwork.key == "tron_mainnet"
                )
            )
            assert network is not None
            token = await session.scalar(
                select(SupportedToken).where(
                    SupportedToken.network_id == network.id,
                    SupportedToken.symbol == "USDT",
                )
            )
            assert token is not None
            treasury = await session.scalar(
                select(TreasuryAccount).where(
                    TreasuryAccount.network_id == network.id,
                    TreasuryAccount.asset_token_id == token.id,
                )
            )
            if treasury is None:
                financial_account = FinancialAccount(
                    account_type="treasury",
                    wallet_id=None,
                    network_id=network.id,
                    asset_token_id=token.id,
                )
                session.add(financial_account)
                await session.flush()
                treasury = TreasuryAccount(
                    financial_account_id=financial_account.id,
                    network_id=network.id,
                    asset_token_id=token.id,
                    address=to_base58check_address(b"\x41" + b"\x7e" * 20),
                    status="active",
                )
                session.add(treasury)
                await session.flush()
            assert treasury.address is not None
            trx_token = await session.scalar(
                select(SupportedToken).where(
                    SupportedToken.network_id == network.id,
                    SupportedToken.symbol == "TRX",
                )
            )
            assert trx_token is not None
            trx_treasury = await session.scalar(
                select(TreasuryAccount).where(
                    TreasuryAccount.network_id == network.id,
                    TreasuryAccount.asset_token_id == trx_token.id,
                )
            )
            if trx_treasury is None:
                trx_financial_account = FinancialAccount(
                    account_type="treasury",
                    wallet_id=None,
                    network_id=network.id,
                    asset_token_id=trx_token.id,
                )
                session.add(trx_financial_account)
                await session.flush()
                trx_treasury = TreasuryAccount(
                    financial_account_id=trx_financial_account.id,
                    network_id=network.id,
                    asset_token_id=trx_token.id,
                    address=treasury.address,
                    status="active",
                )
                session.add(trx_treasury)
                await session.flush()
            assert trx_treasury.address == treasury.address
            previous_position = await session.scalar(
                select(TreasuryLiquidityPosition).where(
                    TreasuryLiquidityPosition.treasury_account_id == treasury.id
                )
            )
            previous_trx_position = await session.scalar(
                select(TreasuryLiquidityPosition).where(
                    TreasuryLiquidityPosition.treasury_account_id == trx_treasury.id
                )
            )
            block_number = max(
                previous_position.observed_block_number
                if previous_position is not None
                else -1,
                previous_trx_position.observed_block_number
                if previous_trx_position is not None
                else -1,
            ) + 1
            verified_amount = (
                int(Decimal(previous_position.verified_balance_base_units)) + 1
                if previous_position is not None
                else 50_000_000
            )
            trx_amount = (
                int(Decimal(previous_trx_position.verified_balance_base_units))
                if previous_trx_position is not None
                else 100_000_000
            )
            provider = DeterministicTronLiquidityProvider(
                treasury_address=treasury.address,
                usdt_balance_base_units=verified_amount,
                trx_balance_sun=trx_amount,
                block_number=block_number,
            )
            service = FinancialLedgerService(session)
            await service.refresh_verified_treasury_liquidity(
                treasury_account_id=treasury.id,
                provider=provider,
            )
            await service.refresh_verified_treasury_liquidity(
                treasury_account_id=treasury.id,
                provider=provider,
            )

            position = await session.scalar(
                select(TreasuryLiquidityPosition).where(
                    TreasuryLiquidityPosition.treasury_account_id == treasury.id
                )
            )
            assert position is not None
            verified_events = await session.scalar(
                select(func.count())
                .select_from(TreasuryLiquidityEvent)
                .where(
                    TreasuryLiquidityEvent.position_id == position.id,
                    TreasuryLiquidityEvent.event_type == "balance_verified",
                    TreasuryLiquidityEvent.observed_block_number == block_number,
                )
            )
            funding_event = await session.scalar(
                select(TreasuryLiquidityEvent).where(
                    TreasuryLiquidityEvent.position_id == position.id,
                    TreasuryLiquidityEvent.event_type.in_(
                        ("prefunded", "balance_adjustment")
                    ),
                    TreasuryLiquidityEvent.observed_block_number == block_number,
                )
            )
            assert funding_event is not None
            journal = await session.scalar(
                select(FinancialJournal).where(
                    FinancialJournal.treasury_liquidity_event_id == funding_event.id
                )
            )
            assert int(Decimal(position.verified_balance_base_units)) == verified_amount
            assert funding_event is not None and journal is not None
            assert verified_events == 1
            postings = list(
                (
                    await session.scalars(
                        select(FinancialPosting).where(
                            FinancialPosting.journal_id == journal.id
                        )
                    )
                ).all()
            )
            assert journal.journal_type == "treasury_liquidity_funding"
            assert journal.status == "posted"
            assert {(item.side, Decimal(item.amount)) for item in postings} == {
                (
                    "debit",
                    Decimal(abs(int(Decimal(funding_event.amount_base_units)))).scaleb(
                        -token.decimals
                    ),
                ),
                (
                    "credit",
                    Decimal(abs(int(Decimal(funding_event.amount_base_units)))).scaleb(
                        -token.decimals
                    ),
                ),
            }


@pytest.mark.parametrize(
    "evidence_changes",
    [
        {"network_key": "tron_shasta"},
        {"treasury_address": to_base58check_address(b"\x41" + b"\x18" * 20)},
        {"contract_address": "TWrongContract"},
        {"token_decimals": 18},
        {"observed_at": datetime.now(UTC) - timedelta(minutes=10)},
        {"primary_provider_id": "test-secondary"},
        {"primary_provider_id": None},
        {"solidified_block_id": None},
        {"observed_at": None},
        {"solidified_block_id": "f" * 64},
    ],
    ids=(
        "wrong-network",
        "wrong-treasury",
        "wrong-contract",
        "wrong-decimals",
        "stale-evidence",
        "duplicate-provider",
        "malformed-provider-id",
        "missing-solidified-block",
        "missing-observation-time",
        "solidified-block-conflict",
    ),
)
@pytest.mark.asyncio
async def test_liquidity_refresh_rejects_untrusted_or_stale_evidence(
    ledger_sessions: async_sessionmaker[AsyncSession],
    evidence_changes: dict[str, object],
) -> None:
    data = await _create_accrued_operation(
        ledger_sessions,
        with_approved_destination=True,
    )
    async with ledger_sessions() as session:
        async with session.begin():
            assessment = await session.scalar(
                select(FeeAssessment).where(
                    FeeAssessment.operation_id == data.operation_id
                )
            )
            assert assessment is not None
            payout = await FinancialLedgerService(session).queue_fee_payout(
                assessment.id
            )
            lifecycle, execution = await _seed_treasury_payout_source(
                session,
                payout,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                daily_limit=Decimal("1000000000"),
            )
            provider = lifecycle.liquidity_provider
            assert isinstance(provider, DeterministicTronLiquidityProvider)
            intent = await session.get(
                TreasurySettlementIntent,
                execution.treasury_intent_id,
            )
            assert intent is not None
            position = await session.scalar(
                select(TreasuryLiquidityPosition).where(
                    TreasuryLiquidityPosition.treasury_account_id
                    == intent.treasury_account_id
                )
            )
            assert position is not None
            persisted_hash = position.evidence_hash
            valid_evidence = await provider.observe(
                treasury_address=execution.treasury_sender_address
            )
            invalid_provider = FixedTronLiquidityProvider(
                evidence=replace(valid_evidence, **evidence_changes)
            )
            with pytest.raises(TreasuryLiquidityError):
                await FinancialLedgerService(
                    session
                ).refresh_verified_treasury_liquidity(
                    treasury_account_id=intent.treasury_account_id,
                    provider=invalid_provider,
                )
            await session.refresh(position)
            assert position.evidence_hash == persisted_hash


@pytest.mark.asyncio
async def test_treasury_chain_worker_persists_health_across_restart(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    from app.core.config import get_settings

    providers = TronMainnetProviderPair(
        TronMainnetReadOnlyProvider(
            provider_id="test-primary",
            endpoint="https://primary.example",
        ),
        TronMainnetReadOnlyProvider(
            provider_id="test-secondary",
            endpoint="https://secondary.example",
        ),
    )
    worker = TreasuryChainReconciliationWorker(
        ledger_sessions,
        get_settings(),
        providers,
        enabled=True,
    )
    assert await worker.run_once() == 0

    async with ledger_sessions() as session:
        status = await session.get(
            TreasuryWorkerStatus,
            TREASURY_CHAIN_RECONCILIATION_WORKER,
        )
        assert status is not None
        assert status.state == "healthy"
        assert status.last_successful_run_at is not None
        assert status.processed_count == 0
        first_success = status.last_successful_run_at

    restarted_worker = TreasuryChainReconciliationWorker(
        ledger_sessions,
        get_settings(),
        providers,
        enabled=True,
    )
    assert await restarted_worker.run_once() == 0
    async with ledger_sessions() as session:
        status = await session.get(
            TreasuryWorkerStatus,
            TREASURY_CHAIN_RECONCILIATION_WORKER,
        )
        assert status is not None
        assert status.last_successful_run_at is not None
        assert status.last_successful_run_at >= first_success


@pytest.mark.asyncio
async def test_treasury_outbox_worker_bounds_retries_and_persists_failure(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _create_accrued_operation(
        ledger_sessions,
        with_approved_destination=True,
    )

    class FailingProcessor:
        async def process_approved_payout(self, payout_id: UUID) -> None:
            del payout_id
            raise TimeoutError("simulated downstream timeout")

    worker = TreasuryOutboxRecoveryWorker(
        ledger_sessions,
        FailingProcessor(),
        enabled=True,
        worker_identity="isolated-outbox-worker",
    )
    async with ledger_sessions() as session:
        async with session.begin():
            payout = await session.scalar(
                select(FeePayout)
                .join(FeeAssessment, FeeAssessment.id == FeePayout.fee_assessment_id)
                .where(FeeAssessment.operation_id == data.operation_id)
            )
            assert payout is not None
            payout_id = payout.id
            lifecycle, execution = await _seed_treasury_payout_source(
                session,
                payout,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
            execution_id = execution.id
            await lifecycle.approve(
                payout_id=payout_id,
                actor_identity="telegram:91001",
                idempotency_key=f"worker-approval-one:{payout_id}",
            )
            await lifecycle.approve(
                payout_id=payout_id,
                actor_identity="telegram:91002",
                idempotency_key=f"worker-approval-two:{payout_id}",
            )
            outbox = await session.get(FeePayoutOutbox, payout_id)
            assert outbox is not None
            outbox.status = "pending"
            outbox.block_reason = None
            outbox.release_evidence_hash = hashlib.sha256(
                f"authorized-outbox:{payout_id}".encode()
            ).hexdigest()

    for _ in range(5):
        cycle = await worker.run_once(limit=100)
        assert cycle.claimed >= 1
        assert cycle.failed == cycle.claimed
        assert cycle.completed == 0
        async with ledger_sessions() as session:
            outbox = await session.get(FeePayoutOutbox, payout_id)
            assert outbox is not None
            if outbox.attempt_count < 5:
                assert outbox.status == "pending"
            else:
                assert outbox.status == "failed"
                assert outbox.block_reason == "retries_exhausted"
                assert outbox.last_error == "TimeoutError"
                break

    async with ledger_sessions() as session:
        outbox = await session.get(FeePayoutOutbox, payout_id)
        assert outbox is not None
        assert outbox.attempt_count == 5
        assert outbox.status == "failed"

    assert (await worker.run_once()).claimed == 0
    async with ledger_sessions() as session:
        async with session.begin():
            schema_revision = await session.scalar(
                text("SELECT version_num FROM alembic_version")
            )
            await session.execute(
                text(
                    "UPDATE treasury_worker_status "
                    "SET worker_version = 'legacy'"
                )
            )
            await session.execute(
                text(
                    "UPDATE tron_deposit_worker_status "
                    "SET worker_version = 'legacy'"
                )
            )
            await session.execute(
                text(
                    "TRUNCATE TABLE operational_worker_leases, "
                    "operational_worker_instance_events, "
                    "operational_worker_instances"
                )
            )
    migration_environment = os.environ.copy()
    migration_environment["DATABASE_URL"] = migration_environment[
        "STAGE_2_5_LEDGER_TEST_DATABASE_URL"
    ]
    migration_environment["NETWORK_MODE"] = "testnet"
    downgrade = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "downgrade",
            "0039_treasury_worker_health",
        ],
        cwd=os.path.dirname(os.path.dirname(__file__)),
        env=migration_environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert downgrade.returncode != 0
    expected_error = (
        "Hashed payment-check passwords cannot be restored to plaintext"
        if schema_revision
        in {
            "0054_hash_check_passwords",
            "0055_bind_quote_wallet",
            "0056_testnet_deposit_ledger",
            "0057_testnet_deposit_guard",
            "0059_wallet_scan_bootstrap",
            "0060_admin_withdrawal_review",
            "0061_review_guard",
            "0062_check_reviewed_claims",
            "0063_ethereum_mainnet",
            "0064_ethereum_withdrawal_recovery",
            "0066_bsc_polygon_mainnet",
            "0067_tron_native_deposits",
            "0068_tron_withdrawal_rejection",
            "0069_solana_spl_assets",
            "0070_solana_token_account_observation",
            "0071_solana_withdrawal_reservations",
            "0072_testnet_trc20_deposit_guard",
            "0073_ethereum_mainnet_usdt_identity",
            "0074_withdrawal_pin_security",
            "0075_tron_pin_authorized_withdrawals",
            "0077_withdrawal_pin_security",
            "0078_tron_pin_authorized_withdrawals",
            "0079_tron_deposit_activation",
            "0080_ledger_status_nonce_lock",
        }
        else "Cannot downgrade while fee payouts use policy version "
        "stage2.5.2-usdt20-min40usdt-v2"
    )
    assert expected_error in downgrade.stderr
    async with ledger_sessions() as session:
        version = await session.scalar(text("SELECT version_num FROM alembic_version"))
        assert version == schema_revision
    async with ledger_sessions() as session:
        async with session.begin():
            await TreasuryLiquidityService(session).release_payout(
                execution_id=execution_id,
            )


@pytest.mark.asyncio
async def test_treasury_payout_intent_rejects_insufficient_verified_liquidity(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _create_accrued_operation(
        ledger_sessions,
        with_approved_destination=True,
    )
    async with ledger_sessions() as session:
        async with session.begin():
            payout = await session.scalar(
                select(FeePayout)
                .join(FeeAssessment, FeeAssessment.id == FeePayout.fee_assessment_id)
                .where(FeeAssessment.operation_id == data.operation_id)
            )
            assert payout is not None
            destination = await session.get(
                BingxPayoutDestinationVersion,
                payout.destination_version_id,
            )
            assert destination is not None
            treasury = await session.scalar(
                select(TreasuryAccount).where(
                    TreasuryAccount.network_id == destination.network_id,
                    TreasuryAccount.asset_token_id == destination.asset_token_id,
                )
            )
            existing_reserved = 0
            if treasury is not None:
                existing_reserved = int(
                    await session.scalar(
                        select(
                            func.coalesce(
                                func.sum(
                                    TreasuryLiquidityReservation.amount_base_units
                                ),
                                0,
                            )
                        ).where(
                            TreasuryLiquidityReservation.treasury_account_id
                            == treasury.id,
                            TreasuryLiquidityReservation.status == "reserved",
                        )
                    )
                )
            with pytest.raises(TreasuryTronPayoutError, match="Insufficient verified"):
                await _seed_treasury_payout_source(
                    session,
                    payout,
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                    liquidity_base_units=existing_reserved + 19_999_999,
                )
            assert await session.scalar(
                select(func.count())
                .select_from(TreasuryTronPayoutExecution)
                .where(TreasuryTronPayoutExecution.fee_payout_id == payout.id)
            ) == 0


@pytest.mark.asyncio
async def test_treasury_payout_rejection_is_terminal_and_cancellable(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _create_accrued_operation(
        ledger_sessions,
        with_approved_destination=True,
    )
    async with ledger_sessions() as session:
        async with session.begin():
            payout = await session.scalar(
                select(FeePayout)
                .join(FeeAssessment, FeeAssessment.id == FeePayout.fee_assessment_id)
                .where(FeeAssessment.operation_id == data.operation_id)
            )
            assert payout is not None
            lifecycle, execution = await _seed_treasury_payout_source(
                session,
                payout,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )

            rejected = await lifecycle.reject(
                payout_id=payout.id,
                actor_identity="telegram:91001",
                reason="Independent review rejected the payout",
                idempotency_key=f"reject-{execution.id}",
            )
            assert rejected.status == "rejected"
            intent = await session.get(
                TreasurySettlementIntent,
                execution.treasury_intent_id,
            )
            outbox = await session.get(FeePayoutOutbox, payout.id)
            assert intent is not None and intent.status == "rejected"
            assert outbox is not None and outbox.status == "blocked"

            with pytest.raises(
                TreasuryTronPayoutError,
                match="not awaiting approval",
            ):
                await lifecycle.approve(
                    payout_id=payout.id,
                    actor_identity="telegram:91002",
                    idempotency_key=f"approve-after-reject-{execution.id}",
                )
            with pytest.raises(
                TreasuryTronPayoutError,
                match="Only an authorized, queued Treasury payout",
            ):
                await lifecycle.build_approved_call(payout_id=payout.id)

            cancelled = await lifecycle.cancel(
                payout_id=payout.id,
                actor_identity="telegram:91002",
                reason="Cancel rejected payout",
                idempotency_key=f"cancel-rejected-{execution.id}",
            )
            assert cancelled.status == "cancelled"
            assert execution.status == "cancelled"
            outbox = await session.get(FeePayoutOutbox, payout.id)
            assert outbox is not None and outbox.status == "blocked"


@pytest.mark.asyncio
async def test_treasury_payout_requires_two_configured_admins_despite_weak_policy(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _create_accrued_operation(
        ledger_sessions,
        with_approved_destination=True,
    )
    async with ledger_sessions() as session:
        async with session.begin():
            payout = await session.scalar(
                select(FeePayout)
                .join(FeeAssessment, FeeAssessment.id == FeePayout.fee_assessment_id)
                .where(FeeAssessment.operation_id == data.operation_id)
            )
            assert payout is not None
            lifecycle, execution = await _seed_treasury_payout_source(
                session,
                payout,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )

            first = await lifecycle.approve(
                payout_id=payout.id,
                actor_identity="telegram:91001",
                idempotency_key=f"admin-one-{execution.id}",
            )
            intent = await session.get(
                TreasurySettlementIntent,
                execution.treasury_intent_id,
            )
            assert first.status == "awaiting_approval"
            assert intent is not None and intent.status == "awaiting_approval"

            with pytest.raises(
                TreasuryTronPayoutError,
                match="configured Telegram administrator",
            ):
                await lifecycle.approve(
                    payout_id=payout.id,
                    actor_identity="telegram:91003",
                    idempotency_key=f"non-admin-{execution.id}",
                )

            approved = await lifecycle.approve(
                payout_id=payout.id,
                actor_identity="telegram:91002",
                idempotency_key=f"admin-two-{execution.id}",
            )
            assert approved.status == "approved"
            intent = await session.get(
                TreasurySettlementIntent,
                execution.treasury_intent_id,
            )
            assert intent is not None and intent.status == "approved"
            reservation = await session.scalar(
                select(TreasuryLiquidityReservation).where(
                    TreasuryLiquidityReservation.execution_id == execution.id
                )
            )
            assert reservation is not None and reservation.status == "reserved"
            assert int(Decimal(reservation.amount_base_units)) == 20_000_000
            call = await lifecycle.build_approved_call(payout_id=payout.id)
            assert call.network_key == "tron_mainnet"
            assert call.amount_base_units == payout.amount_base_units
            assert len(call.intent_fingerprint) == 64
            outbox = await session.get(FeePayoutOutbox, payout.id)
            assert outbox is not None and outbox.status == "blocked"

            cancelled = await lifecycle.cancel(
                payout_id=payout.id,
                actor_identity="telegram:91001",
                reason="Cancel approved payout before execution is available",
                idempotency_key=f"cancel-approved-{execution.id}",
            )
            assert cancelled.status == "cancelled"
            assert execution.status == "cancelled"
            await session.refresh(reservation)
            assert reservation.status == "released"


@pytest.mark.asyncio
async def test_postgres_approval_binds_immutable_infrastructure_configuration(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _create_accrued_operation(
        ledger_sessions,
        with_approved_destination=True,
    )
    async with ledger_sessions() as session:
        async with session.begin():
            payout = await session.scalar(
                select(FeePayout)
                .join(FeeAssessment, FeeAssessment.id == FeePayout.fee_assessment_id)
                .where(FeeAssessment.operation_id == data.operation_id)
            )
            assert payout is not None
            lifecycle, execution = await _seed_treasury_payout_source(
                session,
                payout,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
            for admin_id in (91001, 91002):
                await lifecycle.approve(
                    payout_id=payout.id,
                    actor_identity=f"telegram:{admin_id}",
                    idempotency_key=f"infrastructure-approval-{admin_id}-{execution.id}",
                )

            await session.refresh(execution)
            approved_fingerprint = execution.infrastructure_config_fingerprint
            assert approved_fingerprint is not None
            current_settings = get_settings()
            assert approved_infrastructure_matches(
                current_settings,
                approved_fingerprint,
            )
            changed_settings = current_settings.model_copy(
                update={
                    "tron_mainnet_secondary_rpc_url": (
                        "https://changed-secondary-provider.infra-nori.net"
                    )
                }
            )
            assert not approved_infrastructure_matches(
                changed_settings,
                approved_fingerprint,
            )

            with pytest.raises(DBAPIError):
                async with session.begin_nested():
                    await session.execute(
                        update(TreasuryTronPayoutExecution)
                        .where(TreasuryTronPayoutExecution.id == execution.id)
                        .values(infrastructure_config_fingerprint="e" * 64)
                    )
            await session.refresh(execution)
            assert execution.infrastructure_config_fingerprint == approved_fingerprint


@pytest.mark.asyncio
async def test_postgres_payout_source_rejects_nan_fee_and_overlong_expiry(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _create_accrued_operation(
        ledger_sessions,
        with_approved_destination=True,
    )
    async with ledger_sessions() as session:
        async with session.begin():
            payout = await session.scalar(
                select(FeePayout)
                .join(FeeAssessment, FeeAssessment.id == FeePayout.fee_assessment_id)
                .where(FeeAssessment.operation_id == data.operation_id)
            )
            assert payout is not None
            with pytest.raises(ValueError, match="finite non-negative Decimal"):
                async with session.begin_nested():
                    await _seed_treasury_payout_source(
                        session,
                        payout,
                        expires_at=datetime.now(UTC) + timedelta(hours=1),
                        estimated_network_fee=Decimal("NaN"),
                    )

            with pytest.raises(ValueError, match="cannot exceed 24 hours"):
                async with session.begin_nested():
                    await _seed_treasury_payout_source(
                        session,
                        payout,
                        expires_at=datetime.now(UTC) + timedelta(hours=25),
                    )


@pytest.mark.asyncio
async def test_expired_treasury_payout_remains_blocked_until_cancelled(
    ledger_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = await _create_accrued_operation(
        ledger_sessions,
        with_approved_destination=True,
    )
    async with ledger_sessions() as session:
        async with session.begin():
            payout = await session.scalar(
                select(FeePayout)
                .join(FeeAssessment, FeeAssessment.id == FeePayout.fee_assessment_id)
                .where(FeeAssessment.operation_id == data.operation_id)
            )
            assert payout is not None
            lifecycle, execution = await _seed_treasury_payout_source(
                session,
                payout,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )

            actual_datetime = datetime

            class ExpiredTime(actual_datetime):
                @classmethod
                def now(cls, tz: tzinfo | None = None) -> datetime:
                    return actual_datetime.now(tz) + timedelta(hours=2)

            monkeypatch.setattr(
                "app.services.treasury_intent_service.datetime",
                ExpiredTime,
            )
            expired = await lifecycle.expire(payout_id=payout.id)
            assert expired.status == "expired"
            intent = await session.get(
                TreasurySettlementIntent,
                execution.treasury_intent_id,
            )
            outbox = await session.get(FeePayoutOutbox, payout.id)
            assert intent is not None and intent.status == "expired"
            assert outbox is not None and outbox.status == "blocked"

            with pytest.raises(
                TreasuryTronPayoutError,
                match="Only an authorized, queued Treasury payout",
            ):
                await lifecycle.build_approved_call(payout_id=payout.id)

            cancelled = await lifecycle.cancel(
                payout_id=payout.id,
                actor_identity="telegram:91002",
                reason="Cancel expired payout",
                idempotency_key=f"cancel-expired-{execution.id}",
            )
            assert cancelled.status == "cancelled"
            assert execution.status == "cancelled"


@pytest.mark.asyncio
async def test_concurrent_payout_queueing_creates_one_payout_audit_and_outbox(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _create_accrued_operation(ledger_sessions)
    async with ledger_sessions() as session:
        async with session.begin():
            await _register_test_payout_destination(
                session,
                idempotency_key=f"concurrent-destination-{uuid4().hex}",
            )
            assessment_id = await session.scalar(
                select(FeeAssessment.id).where(FeeAssessment.operation_id == data.operation_id)
            )
            assert assessment_id is not None

    async def queue() -> UUID:
        async with ledger_sessions() as session:
            async with session.begin():
                payout = await FinancialLedgerService(session).queue_fee_payout(assessment_id)
                return payout.id

    first_id, second_id = await asyncio.gather(queue(), queue())
    assert first_id == second_id
    async with ledger_sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FeePayout)
                .where(FeePayout.fee_assessment_id == assessment_id)
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FeePayoutOutbox)
                .where(FeePayoutOutbox.payout_id == first_id)
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FeePayoutAuditEvent)
                .where(FeePayoutAuditEvent.payout_id == first_id)
            )
            == 1
        )


@pytest.mark.asyncio
async def test_successful_fee_accrual_atomically_queues_one_mainnet_payout(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _create_accrued_operation(
        ledger_sessions,
        with_approved_destination=True,
    )
    async with ledger_sessions() as session:
        payout = await session.scalar(
            select(FeePayout).join(
                FeeAssessment,
                FeeAssessment.id == FeePayout.fee_assessment_id,
            ).where(FeeAssessment.operation_id == data.operation_id)
        )
        assert payout is not None
        assert payout.amount_base_units == 20_000_000
        assert payout.status == "queued"
        assert payout.intent_fingerprint is not None
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FeePayoutOutbox)
                .where(FeePayoutOutbox.payout_id == payout.id)
            )
            == 1
        )
        outbox = await session.get(FeePayoutOutbox, payout.id)
        assert outbox is not None
        assert outbox.status == "blocked"
        assert outbox.block_reason == "treasury_funding_reconciliation_required"
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FeePayoutAuditEvent)
                .where(
                    FeePayoutAuditEvent.payout_id == payout.id,
                    FeePayoutAuditEvent.event_type == "queued",
                )
            )
            == 1
        )


@pytest.mark.asyncio
async def test_fee_accrual_survives_disabled_mainnet_payout_gate(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _seed_reserved_operation(ledger_sessions)
    async with ledger_sessions() as session:
        async with session.begin():
            mainnet = await session.scalar(
                select(SupportedNetwork)
                .where(SupportedNetwork.key == "tron_mainnet")
                .with_for_update()
            )
            assert mainnet is not None
            mainnet.is_active = True
            await _set_operation_status(session, data.operation_id, "succeeded")
            journal = await FinancialLedgerService(session).accrue_fee(
                data.operation_id,
                idempotency_key=f"disabled-mainnet-accrual-{uuid4().hex}",
            )
            mainnet.is_active = False
            await session.flush()
            assessment = await session.scalar(
                select(FeeAssessment).where(
                    FeeAssessment.operation_id == data.operation_id
                )
            )
            assert assessment is not None and assessment.status == "accrued"
            assert journal.status == "posted"
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(FeePayout)
                    .where(FeePayout.fee_assessment_id == assessment.id)
                )
                == 0
            )


@pytest.mark.asyncio
async def test_concurrent_fee_accrual_queues_one_payout(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _seed_reserved_operation(ledger_sessions)
    async with ledger_sessions() as session:
        async with session.begin():
            await _register_test_payout_destination(
                session,
                idempotency_key=f"concurrent-accrual-destination-{uuid4().hex}",
            )
    await asyncio.gather(
        _accrue_operation(ledger_sessions, data.operation_id),
        _accrue_operation(ledger_sessions, data.operation_id),
    )
    async with ledger_sessions() as session:
        assessment_id = await session.scalar(
            select(FeeAssessment.id).where(FeeAssessment.operation_id == data.operation_id)
        )
        assert assessment_id is not None
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FeePayout)
                .where(FeePayout.fee_assessment_id == assessment_id)
            )
            == 1
        )
        payout_id = await session.scalar(
            select(FeePayout.id).where(FeePayout.fee_assessment_id == assessment_id)
        )
        assert payout_id is not None
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FeePayoutOutbox)
                .where(FeePayoutOutbox.payout_id == payout_id)
            )
            == 1
        )


@pytest.mark.asyncio
async def test_fee_payout_worker_recovers_accrual_after_destination_approval(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _create_accrued_operation(ledger_sessions)
    async with ledger_sessions() as session:
        async with session.begin():
            await _register_test_payout_destination(
                session,
                idempotency_key=f"worker-recovery-destination-{uuid4().hex}",
            )

    async with ledger_sessions() as session:
        async with session.begin():
            batch = await FeePayoutCreationWorker(session).run_once()
            assert batch.inspected >= 1
            assert batch.queued == batch.inspected
            assert batch.deferred == 0

    async with ledger_sessions() as session:
        async with session.begin():
            retry = await FeePayoutCreationWorker(session).run_once()
            assert retry.inspected == 0
            assert retry.queued == 0
            assert retry.deferred == 0
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FeePayout)
                .join(
                    FeeAssessment,
                    FeeAssessment.id == FeePayout.fee_assessment_id,
                )
                .where(FeeAssessment.operation_id == data.operation_id)
            )
            == 1
        )


@pytest.mark.asyncio
async def test_fee_payout_worker_defers_without_approval_and_ignores_reversal(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _create_accrued_operation(ledger_sessions)
    async with ledger_sessions() as session:
        async with session.begin():
            deferred = await FeePayoutCreationWorker(session).run_once()
            assert deferred.inspected >= 1
            assert deferred.queued == 0
            assert deferred.deferred == deferred.inspected

    async with ledger_sessions() as session:
        async with session.begin():
            await FinancialLedgerService(session).reverse_accrual(
                data.operation_id,
                idempotency_key=f"worker-reversal-{uuid4().hex}",
            )
            after_reversal = await FeePayoutCreationWorker(session).run_once()
            assert after_reversal.inspected == 0
            assert after_reversal.queued == 0
            assert after_reversal.deferred == 0
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FeePayout)
                .join(
                    FeeAssessment,
                    FeeAssessment.id == FeePayout.fee_assessment_id,
                )
                .where(FeeAssessment.operation_id == data.operation_id)
            )
            == 0
        )


@pytest.mark.asyncio
async def test_shasta_destination_cannot_receive_mainnet_fee_payout(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _create_accrued_operation(ledger_sessions)
    async with ledger_sessions() as session:
        async with session.begin():
            await _register_test_payout_destination(
                session,
                idempotency_key=f"shasta-only-payout-destination-{uuid4().hex}",
                network_key="tron_shasta",
            )
            assessment_id = await session.scalar(
                select(FeeAssessment.id).where(
                    FeeAssessment.operation_id == data.operation_id
                )
            )
            assert assessment_id is not None
            with pytest.raises(FeePayoutDestinationUnavailable):
                await FinancialLedgerService(session).queue_fee_payout(assessment_id)
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(FeePayout)
                    .where(FeePayout.fee_assessment_id == assessment_id)
                )
                == 0
            )


@pytest.mark.asyncio
async def test_payout_and_outbox_roll_back_atomically(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _create_accrued_operation(ledger_sessions)
    async with ledger_sessions() as session:
        async with session.begin():
            await _register_test_payout_destination(
                session,
                idempotency_key=f"rollback-destination-{uuid4().hex}",
            )
            assessment_id = await session.scalar(
                select(FeeAssessment.id).where(FeeAssessment.operation_id == data.operation_id)
            )
            assert assessment_id is not None

    with pytest.raises(RuntimeError, match="rollback payout transaction"):
        async with ledger_sessions() as session:
            async with session.begin():
                await FinancialLedgerService(session).queue_fee_payout(assessment_id)
                raise RuntimeError("rollback payout transaction")

    async with ledger_sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FeePayout)
                .where(FeePayout.fee_assessment_id == assessment_id)
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FeePayoutOutbox)
                .join(FeePayout, FeePayout.id == FeePayoutOutbox.payout_id)
                .where(FeePayout.fee_assessment_id == assessment_id)
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FeePayoutAuditEvent)
                .join(FeePayout, FeePayout.id == FeePayoutAuditEvent.payout_id)
                .where(FeePayout.fee_assessment_id == assessment_id)
            )
            == 0
        )


@pytest.mark.asyncio
async def test_queued_payout_is_cancelled_during_accrual_reversal(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _create_accrued_operation(ledger_sessions)
    async with ledger_sessions() as session:
        async with session.begin():
            await _register_test_payout_destination(
                session,
                idempotency_key=f"reversal-destination-{uuid4().hex}",
            )
            assessment_id = await session.scalar(
                select(FeeAssessment.id).where(FeeAssessment.operation_id == data.operation_id)
            )
            assert assessment_id is not None
            service = FinancialLedgerService(session)
            payout = await service.queue_fee_payout(assessment_id)
            outbox = await session.get(FeePayoutOutbox, payout.id)
            assert outbox is not None
            outbox.status = "pending"
            outbox.block_reason = None
            outbox.release_evidence_hash = hashlib.sha256(
                b"isolated test-only funding evidence"
            ).hexdigest()
            reversal = await service.reverse_accrual(
                data.operation_id,
                idempotency_key="reverse-pending-payout",
            )
            assert reversal.status == "posted"
            await session.refresh(payout)
            await session.refresh(outbox)
            assert payout.status == "cancelled"
            assert outbox.status == "cancelled"

    async with ledger_sessions() as session:
        assessment = await session.scalar(
            select(FeeAssessment).where(FeeAssessment.id == assessment_id)
        )
        outbox = await session.get(FeePayoutOutbox, payout.id)
        assert assessment is not None and assessment.status == "reversed"
        assert outbox is not None and outbox.status == "cancelled"
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FeePayoutAuditEvent)
                .where(FeePayoutAuditEvent.payout_id == payout.id)
            )
            == 2
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FinancialJournal)
                .where(
                    FinancialJournal.operation_id == data.operation_id,
                    FinancialJournal.journal_type == "reversal",
                    FinancialJournal.status == "posted",
                )
            )
            == 1
        )


@pytest.mark.asyncio
async def test_failed_operation_cannot_create_fee_payout(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _seed_reserved_operation(ledger_sessions)
    async with ledger_sessions() as session:
        async with session.begin():
            await _set_operation_status(session, data.operation_id, "failed")
            await FinancialLedgerService(session).release_fee(
                data.operation_id,
                idempotency_key="release-before-payout",
            )
            assessment_id = await session.scalar(
                select(FeeAssessment.id).where(FeeAssessment.operation_id == data.operation_id)
            )
            assert assessment_id is not None
            with pytest.raises(FinancialLedgerConflict, match="accrued fee"):
                await FinancialLedgerService(session).queue_fee_payout(assessment_id)
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(FeePayout)
                    .where(FeePayout.fee_assessment_id == assessment_id)
                )
                == 0
            )


@pytest.mark.asyncio
async def test_concurrent_outbox_claims_do_not_process_one_event_twice(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _create_accrued_operation(ledger_sessions)
    async with ledger_sessions() as session:
        async with session.begin():
            await _register_test_payout_destination(
                session,
                idempotency_key=f"claim-destination-{uuid4().hex}",
            )
            assessment_id = await session.scalar(
                select(FeeAssessment.id).where(FeeAssessment.operation_id == data.operation_id)
            )
            assert assessment_id is not None
            payout = await FinancialLedgerService(session).queue_fee_payout(assessment_id)
            outbox = await session.get(FeePayoutOutbox, payout.id)
            assert outbox is not None and outbox.status == "blocked"
            outbox.status = "pending"
            outbox.block_reason = None
            outbox.release_evidence_hash = hashlib.sha256(
                b"isolated test-only funding evidence"
            ).hexdigest()

    claim_acquired = asyncio.Event()
    release_first_worker = asyncio.Event()

    async def first_worker() -> tuple[UUID, ...]:
        async with ledger_sessions() as session:
            async with session.begin():
                claimed = await FinancialLedgerService(session).claim_fee_payout_outbox(
                    worker_identity="worker-one"
                )
                claim_acquired.set()
                await release_first_worker.wait()
                return claimed

    first_task = asyncio.create_task(first_worker())
    await asyncio.wait_for(claim_acquired.wait(), timeout=10)
    try:
        async with ledger_sessions() as session:
            async with session.begin():
                second_claim = await FinancialLedgerService(session).claim_fee_payout_outbox(
                    worker_identity="worker-two"
                )
        assert payout.id not in second_claim
    finally:
        release_first_worker.set()
    first_claim = await asyncio.wait_for(first_task, timeout=10)

    assert payout.id in first_claim
    assert set(first_claim).isdisjoint(second_claim)
    async with ledger_sessions() as session:
        outbox = await session.get(FeePayoutOutbox, payout.id)
        assert outbox is not None
        assert outbox.status == "processing"
        assert outbox.lease_owner == "worker-one"
        assert outbox.attempt_count == 1


@pytest.mark.asyncio
async def test_execution_kill_switch_remains_default_deny_during_accounting(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _seed_reserved_operation(ledger_sessions)
    assert financial_execution.FINANCIAL_EXECUTION_ENABLED is False
    with pytest.raises(financial_execution.FinancialExecutionDisabledError):
        financial_execution.assert_financial_execution_allowed("test execution must stay disabled")
    async with ledger_sessions() as session:
        async with session.begin():
            ledger_before = await session.scalar(select(func.count()).select_from(LedgerEntry))
            await FinancialLedgerService(session).reserve_fee(
                data.operation_id,
                idempotency_key="kill-switch-accounting-only",
            )
            ledger_after = await session.scalar(select(func.count()).select_from(LedgerEntry))
    assert ledger_before == ledger_after


@pytest.mark.asyncio
async def test_legacy_destination_registration_cannot_bypass_two_person_approval(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with ledger_sessions() as session:
        with pytest.raises(FinancialLedgerConflict, match="two-administrator"):
            await FinancialLedgerService(session).register_bingx_payout_destination(
                address=to_base58check_address(bytes([0x41]) + bytes([1]) * 20),
                verification_evidence_hash=hashlib.sha256(b"legacy").hexdigest(),
                verified_by="caller-supplied-admin",
                idempotency_key="legacy-destination-registration",
            )


@pytest.mark.asyncio
async def test_destination_proposal_and_approvals_roll_back_with_outer_transaction(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    registration_key = f"rollback-destination-{uuid4().hex}"
    with pytest.raises(RuntimeError, match="rollback destination proposal"):
        async with ledger_sessions() as session:
            async with session.begin():
                await _register_test_payout_destination(
                    session,
                    idempotency_key=registration_key,
                )
                raise RuntimeError("rollback destination proposal")

    async with ledger_sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(BingxPayoutDestinationVersion)
                .where(
                    BingxPayoutDestinationVersion.registration_idempotency_key == registration_key
                )
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(BingxPayoutDestinationApproval)
                .join(
                    BingxPayoutDestinationVersion,
                    BingxPayoutDestinationVersion.id
                    == BingxPayoutDestinationApproval.destination_version_id,
                )
                .where(
                    BingxPayoutDestinationVersion.registration_idempotency_key == registration_key
                )
            )
            == 0
        )


@pytest.mark.asyncio
async def test_destination_approval_expiry_and_revocation_fail_closed(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with ledger_sessions() as session:
        async with session.begin():
            destination = await _register_test_payout_destination(
                session,
                idempotency_key=f"expiry-destination-{uuid4().hex}",
            )
            expired_at = datetime.now(UTC) + timedelta(hours=25)
            approvals = BingxDestinationApprovalService(session)
            with pytest.raises(
                BingxDestinationApprovalError,
                match="valid, distinct administrator approvals",
            ):
                await approvals.require_current_approvals(
                    destination,
                    now=expired_at,
                )
            proposer = await session.scalar(
                select(BingxPayoutDestinationApproval).where(
                    BingxPayoutDestinationApproval.destination_version_id == destination.id,
                    BingxPayoutDestinationApproval.approval_role == "proposer",
                )
            )
            assert proposer is not None
            suspended = await approvals.invalidate_approval(
                approval_id=proposer.id,
                actor_telegram_id=91002,
                event_type="revoked",
                reason="Test revocation after destination review",
                idempotency_key=f"revoke-{uuid4().hex}",
            )
            assert suspended.status == "suspended"
            with pytest.raises(
                BingxDestinationApprovalError,
                match="not active",
            ):
                await approvals.require_current_approvals(suspended)
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(BingxPayoutDestinationApprovalEvent)
                    .where(BingxPayoutDestinationApprovalEvent.approval_id == proposer.id)
                )
                == 1
            )


@pytest.mark.asyncio
async def test_owner_supplied_mainnet_destination_requires_two_network_bound_approvals(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    address = "TTqbzF5tbKFpWCedtzWkpFnKgKUtVCysjx"
    async with ledger_sessions() as session:
        async with session.begin():
            destination = await _register_test_payout_destination(
                session,
                idempotency_key=f"owner-supplied-mainnet-{uuid4().hex}",
                address=address,
            )
            network = await session.get(SupportedNetwork, destination.network_id)
            token = await session.get(SupportedToken, destination.asset_token_id)
            approvals = list(
                (
                    await session.scalars(
                        select(BingxPayoutDestinationApproval).where(
                            BingxPayoutDestinationApproval.destination_version_id
                            == destination.id
                        )
                    )
                ).all()
            )
            assert network is not None and network.key == "tron_mainnet"
            assert network.is_active is False and network.is_testnet is False
            assert token is not None
            assert token.symbol == "USDT" and token.is_active is False
            assert token.contract_address == TRON_MAINNET_USDT_CONTRACT
            assert destination.destination_address == address
            assert destination.status == "active"
            assert len(approvals) == 2
            assert {approval.confirmed_network for approval in approvals} == {
                "tron_mainnet"
            }
            assert {approval.confirmed_asset for approval in approvals} == {"USDT"}
            assert {
                approval.approver_telegram_id for approval in approvals
            } == {91001, 91002}


@pytest.mark.asyncio
async def test_existing_shasta_destination_approval_identity_is_preserved(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with ledger_sessions() as session:
        async with session.begin():
            destination = await _register_test_payout_destination(
                session,
                idempotency_key=f"legacy-shasta-destination-{uuid4().hex}",
                network_key="tron_shasta",
            )
            network = await session.get(SupportedNetwork, destination.network_id)
            approvals = list(
                (
                    await session.scalars(
                        select(BingxPayoutDestinationApproval).where(
                            BingxPayoutDestinationApproval.destination_version_id
                            == destination.id
                        )
                    )
                ).all()
            )
            assert network is not None and network.key == "tron_shasta"
            assert destination.status == "active"
            assert len(approvals) == 2
            assert {approval.confirmed_network for approval in approvals} == {
                "tron_shasta"
            }


@pytest.mark.asyncio
async def test_concurrent_destination_proposals_create_only_one_pending_rotation(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with ledger_sessions() as session:
        async with session.begin():
            await _register_test_payout_destination(
                session,
                idempotency_key=f"concurrent-base-{uuid4().hex}",
            )

    async def propose(seed: int, key: str) -> object:
        address = to_base58check_address(bytes([0x41]) + bytes([seed]) * 20)
        async with ledger_sessions() as session:
            async with session.begin():
                return await BingxDestinationApprovalService(session).propose(
                    address=address,
                    actor_telegram_id=91001,
                    confirmed_asset="USDT",
                    confirmed_network="tron_mainnet",
                    evidence_reference=f"isolated-concurrent-proposal:{key}",
                    reason="Concurrent proposal regression test",
                    idempotency_key=key,
                )

    results = await asyncio.gather(
        propose(20, f"proposal-one-{uuid4().hex}"),
        propose(21, f"proposal-two-{uuid4().hex}"),
        return_exceptions=True,
    )
    assert sum(not isinstance(result, BaseException) for result in results) == 1
    assert sum(isinstance(result, BingxDestinationApprovalError) for result in results) == 1
    async with ledger_sessions() as session:
        async with session.begin():
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(BingxPayoutDestinationVersion)
                    .where(
                        BingxPayoutDestinationVersion.status == "pending_approval",
                        BingxPayoutDestinationVersion.exchange == "bingx",
                    )
                )
                == 1
            )
            pending = await session.scalar(
                select(BingxPayoutDestinationVersion).where(
                    BingxPayoutDestinationVersion.status == "pending_approval",
                    BingxPayoutDestinationVersion.exchange == "bingx",
                )
            )
            assert pending is not None
            await BingxDestinationApprovalService(session).approve(
                destination_version_id=pending.id,
                actor_telegram_id=91002,
                confirmed_address=pending.destination_address,
                confirmed_asset="USDT",
                confirmed_network="tron_mainnet",
                evidence_reference=f"isolated-cleanup:{pending.id}",
                reason="Complete the winning concurrency proposal",
                idempotency_key=f"concurrent-cleanup:{pending.id}",
            )


@pytest.mark.asyncio
async def test_mainnet_payout_remains_unavailable_to_shasta_offline_loader(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _create_accrued_operation(ledger_sessions)
    async with ledger_sessions() as session:
        async with session.begin():
            await _register_test_payout_destination(
                session,
                idempotency_key=f"loader-destination-{uuid4().hex}",
            )
            assessment_id = await session.scalar(
                select(FeeAssessment.id).where(FeeAssessment.operation_id == data.operation_id)
            )
            assert assessment_id is not None
            payout = await FinancialLedgerService(session).queue_fee_payout(assessment_id)
            payout_id = payout.id

    async with ledger_sessions() as session:
        async with session.begin():
            with pytest.raises(TrustedPayoutLoadError, match="TRON Shasta"):
                await TrustedFeePayoutLoader(session).load_for_offline_validation(payout_id)


@pytest.mark.asyncio
async def test_trusted_loader_rejects_non_blocked_outbox(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _create_accrued_operation(ledger_sessions)
    async with ledger_sessions() as session:
        async with session.begin():
            await _register_test_payout_destination(
                session,
                idempotency_key=f"loader-outbox-destination-{uuid4().hex}",
            )
            assessment_id = await session.scalar(
                select(FeeAssessment.id).where(FeeAssessment.operation_id == data.operation_id)
            )
            assert assessment_id is not None
            payout = await FinancialLedgerService(session).queue_fee_payout(assessment_id)
            outbox = await session.get(FeePayoutOutbox, payout.id)
            assert outbox is not None
            outbox.status = "pending"
            outbox.block_reason = None
            outbox.release_evidence_hash = hashlib.sha256(b"test-only outbox release").hexdigest()
            payout_id = payout.id

    async with ledger_sessions() as session:
        async with session.begin():
            with pytest.raises(TrustedPayoutLoadError, match="blocked-outbox"):
                await TrustedFeePayoutLoader(session).load(payout_id)


@pytest.mark.asyncio
async def test_postgres_rejects_direct_active_destination_insertion(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with ledger_sessions() as session:
        async with session.begin():
            active = await _register_test_payout_destination(
                session,
                idempotency_key=f"direct-active-base-{uuid4().hex}",
            )
            direct_destination = BingxPayoutDestinationVersion(
                network_id=active.network_id,
                asset_token_id=active.asset_token_id,
                version_number=active.version_number + 1,
                destination_address=to_base58check_address(bytes([0x41]) + bytes([31]) * 20),
                address_fingerprint=hashlib.sha256(b"direct-insert-placeholder").hexdigest(),
                verification_evidence_hash=hashlib.sha256(b"direct-insert-evidence").hexdigest(),
                verified_by="caller-supplied",
                verified_at=datetime.now(UTC),
                status="active",
                registration_idempotency_key=f"direct-active-{uuid4().hex}",
            )
            with pytest.raises(DBAPIError):
                async with session.begin_nested():
                    session.add(direct_destination)
                    await session.flush()


@pytest.mark.asyncio
async def test_postgres_rejects_payout_fingerprint_mutation(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    data = await _create_accrued_operation(ledger_sessions)
    async with ledger_sessions() as session:
        async with session.begin():
            await _register_test_payout_destination(
                session,
                idempotency_key=f"fingerprint-destination-{uuid4().hex}",
            )
            assessment_id = await session.scalar(
                select(FeeAssessment.id).where(FeeAssessment.operation_id == data.operation_id)
            )
            assert assessment_id is not None
            payout = await FinancialLedgerService(session).queue_fee_payout(assessment_id)
            original_fingerprint = payout.intent_fingerprint
            assert original_fingerprint is not None
            with pytest.raises(DBAPIError):
                async with session.begin_nested():
                    payout.intent_fingerprint = "0" * 64
                    await session.flush()
            await session.refresh(payout)
            assert payout.intent_fingerprint == original_fingerprint


@pytest.mark.asyncio
async def test_concurrent_duplicate_destination_approvals_are_idempotent(
    ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with ledger_sessions() as session:
        async with session.begin():
            address = to_base58check_address(
                bytes([0x41]) + hashlib.sha256(uuid4().bytes).digest()[:20]
            )
            service = BingxDestinationApprovalService(session)
            destination = await service.propose(
                address=address,
                actor_telegram_id=91001,
                confirmed_asset="USDT",
                confirmed_network="tron_mainnet",
                evidence_reference=f"isolated-approval:{uuid4().hex}",
                reason="Concurrent reviewer submission test",
                idempotency_key=f"concurrent-review-proposal-{uuid4().hex}",
            )
            destination_id = destination.id

    async def approve_once() -> UUID:
        async with ledger_sessions() as session:
            async with session.begin():
                approved = await BingxDestinationApprovalService(session).approve(
                    destination_version_id=destination_id,
                    actor_telegram_id=91002,
                    confirmed_address=address,
                    confirmed_asset="USDT",
                    confirmed_network="tron_mainnet",
                    evidence_reference=f"isolated-approval:{destination_id}",
                    reason="Concurrent reviewer submission test",
                    idempotency_key=f"concurrent-review-{destination_id}",
                )
                return approved.id

    first, second = await asyncio.gather(approve_once(), approve_once())
    assert first == second == destination_id
    async with ledger_sessions() as session:
        async with session.begin():
            approval_count = await session.scalar(
                select(func.count())
                .select_from(BingxPayoutDestinationApproval)
                .where(BingxPayoutDestinationApproval.destination_version_id == destination_id)
            )
            assert approval_count == 2
            with pytest.raises(
                BingxDestinationApprovalError,
                match="not awaiting a second administrator",
            ):
                await BingxDestinationApprovalService(session).approve(
                    destination_version_id=destination_id,
                    actor_telegram_id=91002,
                    confirmed_address=address,
                    confirmed_asset="USDT",
                    confirmed_network="tron_mainnet",
                    evidence_reference=f"isolated-approval:{destination_id}",
                    reason="Second non-idempotent approval attempt",
                    idempotency_key=f"concurrent-review-different-{destination_id}",
                )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("network_key", "native_symbol"),
    (
        ("ethereum_mainnet", "ETH"),
        ("bsc_mainnet", "BNB"),
        ("polygon_mainnet", "POL"),
    ),
)
async def test_evm_mainnet_deposit_credit_and_reorg_reversal_are_idempotent(
    ledger_sessions: async_sessionmaker[AsyncSession],
    allow_financial_execution: None,
    network_key: str,
    native_symbol: str,
) -> None:
    from app.core.config import Settings
    from app.database.enums import TxDirection, TxStatus
    from app.database.models import Deposit, Transaction, WalletAddress

    async with ledger_sessions() as session:
        network = await session.scalar(
            select(SupportedNetwork).where(SupportedNetwork.key == network_key)
        )
        assert network is not None
        token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == native_symbol,
            )
        )
        assert token is not None
        previous_network_state = (network.is_active, network.confirmations)
        previous_token_state = token.is_active
        network.is_active = True
        network.confirmations = 2
        token.is_active = True

        suffix = uuid4().hex
        user = User(
            telegram_id=50_000_000_000 + int(suffix[:8], 16),
            username=f"evm_mainnet_{suffix[:12]}",
            language="en",
            status=UserStatus.ACTIVE,
        )
        wallet = Wallet(
            user=user,
            network_id=network.id,
            asset_token_id=token.id,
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
            address="0x" + suffix[:32].rjust(40, "0"),
            last_scanned_block=123,
        )
        transaction = Transaction(
            user_id=user.id,
            wallet_id=wallet.id,
            network_id=network.id,
            token_id=token.id,
            direction=TxDirection.DEPOSIT,
            status=TxStatus.CONFIRMED,
            amount=Decimal("0.25"),
            asset_symbol=native_symbol,
            from_address="0x" + ("1" * 40),
            to_address=address.address,
            tx_hash="0x" + (suffix * 2),
            block_number=123,
            block_hash=suffix[::-1] * 2,
            event_index=-1,
            confirmations=2,
        )
        session.add_all((address, transaction))
        await session.flush()
        deposit = Deposit(
            transaction_id=transaction.id,
            notified=False,
            contract_address=None,
        )
        session.add(deposit)
        await session.flush()

        ledger = FinancialLedgerService(session)
        settings = Settings(
                _env_file=None,
                TELEGRAM_BOT_TOKEN="123456789:test",
        )
        credit = await ledger.credit_evm_mainnet_deposit(
                deposit.id,
                settings=settings,
                network_key=network_key,
        )
        duplicate_credit = await ledger.credit_evm_mainnet_deposit(
                deposit.id,
                settings=settings,
                network_key=network_key,
        )
        assert duplicate_credit.id == credit.id
        assert await ledger.wallet_account_balances(wallet.id) == [
                (
                    network_key,
                    native_symbol,
                    Decimal("0.250000000000000000"),
                )
        ]

        old_block_hash = suffix[::-1] * 2
        canonical_hash = "c" * 32 + suffix
        reversal = await ledger.reverse_evm_mainnet_deposit(
                deposit.id,
                old_block_hash=old_block_hash,
                canonical_block_hash=canonical_hash,
                network_key=network_key,
        )
        duplicate_reversal = await ledger.reverse_evm_mainnet_deposit(
                deposit.id,
                old_block_hash=old_block_hash,
                canonical_block_hash=canonical_hash,
                network_key=network_key,
        )
        assert duplicate_reversal.id == reversal.id
        assert deposit.ledger_state == "reversed"
        assert transaction.status == TxStatus.FAILED
        assert await ledger.wallet_account_balances(wallet.id) == [
            (network_key, native_symbol, Decimal("0E-18"))
        ]

        network.is_active, network.confirmations = previous_network_state
        token.is_active = previous_token_state
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "succeeded",
        "transaction_status",
        "network_fee_is_actual",
        "expected_wallet_balance",
    ),
    [
        (True, "CONFIRMED", True, Decimal("0.2288")),
        (False, "FAILED", True, Decimal("0.2488")),
        (False, "PENDING", False, Decimal("0.227")),
    ],
)
async def test_ethereum_mainnet_withdrawal_settlement_accounts_for_actual_gas(
    ledger_sessions: async_sessionmaker[AsyncSession],
    allow_financial_execution: None,
    succeeded: bool,
    transaction_status: str,
    network_fee_is_actual: bool,
    expected_wallet_balance: Decimal,
) -> None:
    from app.core.config import Settings
    from app.database.enums import TxDirection, TxStatus
    from app.database.models import Deposit, Transaction, WalletAddress

    async with ledger_sessions() as session:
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
        previous_network_state = (network.is_active, network.confirmations)
        previous_eth_state = eth.is_active
        network.is_active = True
        network.confirmations = 2
        eth.is_active = True

        suffix = uuid4().hex
        user = User(
            telegram_id=60_000_000_000 + int(suffix[:8], 16),
            username=f"eth_settlement_{suffix[:12]}",
            language="en",
            status=UserStatus.ACTIVE,
        )
        wallet = Wallet(
            user=user,
            network_id=network.id,
            asset_token_id=eth.id,
            mode=WalletMode.CUSTODIAL,
            label=f"eth-settlement-{suffix[:8]}",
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
            address="0x" + suffix[:32].rjust(40, "0"),
            last_scanned_block=321,
        )
        deposit_transaction = Transaction(
            user_id=user.id,
            wallet_id=wallet.id,
            network_id=network.id,
            token_id=eth.id,
            direction=TxDirection.DEPOSIT,
            status=TxStatus.CONFIRMED,
            amount=Decimal("0.25"),
            asset_symbol="ETH",
            from_address="0x" + ("1" * 40),
            to_address=address.address,
            tx_hash="0x" + ("d" * 64),
            block_number=321,
            block_hash="e" * 64,
            event_index=-1,
            confirmations=2,
        )
        session.add_all((address, deposit_transaction))
        await session.flush()
        deposit = Deposit(
            transaction_id=deposit_transaction.id,
            notified=False,
            contract_address=None,
        )
        session.add(deposit)
        await session.flush()

        settings = Settings(
            _env_file=None,
            TELEGRAM_BOT_TOKEN="123456789:test",
        )
        ledger = FinancialLedgerService(session)
        await ledger.credit_ethereum_mainnet_deposit(deposit.id, settings=settings)

        now = datetime.now(UTC)
        quote = TransferQuote(
            user_id=user.id,
            wallet_id=wallet.id,
            operation_type="withdrawal",
            network_id=network.id,
            asset_token_id=eth.id,
            recipient_address="0x" + ("2" * 40),
            amount=Decimal("0.02"),
            recipient_amount=Decimal("0.02"),
            amount_usd=Decimal("60"),
            idempotency_key=f"eth-settlement-{suffix}",
            fee_token_id=usdt.id,
            platform_fee_amount=Decimal("0"),
            platform_fee_usd=Decimal("0"),
            network_fee_token_id=eth.id,
            estimated_network_fee=Decimal("0.001"),
            estimated_network_fee_usd=Decimal("3"),
            maximum_network_fee=Decimal("0.003"),
            maximum_network_fee_usd=Decimal("9"),
            price_provenance={},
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
            idempotency_key=f"eth-settlement-operation-{suffix}",
            status="reserved",
            review_status="approved",
        )
        session.add(operation)
        await session.flush()
        operation_id = operation.id

        wallet_account = await ledger._get_or_create_account(
            account_type="customer_wallet",
            wallet_id=wallet.id,
            network_id=network.id,
            asset_token_id=eth.id,
            token_locked=True,
        )
        reserved_account = await ledger._get_or_create_account(
            account_type="customer_reserved",
            wallet_id=wallet.id,
            network_id=network.id,
            asset_token_id=eth.id,
            token_locked=True,
        )
        assert wallet_account is not None and reserved_account is not None
        await ledger._post_journal(
            operation_id=operation.id,
            journal_type="withdrawal_reservation",
            idempotency_key=f"eth-settlement-reservation-{suffix}",
            postings=(
                (wallet_account.id, "debit", Decimal("0.023")),
                (reserved_account.id, "credit", Decimal("0.023")),
            ),
        )
        withdrawal_transaction = Transaction(
            user_id=user.id,
            wallet_id=wallet.id,
            network_id=network.id,
            token_id=eth.id,
            direction=TxDirection.WITHDRAWAL,
            status=TxStatus[transaction_status],
            amount=Decimal("0.02"),
            amount_usd=Decimal("60"),
            fee_amount=Decimal("0.0012") if network_fee_is_actual else None,
            network_fee_usd=Decimal("3"),
            network_fee_is_actual=network_fee_is_actual,
            transfer_quote_id=quote.id,
            service_fee_token_id=usdt.id,
            service_fee_amount=Decimal("0"),
            service_fee_usd=Decimal("0"),
            asset_symbol="ETH",
            from_address=address.address,
            to_address=quote.recipient_address,
            tx_hash="0x" + ("f" * 64),
            idempotency_key=f"eth-settlement-transaction-{suffix}",
        )
        session.add(withdrawal_transaction)
        await session.flush()
        execution = EthereumWithdrawalExecution(
            operation_id=operation.id,
            quote_id=quote.id,
            transaction_id=withdrawal_transaction.id,
            network_id=network.id,
            sender_address=address.address,
            chain_id=1,
            nonce=7,
            signed_transaction_hash=withdrawal_transaction.tx_hash,
            signer_id="isolated-test-signer",
            broadcast_attempt_count=1,
            broadcast_status="accepted" if network_fee_is_actual else "uncertain",
            broadcast_attempted_at=now,
            broadcast_finished_at=now,
            broadcast_start_block=321,
            broadcast_response_hash=(
                withdrawal_transaction.tx_hash if network_fee_is_actual else None
            ),
            recovery_status=(
                "pending" if network_fee_is_actual else "broadcast_uncertain"
            ),
        )
        session.add(execution)
        await session.flush()

        if network_fee_is_actual:
            await ledger.settle_reviewed_withdrawal(
                quote_id=quote.id,
                succeeded=succeeded,
            )
            await ledger.settle_reviewed_withdrawal(
                quote_id=quote.id,
                succeeded=succeeded,
            )
        else:
            with pytest.raises(
                FinancialLedgerConflict,
                match="EVM Mainnet receipt fee is not verified",
            ):
                await ledger.settle_reviewed_withdrawal(
                    quote_id=quote.id,
                    succeeded=succeeded,
                )

        balances = await ledger.wallet_account_balances(wallet.id)
        assert balances == [
            ("ethereum_mainnet", "ETH", expected_wallet_balance)
        ]
        expense_account = await ledger._get_account(
            account_type="treasury_network_expense",
            wallet_id=None,
            network_id=network.id,
            asset_token_id=eth.id,
        )
        if network_fee_is_actual:
            assert await ledger._account_balance(reserved_account.id) == Decimal("0")
            assert expense_account is not None
            assert await ledger._account_balance(expense_account.id) == Decimal("0.0012")
        else:
            assert await ledger._account_balance(reserved_account.id) == Decimal("0.023")
            assert expense_account is None
        settlement_count = await session.scalar(
            select(func.count())
            .select_from(FinancialJournal)
            .where(
                FinancialJournal.operation_id == operation_id,
                FinancialJournal.journal_type.in_(
                    ("withdrawal_settlement", "withdrawal_release")
                ),
            )
        )
        assert settlement_count == int(network_fee_is_actual)

        network.is_active, network.confirmations = previous_network_state
        eth.is_active = previous_eth_state
        await session.commit()
