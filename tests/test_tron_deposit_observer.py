from __future__ import annotations

import asyncio
import hashlib
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from tronpy.keys import to_base58check_address, to_raw_address

from app.blockchain.adapters.tron_mainnet_readonly import (
    TRC20_TRANSFER_TOPIC,
    TronBlock,
    TronBlockTransaction,
    TronLog,
    TronMainnetReadOnlyProvider,
    TronNativeTransfer,
    TronProviderError,
    TronTransactionInfo,
)
from app.core.logging import get_logger
from app.core.tron_mainnet import TRON_MAINNET_USDT_CONTRACT
from app.database.enums import WalletMode
from app.database.models import (
    FinancialJournal,
    FinancialPosting,
    SupportedNetwork,
    SupportedToken,
    TronDepositObservation,
    TronDepositScanCursor,
    User,
    Wallet,
    WalletAddress,
)
from app.services.financial_ledger_service import FinancialLedgerService
from app.services.tron_deposit_credit_dispatcher import (
    TronDepositCreditDispatcher,
)
from app.services.tron_deposit_observer import (
    TronDepositConflict,
    TronDepositObserver,
)
from scripts.provision_isolated_test_databases import parse_runner_database_url

DATABASE_URL = os.environ.get("STAGE_3_3_TEST_DATABASE_URL", "")
PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
async def deposit_sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    if not DATABASE_URL:
        pytest.skip("Set STAGE_3_3_TEST_DATABASE_URL to isolated Stage 3.3 PostgreSQL")
    try:
        parse_runner_database_url(
            DATABASE_URL,
            "stage33_test_nori_r2",
            expected_port=int(os.environ.get("NORIX_TEST_DATABASE_PORT", "55433")),
        )
    except ValueError as exc:
        pytest.fail(str(exc))
    engine = create_async_engine(DATABASE_URL, poolclass=NullPool)
    async with engine.connect() as connection:
        revision = await connection.scalar(text("SELECT version_num FROM alembic_version"))
        owner = await connection.scalar(
            text(
                "SELECT pg_get_userbyid(datdba) FROM pg_database "
                "WHERE datname = current_database()"
            )
        )
        if owner != "norix_test_runner":
            pytest.fail("Stage33 test database owner is not norix_test_runner")
        if revision != "0080_ledger_status_nonce_lock":
            pytest.fail(
                "Expected schema 0080_ledger_status_nonce_lock, "
                f"found {revision!r}"
            )
    sessions = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    yield sessions
    await engine.dispose()


