from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from decimal import Decimal

import base58
import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import Settings
from app.database.enums import AssetKind, TxDirection, TxStatus, UserStatus, WalletMode
from app.database.models import (
    Deposit,
    FinancialJournal,
    SupportedNetwork,
    SupportedToken,
    Transaction,
    User,
    Wallet,
    WalletAddress,
)
from app.services.financial_ledger_service import (
    FinancialLedgerConflict,
    FinancialLedgerService,
)
from scripts.provision_isolated_test_databases import parse_runner_database_url

DATABASE_URL = os.environ.get("STAGE22_TEST_DATABASE_URL", "")


@pytest_asyncio.fixture
async def testnet_ledger_sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    if not DATABASE_URL:
        pytest.skip(
            "Set STAGE22_TEST_DATABASE_URL to an isolated local PostgreSQL test database"
        )
    try:
        parse_runner_database_url(
            DATABASE_URL,
            "stage22_test",
            expected_port=int(os.environ.get("NORIX_TEST_DATABASE_PORT", "55433")),
        )
    except ValueError as exc:
        pytest.fail(str(exc))
    engine = create_async_engine(DATABASE_URL, pool_pre_ping=True)
    try:
        async with engine.connect() as connection:
            revision = await connection.scalar(text("SELECT version_num FROM alembic_version"))
            owner = await connection.scalar(
                text(
                    "SELECT pg_get_userbyid(datdba) FROM pg_database "
                    "WHERE datname = current_database()"
                )
            )
            if owner != "norix_test_runner":
                pytest.fail("Stage22 test database owner is not norix_test_runner")
            if revision != "0073_ethereum_mainnet_usdt_identity":
                pytest.fail(
                    "Expected PostgreSQL at revision 0073_ethereum_mainnet_usdt_identity, "
                    f"found {revision!r}"
                )
        yield async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    finally:
        await engine.dispose()


def _execution_settings() -> Settings:
    return Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="testnet",
        DEPLOYMENT_ENV="development",
        CUSTODIAL_ENABLED=True,
        TESTNET_FINANCIAL_EXECUTION_ENABLED=True,
        TESTNET_EXECUTION_NETWORKS="tron_shasta",
        TRON_SHASTA_RPC_URL="https://api.shasta.trongrid.io",
    )


def _solana_execution_settings() -> Settings:
    return Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="testnet",
        DEPLOYMENT_ENV="development",
        CUSTODIAL_ENABLED=True,
        TESTNET_FINANCIAL_EXECUTION_ENABLED=True,
        TESTNET_EXECUTION_NETWORKS="solana",
        RPC_SOLANA="https://api.devnet.solana.com",
    )


async def _create_test_deposit(
    session: AsyncSession,
    *,
    user: User,
    wallet: Wallet,
    address: WalletAddress,
    network: SupportedNetwork,
    token: SupportedToken,
    tx_hash: str,
    block_hash: str,
    event_index: int,
    amount: Decimal,
) -> Deposit:
    transaction = Transaction(
        user_id=user.id,
        wallet_id=wallet.id,
        network_id=network.id,
        token_id=token.id,
        direction=TxDirection.DEPOSIT,
        status=TxStatus.CONFIRMED,
        amount=amount,
        asset_symbol=token.symbol,
        from_address="T" + uuid.uuid4().hex[:33],
        to_address=address.address,
        tx_hash=tx_hash,
        block_number=123,
        block_hash=block_hash,
        event_index=event_index,
        confirmations=network.confirmations,
    )
    session.add(transaction)
    await session.flush()
    deposit = Deposit(
        transaction_id=transaction.id,
        notified=False,
        contract_address=None,
    )
    session.add(deposit)
    await session.flush()
    return deposit


