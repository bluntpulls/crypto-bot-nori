from __future__ import annotations

import os
from collections.abc import AsyncIterator
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import base58
import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from tronpy.keys import to_base58check_address

import app.services.watcher_service as watcher_module
from app.blockchain.adapters.base import TxInfo
from app.core.config import Settings
from app.core.rpc_policy import TESTNET_RPC_ENDPOINTS
from app.database.enums import AssetKind, UserStatus, WalletMode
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
from app.services.financial_ledger_service import FinancialLedgerService
from app.services.watcher_service import WatcherService
from scripts.provision_isolated_test_databases import parse_runner_database_url

DATABASE_URL = os.environ.get("STAGE22_TEST_DATABASE_URL", "")


@pytest_asyncio.fixture
async def watcher_sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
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


@pytest_asyncio.fixture(autouse=True)
async def clean_watcher_test_data(
    watcher_sessions: async_sessionmaker[AsyncSession],
) -> AsyncIterator[None]:
    async def truncate_users() -> None:
        async with watcher_sessions() as session:
            async with session.begin():
                await session.execute(text("TRUNCATE TABLE users CASCADE"))

    await truncate_users()
    try:
        yield
    finally:
        await truncate_users()


class _FixtureAdapter:
    def __init__(
        self,
        *,
        network_key: str,
        chain_id: int | None,
        native_symbol: str,
        event: dict[str, object],
        finalized: bool,
    ) -> None:
        self.network_key = network_key
        self.chain_id = chain_id
        self.native_symbol = native_symbol
        self.rpc_url = TESTNET_RPC_ENDPOINTS[network_key]
        self.event = event
        self.finalized = finalized
        self.latest_block = 2
        self.send_calls = 0

    def validate_address(self, address: str) -> str:
        return address.lower() if self.network_key == "ethereum" else address

    async def verify_network_identity(self) -> None:
        return None

    async def get_latest_block(self) -> int:
        return self.latest_block

    async def get_block_number_at_or_before(
        self,
        timestamp: int,
        *,
        latest_block: int | None = None,
    ) -> int:
        assert timestamp > 0
        assert latest_block == self.latest_block
        return 0

    async def get_native_incoming(
        self,
        address: str,
        from_block: int,
        to_block: int,
    ) -> list[dict[str, object]]:
        assert from_block == 1 and to_block == self.latest_block
        assert self.validate_address(str(self.event["to"])) == self.validate_address(address)
        return [self.event]

    async def get_token_transfers(
        self,
        address: str,
        contract: str,
        from_block: int,
        to_block: int,
    ) -> list[dict[str, object]]:
        del address, contract, from_block, to_block
        return []

    async def get_transaction(self, tx_hash: str) -> TxInfo:
        assert tx_hash == self.event["tx_hash"]
        return TxInfo(
            tx_hash=tx_hash,
            status="success",
            block_number=self.event["block_number"],
            confirmations=2,
            from_address=str(self.event["from"]),
            to_address=str(self.event["to"]),
            value_wei=int(self.event["value_wei"]),
            block_hash=str(self.event["block_hash"]),
            finalized=self.finalized,
        )

    async def get_block_hash(self, block_number: int) -> str:
        assert block_number == self.event["block_number"]
        return str(self.event["block_hash"])