@pytest.fixture(autouse=True)
async def clean_observer_test_data(
    deposit_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with deposit_sessions() as session:
        async with session.begin():
            await session.execute(text("TRUNCATE TABLE users CASCADE"))


class _ProviderPair:
    def __init__(
        self,
        *,
        full_head: TronBlock,
        solidified_head: TronBlock,
        full_blocks: dict[int, TronBlock],
        solidified_blocks: dict[int, TronBlock],
        transaction_info: TronTransactionInfo | dict[str, TronTransactionInfo],
    ) -> None:
        self.primary = TronMainnetReadOnlyProvider(
            provider_id="test-primary",
            endpoint="https://primary.test.invalid",
        )
        self.secondary = TronMainnetReadOnlyProvider(
            provider_id="test-secondary",
            endpoint="https://secondary.test.invalid",
        )
        self.full_head = full_head
        self.solidified_head = solidified_head
        self.full_blocks = full_blocks
        self.solidified_blocks = solidified_blocks
        self.transaction_info = transaction_info

    async def get_head(self, *, solidified: bool) -> TronBlock:
        await asyncio.sleep(0)
        return self.solidified_head if solidified else self.full_head

    async def get_block(self, number: int, *, solidified: bool = False) -> TronBlock:
        blocks = self.solidified_blocks if solidified else self.full_blocks
        return blocks[number]

    async def get_transaction_info(
        self,
        transaction_hash: str,
        *,
        solidified: bool = False,
    ) -> TronTransactionInfo:
        del solidified
        if isinstance(self.transaction_info, dict):
            return self.transaction_info[transaction_hash]
        return self.transaction_info


def _address(index: int) -> str:
    return to_base58check_address(b"\x41" + index.to_bytes(20, "big"))


def _topic_address(address: str) -> str:
    return "00" * 12 + to_raw_address(address)[1:].hex()


def _provider_pair(recipient: str) -> _ProviderPair:
    transaction_hash = hashlib.sha256(recipient.encode("ascii")).hexdigest()
    block_zero = TronBlock(0, "0" * 64, ())
    block_one = TronBlock(
        1,
        "1" * 64,
        (
            TronBlockTransaction(
                transaction_hash,
                (TRON_MAINNET_USDT_CONTRACT,),
            ),
        ),
        parent_hash=block_zero.block_id,
    )
    log = TronLog(
        address=to_raw_address(TRON_MAINNET_USDT_CONTRACT)[1:].hex(),
        topics=(
            TRC20_TRANSFER_TOPIC,
            _topic_address(_address(777)),
            _topic_address(recipient),
        ),
        data=(50_000_000).to_bytes(32, "big").hex(),
        index=0,
    )
    info = TronTransactionInfo(
        transaction_hash=transaction_hash,
        block_number=1,
        contract_address=TRON_MAINNET_USDT_CONTRACT,
        succeeded=True,
        logs=(log,),
    )
    return _ProviderPair(
        full_head=block_one,
        solidified_head=block_zero,
        full_blocks={0: block_zero, 1: block_one},
        solidified_blocks={0: block_zero},
        transaction_info=info,
    )


def _native_provider_pair(recipient: str) -> _ProviderPair:
    transaction_hash = hashlib.sha256(
        f"native:{recipient}".encode("ascii")
    ).hexdigest()
    block_zero = TronBlock(0, "0" * 64, ())
    transfer = TronNativeTransfer(
        contract_index=0,
        owner_address=_address(777),
        recipient_address=recipient,
        amount_sun=1_250_000,
    )
    block_one = TronBlock(
        1,
        "1" * 64,
        (
            TronBlockTransaction(
                transaction_hash,
                (),
                native_transfers=(transfer,),
            ),
        ),
        parent_hash=block_zero.block_id,
    )
    info = TronTransactionInfo(
        transaction_hash=transaction_hash,
        block_number=1,
        contract_address=None,
        succeeded=True,
        logs=(),
    )
    return _ProviderPair(
        full_head=block_one,
        solidified_head=block_zero,
        full_blocks={0: block_zero, 1: block_one},
        solidified_blocks={0: block_zero, 1: block_one},
        transaction_info=info,
    )


async def _create_wallet_address(
    sessions: async_sessionmaker[AsyncSession],
) -> tuple[int, str]:
    async with sessions() as session:
        async with session.begin():
            network = await session.scalar(
                select(SupportedNetwork).where(SupportedNetwork.key == "tron_mainnet")
            )
            token = await session.scalar(
                select(SupportedToken).where(
                    SupportedToken.network_id == network.id,
                    SupportedToken.symbol == "USDT",
                )
            )
            assert network is not None
            assert token is not None
            network.confirmations = 1
            user = User(telegram_id=uuid4().int % (2**63 - 1))
            session.add(user)
            await session.flush()
            wallet = Wallet(user_id=user.id, mode=WalletMode.CUSTODIAL)
            session.add(wallet)
            await session.flush()
            address_value = _address(uuid4().int % (2**159))
            address = WalletAddress(
                wallet_id=wallet.id,
                network_id=network.id,
                address=address_value,
            )
            session.add(address)
            await session.flush()
            return address.id, address_value


@pytest.mark.asyncio
async def test_pending_deposit_resumes_confirms_and_credits_exactly_once(
    deposit_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wallet_address_id, recipient = await _create_wallet_address(deposit_sessions)
    providers = _provider_pair(recipient)

    async with deposit_sessions() as session:
        async with session.begin():
            first = await TronDepositObserver(session, providers).scan_address(
                wallet_address_id,
                batch_size=2,
            )
            assert first.observations_created == 1
            assert first.observations_confirmed == 0

    async with deposit_sessions() as session:
        observation = await session.scalar(
            select(TronDepositObservation).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        )
        assert observation is not None
        assert observation.state == "PENDING_CONFIRMATIONS"
        assert observation.amount_base_units == 50_000_000
        assert await session.scalar(
            select(TronDepositScanCursor.next_block_number).where(
                TronDepositScanCursor.wallet_address_id == wallet_address_id
            )
        ) == 2
        assert await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.deposit_observation_id == observation.id
            )
        ) == 0

    providers.solidified_head = providers.full_head
    providers.solidified_blocks[1] = providers.full_blocks[1]
    async with deposit_sessions() as session:
        async with session.begin():
            resumed = await TronDepositObserver(session, providers).scan_address(
                wallet_address_id
            )
            assert resumed.observations_confirmed == 1

    monkeypatch.setattr(
        "app.services.financial_ledger_service.financial_execution.assert_financial_execution_allowed",
        lambda _operation: None,
    )

    async def credit_once() -> None:
        await TronDepositCreditDispatcher(
            deposit_sessions,
            logger=get_logger("test.tron_deposit_credit"),
        ).run_once()

    await asyncio.gather(credit_once(), credit_once())
    async with deposit_sessions() as session:
        observation = await session.scalar(
            select(TronDepositObservation).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        )
        assert observation is not None
        assert observation.state == "CREDITED"
        assert await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.deposit_observation_id == observation.id,
                FinancialJournal.journal_type == "deposit",
                FinancialJournal.status == "posted",
            )
        ) == 1
        assert await session.scalar(
            select(func.count(FinancialPosting.id))
            .join(FinancialJournal, FinancialJournal.id == FinancialPosting.journal_id)
            .where(FinancialJournal.deposit_observation_id == observation.id)
        ) == 2

    changed_block = TronBlock(
        number=1,
        block_id="2" * 64,
        transactions=providers.full_blocks[1].transactions,
    )
    providers.full_blocks[1] = changed_block
    providers.full_head = changed_block
    async with deposit_sessions() as session:
        async with session.begin():
            reorg = await TronDepositObserver(session, providers).scan_address(
                wallet_address_id
            )
            assert reorg.requires_review
            assert reorg.observations_reorged == 1

    for reviewer, evidence_hash in (
        ("reviewer-one", "a" * 64),
        ("reviewer-two", "c" * 64),
    ):
        async with deposit_sessions() as session:
            async with session.begin():
                await TronDepositObserver(session, providers).record_manual_review(
                    observation.id,
                    reviewer=reviewer,
                    evidence_hash=evidence_hash,
                )

    async with deposit_sessions() as session:
        async with session.begin():
            reversal = await FinancialLedgerService(session).reverse_tron_deposit(
                observation.id
            )
            assert reversal is not None

    async with deposit_sessions() as session:
        observation = await session.scalar(
            select(TronDepositObservation).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        )
        assert observation is not None
        assert observation.state == "REVERSED"
        assert await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.deposit_observation_id == observation.id,
                FinancialJournal.journal_type.in_(("deposit", "deposit_reversal")),
                FinancialJournal.status == "posted",
            )
        ) == 2
    async with deposit_sessions() as session:
        async with session.begin():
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
    environment = os.environ.copy()
    environment["DATABASE_URL"] = DATABASE_URL
    downgrade = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "downgrade",
            "0026_tron_mainnet_identity",
        ],
        cwd=PROJECT_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert downgrade.returncode != 0
    assert "Hashed payment-check passwords cannot be restored to plaintext" in (
        downgrade.stderr
    )
    async with deposit_sessions() as session:
        assert await session.scalar(
            text("SELECT version_num FROM alembic_version")
        ) == "0080_ledger_status_nonce_lock"