@pytest.mark.asyncio
async def test_testnet_deposit_credit_is_atomic_idempotent_and_reversible(
    testnet_ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with testnet_ledger_sessions() as session:
        network = await session.scalar(
            select(SupportedNetwork).where(SupportedNetwork.key == "tron_shasta")
        )
        if network is None:
            network = SupportedNetwork(
                key="tron_shasta",
                name="TRON Shasta",
                network_family="tron",
                chain_id=None,
                is_testnet=True,
                native_symbol="TRX",
                explorer_url="https://shasta.tronscan.org",
                is_active=True,
                confirmations=1,
            )
            session.add(network)
            await session.flush()
        assert network.is_testnet and network.is_active
        assert network.network_family == "tron"

        token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "TRX",
            )
        )
        if token is None:
            token = SupportedToken(
                network_id=network.id,
                symbol="TRX",
                name="Test TRX",
                kind=AssetKind.NATIVE,
                decimals=6,
                is_active=True,
            )
            session.add(token)
            await session.flush()
        assert token.kind == AssetKind.NATIVE
        assert token.decimals == 6

        suffix = uuid.uuid4().hex
        user = User(
            telegram_id=2_000_000_000 + int(suffix[:8], 16),
            username=f"ledger_{suffix[:12]}",
            language="en",
            status=UserStatus.ACTIVE,
        )
        session.add(user)
        await session.flush()
        wallet = Wallet(
            user_id=user.id,
            network_id=network.id,
            asset_token_id=token.id,
            mode=WalletMode.CUSTODIAL,
            encrypted_private_key=None,
            encrypted_solana_key=None,
            encrypted_tron_key=None,
            label=f"test {suffix[:8]}",
            status="active",
            wallet_type="custodial",
            is_selected=False,
            is_active=True,
        )
        session.add(wallet)
        await session.flush()
        address = WalletAddress(
            wallet_id=wallet.id,
            network_id=network.id,
            address="T" + suffix[:33],
            last_scanned_block=123,
        )
        session.add(address)
        await session.flush()
        tx_hash = ("a" + suffix).ljust(64, "0")
        block_hash = ("b" + suffix).ljust(64, "0")
        first = await _create_test_deposit(
            session,
            user=user,
            wallet=wallet,
            address=address,
            network=network,
            token=token,
            tx_hash=tx_hash,
            block_hash=block_hash,
            event_index=0,
            amount=Decimal("1.25"),
        )
        second = await _create_test_deposit(
            session,
            user=user,
            wallet=wallet,
            address=address,
            network=network,
            token=token,
            tx_hash=tx_hash,
            block_hash=block_hash,
            event_index=1,
            amount=Decimal("0.5"),
        )
        invalid = await _create_test_deposit(
            session,
            user=user,
            wallet=wallet,
            address=address,
            network=network,
            token=token,
            tx_hash=("c" + suffix).ljust(64, "0"),
            block_hash=("d" + suffix).ljust(64, "0"),
            event_index=0,
            amount=Decimal("0.0000001"),
        )
        await session.commit()

        ledger = FinancialLedgerService(session)
        settings = _execution_settings()
        first_journal = await ledger.credit_testnet_deposit(first.id, settings=settings)
        replay_journal = await ledger.credit_testnet_deposit(first.id, settings=settings)
        second_journal = await ledger.credit_testnet_deposit(second.id, settings=settings)
        await session.commit()

        assert replay_journal.id == first_journal.id
        assert first_journal.id != second_journal.id
        assert await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.deposit_id == first.id,
                FinancialJournal.journal_type == "deposit",
            )
        ) == 1
        balances = await ledger.wallet_account_balances(wallet.id)
        assert balances == [("tron_shasta", "TRX", Decimal("1.75"))]

        with pytest.raises(FinancialLedgerConflict):
            await ledger.credit_testnet_deposit(invalid.id, settings=settings)
        await session.commit()
        assert await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.deposit_id == invalid.id
            )
        ) == 0
        assert invalid.ledger_state == "pending"

        reversal = await ledger.reverse_testnet_deposit(
            first.id,
            settings=settings,
            old_block_hash=block_hash,
            canonical_block_hash=("e" + suffix).ljust(64, "0"),
        )
        repeated_reversal = await ledger.reverse_testnet_deposit(
            first.id,
            settings=settings,
            old_block_hash=block_hash,
            canonical_block_hash=("e" + suffix).ljust(64, "0"),
        )
        await session.commit()

        assert repeated_reversal.id == reversal.id
        balances = await ledger.wallet_account_balances(wallet.id)
        assert balances == [("tron_shasta", "TRX", Decimal("0.5"))]