@pytest.mark.asyncio
async def test_testnet_watcher_credits_once_and_notifies_only_after_credit(
    watcher_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    network_specs = (
        ("ethereum", "Ethereum Sepolia", "evm", 11155111, "ETH", 18),
        ("solana", "Solana Devnet", "solana", 103, "SOL", 9),
        ("tron_shasta", "TRON Shasta", "tron", None, "TRX", 6),
    )
    suffix = uuid4().hex
    address_values = {
        "ethereum": "0x" + suffix + uuid4().hex[:8],
        "solana": base58.b58encode(uuid4().bytes + uuid4().bytes).decode(),
        "tron_shasta": to_base58check_address(
            b"\x41" + uuid4().int.to_bytes(20, "big")
        ),
    }
    value_units = {"ethereum": 10**18, "solana": 10**9, "tron_shasta": 10**6}
    addresses: dict[str, WalletAddress] = {}

    async with watcher_sessions() as session:
        user = User(
            telegram_id=2_200_000_000 + int(suffix[:8], 16),
            username=f"watcher_{suffix[:12]}",
            language="en",
            status=UserStatus.ACTIVE,
        )
        session.add(user)
        await session.flush()
        for key, name, family, chain_id, symbol, decimals in network_specs:
            network = await session.scalar(
                select(SupportedNetwork).where(SupportedNetwork.key == key)
            )
            if network is None:
                network = SupportedNetwork(
                    key=key,
                    name=name,
                    network_family=family,
                    chain_id=chain_id,
                    is_testnet=True,
                    native_symbol=symbol,
                    explorer_url="https://example.test.invalid",
                    is_active=True,
                    confirmations=2,
                )
                session.add(network)
                await session.flush()
            assert network.network_family == family
            assert network.chain_id == chain_id
            assert network.is_testnet and network.is_active
            network.confirmations = 2
            token = await session.scalar(
                select(SupportedToken).where(
                    SupportedToken.network_id == network.id,
                    SupportedToken.symbol == symbol,
                )
            )
            if token is None:
                token = SupportedToken(
                    network_id=network.id,
                    symbol=symbol,
                    name=name,
                    kind=AssetKind.NATIVE,
                    decimals=decimals,
                    is_active=True,
                )
                session.add(token)
                await session.flush()
            assert token.kind == AssetKind.NATIVE
            assert token.decimals == decimals
            wallet = Wallet(
                user_id=user.id,
                network_id=network.id,
                asset_token_id=token.id,
                mode=WalletMode.CUSTODIAL,
                encrypted_private_key=None,
                encrypted_solana_key=None,
                encrypted_tron_key=None,
                label=f"{symbol} fixture",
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
                address=address_values[key],
                last_scanned_block=0,
                deposit_scan_state=(
                    "pending_bootstrap" if key == "ethereum" else "active"
                ),
            )
            session.add(address)
            await session.flush()
            addresses[key] = address
        await session.commit()

    events: dict[str, dict[str, object]] = {}
    adapters: dict[str, _FixtureAdapter] = {}
    for spec in network_specs:
        key, chain_id, symbol = spec[0], spec[3], spec[4]
        tx_hash = uuid4().hex + uuid4().hex
        block_hash = uuid4().hex + uuid4().hex
        event: dict[str, object] = {
            "tx_hash": tx_hash,
            "block_number": 2,
            "block_hash": block_hash,
            "event_index": 0,
            "from": address_values[key],
            "to": address_values[key],
            "value_wei": 125 * value_units[key] // 100,
        }
        events[key] = event
        adapters[key] = _FixtureAdapter(
            network_key=key,
            chain_id=chain_id,
            native_symbol=symbol,
            event=event,
            finalized=key == "solana",
        )

    class _Registry:
        def get(
            self,
            network_key: str,
            chain_id: int | None,
            native_symbol: str,
        ) -> _FixtureAdapter:
            adapter = adapters[network_key]
            assert adapter.chain_id == chain_id
            assert adapter.native_symbol == native_symbol
            return adapter

    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="testnet",
        DEPLOYMENT_ENV="development",
        CUSTODIAL_ENABLED=True,
        TESTNET_FINANCIAL_EXECUTION_ENABLED=True,
        TESTNET_EXECUTION_NETWORKS="ethereum,solana,tron_shasta",
        RPC_ETHEREUM=TESTNET_RPC_ENDPOINTS["ethereum"],
        RPC_SOLANA=TESTNET_RPC_ENDPOINTS["solana"],
        TRON_SHASTA_RPC_URL=TESTNET_RPC_ENDPOINTS["tron_shasta"],
    )
    monkeypatch.setattr(watcher_module, "SessionLocal", watcher_sessions)
    watcher = WatcherService(settings, _Registry(), MagicMock())
    monkeypatch.setattr(watcher, "_fiat_values", AsyncMock(return_value=(None, None)))
    failed_notification = next(iter(events.values()))["tx_hash"]
    notification_attempts: dict[str, int] = {}

    async def notify_deposit(**payload: object) -> bool:
        tx_hash = str(payload["tx_hash"])
        notification_attempts[tx_hash] = notification_attempts.get(tx_hash, 0) + 1
        async with watcher_sessions() as session:
            row = (
                await session.execute(
                    select(Deposit, Transaction)
                    .join(Transaction, Deposit.transaction_id == Transaction.id)
                    .where(Transaction.tx_hash == tx_hash)
                )
            ).one()
            deposit = row[0]
            assert deposit.ledger_state == "credited"
            assert await session.scalar(
                select(func.count(FinancialJournal.id)).where(
                    FinancialJournal.deposit_id == deposit.id,
                    FinancialJournal.journal_type == "deposit",
                    FinancialJournal.status == "posted",
                )
            ) == 1
        return tx_hash != failed_notification or notification_attempts[tx_hash] > 1

    watcher.notify.notify_deposit = AsyncMock(side_effect=notify_deposit)

    await watcher.run_once()
    async with watcher_sessions() as session:
        rows = list(
            (
                await session.execute(
                    select(Deposit, Transaction)
                    .join(Transaction, Deposit.transaction_id == Transaction.id)
                )
            ).all()
        )
        assert len(rows) == 3
        assert all(row[1].status.value == "confirmed" for row in rows)
        assert all(row[0].ledger_state == "credited" for row in rows)
        assert all(
            row[0].notified == (row[1].tx_hash != failed_notification) for row in rows
        )
        wallet_ids = {address.wallet_id for address in addresses.values()}
        balances = await FinancialLedgerService(session).wallet_account_balances_for_wallets(
            wallet_ids
        )
        assert {
            (network_key, symbol, amount)
            for amounts in balances.values()
            for network_key, symbol, amount in amounts
        } == {
            ("ethereum", "ETH", Decimal("1.25")),
            ("solana", "SOL", Decimal("1.25")),
            ("tron_shasta", "TRX", Decimal("1.25")),
        }

    await watcher.run_once()
    async with watcher_sessions() as session:
        assert await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.journal_type == "deposit",
                FinancialJournal.status == "posted",
            )
        ) == 3
        assert await session.scalar(
            select(func.count(Deposit.id)).where(Deposit.notified.is_(False))
        ) == 0
        balances = await FinancialLedgerService(session).wallet_account_balances_for_wallets(
            {address.wallet_id for address in addresses.values()}
        )
        assert sum(
            (entry[2] for values in balances.values() for entry in values),
            Decimal("0"),
        ) == Decimal("3.75")
    assert sorted(notification_attempts.values()) == [1, 1, 2]
    assert all(adapter.send_calls == 0 for adapter in adapters.values())