@pytest.mark.asyncio
async def test_checkpoint_reorganization_freezes_address_for_review(
    deposit_sessions: async_sessionmaker[AsyncSession],
) -> None:
    wallet_address_id, recipient = await _create_wallet_address(deposit_sessions)
    providers = _provider_pair(recipient)
    async with deposit_sessions() as session:
        async with session.begin():
            await TronDepositObserver(session, providers).scan_address(
                wallet_address_id,
                batch_size=2,
            )

    old_block = providers.full_blocks[1]
    changed_block = TronBlock(
        number=1,
        block_id="2" * 64,
        transactions=old_block.transactions,
    )
    providers.full_blocks[1] = changed_block
    providers.full_head = changed_block
    async with deposit_sessions() as session:
        async with session.begin():
            result = await TronDepositObserver(session, providers).scan_address(
                wallet_address_id
            )
            assert result.requires_review
            assert result.observations_reorged == 1

    async with deposit_sessions() as session:
        observation = await session.scalar(
            select(TronDepositObservation).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        )
        cursor = await session.get(TronDepositScanCursor, wallet_address_id)
        assert observation is not None
        assert observation.state == "REORG_DETECTED"
        assert cursor is not None and cursor.requires_review
        observation_id = observation.id

    for reviewer, evidence_hash in (
        ("reviewer-three", "d" * 64),
        ("reviewer-four", "e" * 64),
    ):
        async with deposit_sessions() as session:
            async with session.begin():
                await TronDepositObserver(session, providers).record_manual_review(
                    observation_id,
                    reviewer=reviewer,
                    evidence_hash=evidence_hash,
                )

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            "app.services.financial_ledger_service.financial_execution.assert_financial_execution_allowed",
            lambda _operation: None,
        )
        async with deposit_sessions() as session:
            async with session.begin():
                assert (
                    await FinancialLedgerService(session).reverse_tron_deposit(
                        observation_id
                    )
                    is None
                )