@pytest.mark.asyncio
async def test_solana_testnet_deposit_credit_is_idempotent_and_reversible(
    testnet_ledger_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with testnet_ledger_sessions() as session:
        network = await session.scalar(
            select(SupportedNetwork).where(SupportedNetwork.key == "solana")
        )
        if network is None:
            network = SupportedNetwork(
                key="solana",
                name="Solana Devnet",
                network_family="solana",
                chain_id=103,
                is_testnet=True,
                native_symbol="SOL",
                explorer_url="https://solscan.io/?cluster=devnet",
                is_active=True,
                confirmations=32,
            )
            session.add(network)
            await session.flush()
        assert network.network_family == "solana"
        assert network.is_testnet and network.is_active
        assert network.chain_id == 103

        token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "SOL",
            )
        )
        if token is None:
            token = SupportedToken(
                network_id=network.id,
                symbol="SOL",
                name="Solana",
                kind=AssetKind.NATIVE,
                decimals=9,
                is_active=True,
            )
            session.add(token)
            await session.flush()
        assert token.kind == AssetKind.NATIVE
        assert token.decimals == 9

        suffix = uuid.uuid4().hex
        address_value = base58.b58encode(bytes.fromhex(suffix * 2)).decode()
        user = User(
            telegram_id=2_100_000_000 + int(suffix[:8], 16),
            username=f"sol_ledger_{suffix[:12]}",
            language="en",
            status=UserStatus.ACTIVE,
        )
        session.add(user)
        await session.flush()
        wallet = Wallet(
            user_id=user.id,
            network_id=network.id,
            asset_token_id=token.id,
            mode=WalletMode.CUSTODIAL,
            encrypted_private_key=None,
            encrypted_solana_key=None,
            encrypted_tron_key=None,
            label=f"test SOL {suffix[:8]}",
            status="active",
            wallet_type="custodial",
            is_selected=False,
            is_active=True,
        )
        session.add(wallet)
        await session.flush()
        address = WalletAddress(
            wallet_id=wallet.id,
            network_id=network.id,
            address=address_value,
            last_scanned_block=123,
        )
        session.add(address)
        await session.flush()
        tx_hash = base58.b58encode(bytes.fromhex(suffix * 2)).decode()
        block_hash = ("a" + suffix).ljust(64, "0")
        deposit = await _create_test_deposit(
            session,
            user=user,
            wallet=wallet,
            address=address,
            network=network,
            token=token,
            tx_hash=tx_hash,
            block_hash=block_hash,
            event_index=-1,
            amount=Decimal("1.25"),
        )
        await session.commit()

        ledger = FinancialLedgerService(session)
        settings = _solana_execution_settings()
        credited = await ledger.credit_testnet_deposit(
            deposit.id,
            settings=settings,
        )
        replay = await ledger.credit_testnet_deposit(
            deposit.id,
            settings=settings,
        )
        await session.commit()

        assert replay.id == credited.id
        assert await ledger.wallet_account_balances(wallet.id) == [
            ("solana", "SOL", Decimal("1.25"))
        ]

        canonical_block_hash = ("b" + suffix).ljust(64, "0")
        reversal = await ledger.reverse_testnet_deposit(
            deposit.id,
            settings=settings,
            old_block_hash=block_hash,
            canonical_block_hash=canonical_block_hash,
        )
        repeated_reversal = await ledger.reverse_testnet_deposit(
            deposit.id,
            settings=settings,
            old_block_hash=block_hash,
            canonical_block_hash=canonical_block_hash,
        )
        await session.commit()

        assert repeated_reversal.id == reversal.id
        assert await ledger.wallet_account_balances(wallet.id) == [
            ("solana", "SOL", Decimal("0"))
        ]