@pytest.mark.asyncio
async def test_native_trx_requires_finality_credits_once_and_reverses_reorg_safely(
    deposit_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wallet_address_id, recipient = await _create_wallet_address(deposit_sessions)
    providers = _native_provider_pair(recipient)
    async with deposit_sessions() as session:
        async with session.begin():
            network = await session.scalar(
                select(SupportedNetwork).where(SupportedNetwork.key == "tron_mainnet")
            )
            assert network is not None
            network.confirmations = 2

    async with deposit_sessions() as session:
        async with session.begin():
            first = await TronDepositObserver(session, providers).scan_address(
                wallet_address_id,
                batch_size=2,
            )
            assert first.observations_created == 1
            assert first.observations_confirmed == 0

    async with deposit_sessions() as session:
        observation = await session.scalar(
            select(TronDepositObservation).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        )
        assert observation is not None
        assert observation.token_contract_address == "native"
        assert observation.event_topic == "native-transfer"
        assert observation.amount_base_units == 1_250_000
        assert observation.state == "PENDING_CONFIRMATIONS"

    block_two = TronBlock(
        2,
        "2" * 64,
        (),
        parent_hash=providers.full_blocks[1].block_id,
    )
    providers.full_blocks[2] = block_two
    providers.solidified_blocks[2] = block_two
    providers.full_head = block_two
    providers.solidified_head = block_two
    async with deposit_sessions() as session:
        async with session.begin():
            resumed = await TronDepositObserver(session, providers).scan_address(
                wallet_address_id,
            )
            assert resumed.observations_confirmed == 1

    monkeypatch.setattr(
        "app.services.financial_ledger_service.financial_execution.assert_financial_execution_allowed",
        lambda _operation: None,
    )
    dispatcher = TronDepositCreditDispatcher(
        deposit_sessions,
        logger=get_logger("test.tron_native_deposit"),
    )
    await dispatcher.run_once()
    await dispatcher.run_once()

    async with deposit_sessions() as session:
        observation = await session.scalar(
            select(TronDepositObservation).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        )
        assert observation is not None
        assert observation.state == "CREDITED"
        assert observation.confirmations == 2
        assert await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.deposit_observation_id == observation.id,
                FinancialJournal.journal_type == "deposit",
                FinancialJournal.status == "posted",
            )
        ) == 1
        observation_id = observation.id

    providers.solidified_blocks[1] = TronBlock(
        1,
        "a" * 64,
        (),
        parent_hash=providers.solidified_blocks[0].block_id,
    )
    async with deposit_sessions() as session:
        async with session.begin():
            reorg = await TronDepositObserver(session, providers).scan_address(
                wallet_address_id,
            )
            assert reorg.requires_review
            assert reorg.observations_reorged == 1

    reversal_cycle = await dispatcher.run_once()
    assert reversal_cycle.review_required == 0
    async with deposit_sessions() as session:
        observation = await session.get(TronDepositObservation, observation_id)
        assert observation is not None
        assert observation.state == "REVERSED"
        assert await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.deposit_observation_id == observation_id,
                FinancialJournal.journal_type == "deposit_reversal",
                FinancialJournal.status == "posted",
            )
        ) == 1


@pytest.mark.asyncio
async def test_concurrent_scans_cannot_duplicate_events_or_advance_twice(
    deposit_sessions: async_sessionmaker[AsyncSession],
) -> None:
    wallet_address_id, recipient = await _create_wallet_address(deposit_sessions)
    providers = _provider_pair(recipient)

    async def scan_once() -> None:
        try:
            async with deposit_sessions() as session:
                async with session.begin():
                    await TronDepositObserver(session, providers).scan_address(
                        wallet_address_id,
                        batch_size=2,
                    )
        except TronDepositConflict:
            return

    await asyncio.gather(scan_once(), scan_once())
    async with deposit_sessions() as session:
        assert await session.scalar(
            select(func.count(TronDepositObservation.id)).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        ) == 1
        assert await session.scalar(
            select(TronDepositScanCursor.next_block_number).where(
                TronDepositScanCursor.wallet_address_id == wallet_address_id
            )
        ) == 2


@pytest.mark.asyncio
async def test_missing_provider_data_does_not_persist_or_advance_checkpoint(
    deposit_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wallet_address_id, recipient = await _create_wallet_address(deposit_sessions)
    providers = _provider_pair(recipient)

    async def unavailable(*_args: object, **_kwargs: object) -> TronBlock:
        raise TronProviderError("mock provider unavailable")

    monkeypatch.setattr(providers, "get_block", unavailable)
    async with deposit_sessions() as session:
        with pytest.raises(TronProviderError, match="mock provider unavailable"):
            async with session.begin():
                await TronDepositObserver(session, providers).scan_address(
                    wallet_address_id,
                    batch_size=2,
                )

    async with deposit_sessions() as session:
        assert await session.get(TronDepositScanCursor, wallet_address_id) is None
        assert await session.scalar(
            select(func.count(TronDepositObservation.id)).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        ) == 0


@pytest.mark.asyncio
async def test_parent_hash_mismatch_does_not_advance_the_durable_cursor(
    deposit_sessions: async_sessionmaker[AsyncSession],
) -> None:
    wallet_address_id, recipient = await _create_wallet_address(deposit_sessions)
    providers = _provider_pair(recipient)
    malformed_block = replace(providers.full_blocks[1], parent_hash="f" * 64)
    providers.full_blocks[1] = malformed_block
    providers.full_head = malformed_block

    async with deposit_sessions() as session:
        with pytest.raises(TronProviderError, match="parent hash"):
            async with session.begin():
                await TronDepositObserver(session, providers).scan_address(
                    wallet_address_id,
                    batch_size=2,
                )

    async with deposit_sessions() as session:
        assert await session.get(TronDepositScanCursor, wallet_address_id) is None
        assert await session.scalar(
            select(func.count(TronDepositObservation.id)).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        ) == 0


@pytest.mark.asyncio
async def test_failed_native_transaction_is_not_recorded_as_a_deposit(
    deposit_sessions: async_sessionmaker[AsyncSession],
) -> None:
    wallet_address_id, recipient = await _create_wallet_address(deposit_sessions)
    providers = _native_provider_pair(recipient)
    assert isinstance(providers.transaction_info, TronTransactionInfo)
    providers.transaction_info = replace(providers.transaction_info, succeeded=False)

    async with deposit_sessions() as session:
        async with session.begin():
            result = await TronDepositObserver(session, providers).scan_address(
                wallet_address_id,
                batch_size=2,
            )
            assert result.observations_created == 0

    async with deposit_sessions() as session:
        assert await session.scalar(
            select(func.count(TronDepositObservation.id)).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        ) == 0


@pytest.mark.asyncio
async def test_transaction_pages_persist_all_events_before_advancing_cursor(
    deposit_sessions: async_sessionmaker[AsyncSession],
) -> None:
    wallet_address_id, recipient = await _create_wallet_address(deposit_sessions)
    providers = _provider_pair(recipient)
    original_block = providers.full_blocks[1]
    original_info = providers.transaction_info
    assert isinstance(original_info, TronTransactionInfo)
    second_hash = hashlib.sha256(f"second:{recipient}".encode("ascii")).hexdigest()
    second_info = replace(original_info, transaction_hash=second_hash)
    providers.full_blocks[1] = TronBlock(
        number=1,
        block_id=original_block.block_id,
        transactions=original_block.transactions
        + (
            TronBlockTransaction(
                second_hash,
                (TRON_MAINNET_USDT_CONTRACT,),
            ),
        ),
        parent_hash=original_block.parent_hash,
    )
    providers.transaction_info = {
        original_info.transaction_hash: original_info,
        second_hash: second_info,
    }

    async with deposit_sessions() as session:
        async with session.begin():
            result = await TronDepositObserver(session, providers).scan_address(
                wallet_address_id,
                batch_size=2,
                transaction_page_size=1,
            )
            assert result.observations_created == 2

    async with deposit_sessions() as session:
        assert await session.scalar(
            select(func.count(TronDepositObservation.id)).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        ) == 2
        assert await session.scalar(
            select(TronDepositScanCursor.next_block_number).where(
                TronDepositScanCursor.wallet_address_id == wallet_address_id
            )
        ) == 2


@pytest.mark.asyncio
async def test_partial_block_range_failure_is_rescanned_from_committed_cursor(
    deposit_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wallet_address_id, recipient = await _create_wallet_address(deposit_sessions)
    providers = _provider_pair(recipient)
    original_get_block = providers.get_block
    failed = False

    async def fail_after_first_block(
        number: int,
        *,
        solidified: bool = False,
    ) -> TronBlock:
        nonlocal failed
        if number == 1 and not solidified and not failed:
            failed = True
            raise TronProviderError("mock interrupted range")
        return await original_get_block(number, solidified=solidified)

    monkeypatch.setattr(providers, "get_block", fail_after_first_block)
    async with deposit_sessions() as session:
        with pytest.raises(TronProviderError, match="mock interrupted range"):
            async with session.begin():
                await TronDepositObserver(session, providers).scan_address(
                    wallet_address_id,
                    batch_size=2,
                )

    async with deposit_sessions() as session:
        assert await session.get(TronDepositScanCursor, wallet_address_id) is None
        assert await session.scalar(
            select(func.count(TronDepositObservation.id)).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        ) == 0

    monkeypatch.setattr(providers, "get_block", original_get_block)
    async with deposit_sessions() as session:
        async with session.begin():
            result = await TronDepositObserver(session, providers).scan_address(
                wallet_address_id,
                batch_size=2,
            )
            assert result.observations_created == 1

    async with deposit_sessions() as session:
        assert await session.scalar(
            select(TronDepositScanCursor.next_block_number).where(
                TronDepositScanCursor.wallet_address_id == wallet_address_id
            )
        ) == 2


@pytest.mark.asyncio
async def test_corrupt_checkpoint_gap_freezes_address_for_review(
    deposit_sessions: async_sessionmaker[AsyncSession],
) -> None:
    wallet_address_id, recipient = await _create_wallet_address(deposit_sessions)
    providers = _provider_pair(recipient)
    async with deposit_sessions() as session:
        async with session.begin():
            session.add(
                TronDepositScanCursor(
                    wallet_address_id=wallet_address_id,
                    next_block_number=2,
                    last_block_id=None,
                )
            )

    async with deposit_sessions() as session:
        async with session.begin():
            result = await TronDepositObserver(session, providers).scan_address(
                wallet_address_id
            )
            assert result.requires_review
            assert result.scanned_through == 1

    async with deposit_sessions() as session:
        cursor = await session.get(TronDepositScanCursor, wallet_address_id)
        assert cursor is not None and cursor.requires_review


@pytest.mark.asyncio
async def test_new_cursor_uses_configured_historical_start_block(
    deposit_sessions: async_sessionmaker[AsyncSession],
) -> None:
    wallet_address_id, recipient = await _create_wallet_address(deposit_sessions)
    providers = _provider_pair(recipient)
    async with deposit_sessions() as session:
        async with session.begin():
            result = await TronDepositObserver(session, providers).scan_address(
                wallet_address_id,
                initial_block=1,
            )
            assert result.scanned_from == 1
            assert result.scanned_through == 1

    async with deposit_sessions() as session:
        cursor = await session.get(TronDepositScanCursor, wallet_address_id)
        assert cursor is not None
        assert cursor.next_block_number == 2
        assert cursor.last_block_id == providers.full_blocks[1].block_id
