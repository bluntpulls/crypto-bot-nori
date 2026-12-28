from __future__ import annotations

import asyncio
import hashlib
import os
from collections.abc import AsyncIterator, Callable, Coroutine
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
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
    TronDepositWorkerStatus,
    User,
    Wallet,
    WalletAddress,
)
from app.services.financial_ledger_service import FinancialLedgerService
from app.services.tron_deposit_credit_dispatcher import (
    TronDepositCreditDispatcher,
)
from app.services.tron_deposit_observer import TronDepositConflict, TronDepositObserver
from app.services.tron_deposit_worker import (
    TronDepositWorker,
    TronDepositWorkerCycle,
    TronDepositWorkerOptions,
    read_worker_health,
)
from scripts.provision_isolated_test_databases import parse_runner_database_url

DATABASE_URL = os.environ.get("STAGE_3_3_TEST_DATABASE_URL", "")


@pytest.fixture
async def worker_sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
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
async def clean_worker_test_data(
    worker_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with worker_sessions() as session:
        async with session.begin():
            await session.execute(text("TRUNCATE TABLE users CASCADE"))
            await session.execute(text("TRUNCATE TABLE tron_deposit_worker_status"))


class _FakeProviders:
    def __init__(self, *, fail: bool = False) -> None:
        self.primary = TronMainnetReadOnlyProvider(
            provider_id="test-primary",
            endpoint="https://primary.test.invalid",
        )
        self.secondary = TronMainnetReadOnlyProvider(
            provider_id="test-secondary",
            endpoint="https://secondary.test.invalid",
        )
        self.fail = fail
        self.solidified_number = 0
        self.block_requests: list[tuple[int, bool]] = []
        self._recipients: dict[str, str] = {}
        self.empty_block = TronBlock(0, "0" * 64, ())
        self.transaction_hash = ""
        self.block = TronBlock(1, "a" * 64, (), parent_hash="0" * 64)

    async def get_head(self, *, solidified: bool) -> TronBlock:
        if self.fail:
            raise TronProviderError("mock provider timeout")
        number = self.solidified_number if solidified else 1
        return self.block if number == 1 else self.empty_block

    async def get_block(self, number: int, *, solidified: bool = False) -> TronBlock:
        if self.fail:
            raise TronProviderError("mock provider timeout")
        self.block_requests.append((number, solidified))
        if number == 0:
            return self.empty_block
        if number != 1:
            raise TronProviderError("unexpected test block")
        return self.block

    async def get_transaction_info(
        self,
        transaction_hash: str,
        *,
        solidified: bool = False,
    ) -> TronTransactionInfo:
        del solidified
        recipient = self._recipients.get(transaction_hash)
        if self.fail or recipient is None:
            raise TronProviderError("mock transaction unavailable")
        return TronTransactionInfo(
            transaction_hash=transaction_hash,
            block_number=1,
            contract_address=TRON_MAINNET_USDT_CONTRACT,
            succeeded=True,
            logs=(
                TronLog(
                    address=to_raw_address(TRON_MAINNET_USDT_CONTRACT)[1:].hex(),
                    topics=(
                        TRC20_TRANSFER_TOPIC,
                        _topic_address(_address(777)),
                        _topic_address(recipient),
                    ),
                    data=(50_000_000).to_bytes(32, "big").hex(),
                    index=0,
                ),
            ),
        )

    def set_recipient(self, recipient: str) -> None:
        self.transaction_hash = hashlib.sha256(recipient.encode("ascii")).hexdigest()
        self._recipients[self.transaction_hash] = recipient
        self.block = TronBlock(
            number=1,
            block_id="a" * 64,
            transactions=tuple(
                TronBlockTransaction(
                    transaction_hash,
                    (TRON_MAINNET_USDT_CONTRACT,),
                )
                for transaction_hash in sorted(self._recipients)
            ),
            parent_hash="0" * 64,
        )


def _address(index: int) -> str:
    return to_base58check_address(b"\x41" + index.to_bytes(20, "big"))


def _topic_address(address: str) -> str:
    return "00" * 12 + to_raw_address(address)[1:].hex()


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


def _worker(
    sessions: async_sessionmaker[AsyncSession],
    providers: _FakeProviders,
    *,
    now: datetime | None = None,
    sleep: Callable[[float], Coroutine[Any, Any, None]] = asyncio.sleep,
) -> TronDepositWorker:
    options = TronDepositWorkerOptions(
        initial_block=0,
        scan_batch_blocks=10,
        transaction_page_size=1,
        max_batches_per_address=2,
        poll_interval_seconds=1,
        backoff_base_seconds=2,
        backoff_max_seconds=5,
    )
    return TronDepositWorker(
        sessions,
        providers,  # type: ignore[arg-type]
        options,
        logger=get_logger("test.tron_deposit_worker"),
        clock=(lambda: now) if now is not None else lambda: datetime.now(UTC),
        sleep=sleep,
    )


@pytest.mark.asyncio
async def test_worker_starts_scans_and_stops_gracefully(
    worker_sessions: async_sessionmaker[AsyncSession],
) -> None:
    wallet_address_id, recipient = await _create_wallet_address(worker_sessions)
    providers = _FakeProviders()
    providers.set_recipient(recipient)
    stop_event = asyncio.Event()

    async def stop_after_poll(delay: float) -> None:
        assert delay == 1
        stop_event.set()

    await _worker(
        worker_sessions,
        providers,
        sleep=stop_after_poll,
    ).run_forever(stop_event)

    async with worker_sessions() as session:
        status = await session.get(
            TronDepositWorkerStatus,
            "tron-mainnet-deposit",
        )
        assert status is not None
        assert status.state == "stopped"
        assert status.last_started_at is not None
        assert status.last_successful_scan_at is not None
        assert status.last_heartbeat_at is not None
        assert await session.scalar(
            select(func.count(TronDepositObservation.id)).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        ) == 1
        observation = await session.scalar(
            select(TronDepositObservation).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        )
        assert observation is not None
        assert await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.deposit_observation_id == observation.id,
                FinancialJournal.status == "posted",
            )
        ) == 0


@pytest.mark.asyncio
async def test_worker_restart_resumes_from_persistent_checkpoint(
    worker_sessions: async_sessionmaker[AsyncSession],
) -> None:
    wallet_address_id, recipient = await _create_wallet_address(worker_sessions)
    providers = _FakeProviders()
    providers.set_recipient(recipient)

    await _worker(worker_sessions, providers).run_once()
    requests_after_first = len(providers.block_requests)
    await _worker(worker_sessions, providers).run_once()

    async with worker_sessions() as session:
        cursor = await session.get(TronDepositScanCursor, wallet_address_id)
        assert cursor is not None
        assert cursor.next_block_number == 2
        assert await session.scalar(
            select(func.count(TronDepositObservation.id)).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        ) == 1
    assert providers.block_requests[requests_after_first:]
    assert all(
        request == (1, False)
        for request in providers.block_requests[requests_after_first:]
    )


@pytest.mark.asyncio
async def test_concurrent_worker_instances_do_not_duplicate_deposit_observation(
    worker_sessions: async_sessionmaker[AsyncSession],
) -> None:
    wallet_address_id, recipient = await _create_wallet_address(worker_sessions)
    providers = _FakeProviders()
    providers.set_recipient(recipient)
    workers = (_worker(worker_sessions, providers), _worker(worker_sessions, providers))

    results = await asyncio.gather(
        *(worker.run_once() for worker in workers),
        return_exceptions=True,
    )
    assert any(isinstance(result, TronDepositWorkerCycle) for result in results)
    assert all(
        isinstance(result, (TronDepositWorkerCycle, TronDepositConflict))
        for result in results
    )
    async with worker_sessions() as session:
        assert await session.scalar(
            select(func.count(TronDepositObservation.id)).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        ) == 1
        cursor = await session.get(TronDepositScanCursor, wallet_address_id)
        assert cursor is not None and cursor.next_block_number == 2
        observation = await session.scalar(
            select(TronDepositObservation).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        )
        assert observation is not None
        assert await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.deposit_observation_id == observation.id
            )
        ) == 0


@pytest.mark.asyncio
async def test_provider_timeout_uses_bounded_backoff_and_does_not_advance_cursor(
    worker_sessions: async_sessionmaker[AsyncSession],
) -> None:
    wallet_address_id, _recipient = await _create_wallet_address(worker_sessions)
    providers = _FakeProviders(fail=True)
    stop_event = asyncio.Event()
    delays: list[float] = []

    async def stop_after_backoff(delay: float) -> None:
        delays.append(delay)
        stop_event.set()

    worker = _worker(worker_sessions, providers, sleep=stop_after_backoff)
    assert [worker._backoff_delay(count) for count in range(1, 5)] == [2, 4, 5, 5]
    await worker.run_forever(stop_event)

    async with worker_sessions() as session:
        assert await session.get(TronDepositScanCursor, wallet_address_id) is None
        status = await session.get(TronDepositWorkerStatus, "tron-mainnet-deposit")
        assert status is not None
        assert status.state == "stopped"
        assert status.consecutive_failures == 1
        assert status.last_error_code == "TronProviderError"
    assert delays == [2]


@pytest.mark.asyncio
async def test_health_reports_fresh_success_and_stale_scan(
    worker_sessions: async_sessionmaker[AsyncSession],
) -> None:
    _wallet_address_id, recipient = await _create_wallet_address(worker_sessions)
    providers = _FakeProviders()
    providers.set_recipient(recipient)
    now = datetime(2026, 12, 3, tzinfo=UTC)
    await _worker(worker_sessions, providers, now=now).run_once()

    healthy = await read_worker_health(
        worker_sessions,
        max_age_seconds=300,
        now=now + timedelta(seconds=1),
    )
    stale = await read_worker_health(
        worker_sessions,
        max_age_seconds=300,
        now=now + timedelta(seconds=301),
    )
    assert healthy.healthy and healthy.reason == "ok"
    assert healthy.last_successful_scan_at == now
    assert not stale.healthy and stale.reason == "heartbeat_stale"


@pytest.mark.asyncio
async def test_worker_confirms_queues_and_credits_through_financial_ledger(
    worker_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wallet_address_id, recipient = await _create_wallet_address(worker_sessions)
    providers = _FakeProviders()
    providers.set_recipient(recipient)
    monkeypatch.setattr(
        "app.services.financial_ledger_service.financial_execution.assert_financial_execution_allowed",
        lambda _operation: None,
    )
    worker = _worker(worker_sessions, providers)

    pending = await worker.run_once()
    assert pending.deposits_credited == 0
    providers.solidified_number = 1
    confirmed = await worker.run_once()

    assert confirmed.deposits_queued == 1
    assert confirmed.deposits_credited == 1
    async with worker_sessions() as session:
        observation = await session.scalar(
            select(TronDepositObservation).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        )
        assert observation is not None
        assert observation.state == "CREDITED"
        journals = list(
            await session.scalars(
                select(FinancialJournal).where(
                    FinancialJournal.deposit_observation_id == observation.id,
                    FinancialJournal.journal_type == "deposit",
                    FinancialJournal.status == "posted",
                )
            )
        )
        assert len(journals) == 1
        postings = list(
            await session.scalars(
                select(FinancialPosting).where(
                    FinancialPosting.journal_id == journals[0].id
                )
            )
        )
        assert len(postings) == 2
        assert sum(
            (
                posting.amount
                if posting.side == "debit"
                else -posting.amount
            )
            for posting in postings
        ) == 0
        wallet_id = await session.scalar(
            select(WalletAddress.wallet_id).where(
                WalletAddress.id == wallet_address_id
            )
        )
        assert wallet_id is not None
        assert await FinancialLedgerService(session).wallet_account_balances(wallet_id) == [
            ("tron_mainnet", "USDT", Decimal("50.000000"))
        ]
        status = await session.get(
            TronDepositWorkerStatus,
            "tron-mainnet-deposit",
        )
        assert status is not None
        assert status.deposits_queued == 1
        assert status.deposits_credited == 1


@pytest.mark.asyncio
async def test_unconfirmed_event_cannot_be_queued_or_credited(
    worker_sessions: async_sessionmaker[AsyncSession],
) -> None:
    wallet_address_id, recipient = await _create_wallet_address(worker_sessions)
    providers = _FakeProviders()
    providers.set_recipient(recipient)
    await _worker(worker_sessions, providers).run_once()

    result = await TronDepositCreditDispatcher(
        worker_sessions,
        logger=get_logger("test.tron_deposit_credit"),
    ).run_once()

    async with worker_sessions() as session:
        observation = await session.scalar(
            select(TronDepositObservation).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        )
        assert observation is not None
        assert observation.state == "PENDING_CONFIRMATIONS"
        assert result.queued == 0
        assert result.credited == 0
        assert await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.deposit_observation_id == observation.id
            )
        ) == 0


@pytest.mark.asyncio
async def test_execution_kill_switch_keeps_credit_pending_until_policy_allows_it(
    worker_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wallet_address_id, recipient = await _create_wallet_address(worker_sessions)
    providers = _FakeProviders()
    providers.set_recipient(recipient)
    worker = _worker(worker_sessions, providers)
    await worker.run_once()
    providers.solidified_number = 1
    blocked = await worker.run_once()

    assert blocked.deposits_queued == 1
    assert blocked.deposits_credited == 0
    assert blocked.credit_blocked == 1
    async with worker_sessions() as session:
        observation = await session.scalar(
            select(TronDepositObservation).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        )
        status = await session.get(
            TronDepositWorkerStatus,
            "tron-mainnet-deposit",
        )
        assert observation is not None and observation.state == "CREDIT_PENDING"
        assert status is not None and status.state == "degraded"
        assert status.credit_blocked == 1
        assert await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.deposit_observation_id == observation.id
            )
        ) == 0

    monkeypatch.setattr(
        "app.services.financial_ledger_service.financial_execution.assert_financial_execution_allowed",
        lambda _operation: None,
    )
    recovered = await _worker(worker_sessions, providers).run_once()
    assert recovered.deposits_credited == 1
    async with worker_sessions() as session:
        observation = await session.scalar(
            select(TronDepositObservation).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        )
        assert observation is not None and observation.state == "CREDITED"


@pytest.mark.asyncio
async def test_concurrent_credit_dispatchers_post_once(
    worker_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wallet_address_id, recipient = await _create_wallet_address(worker_sessions)
    providers = _FakeProviders()
    providers.set_recipient(recipient)
    worker = _worker(worker_sessions, providers)
    await worker.run_once()
    providers.solidified_number = 1
    await worker.run_once()
    monkeypatch.setattr(
        "app.services.financial_ledger_service.financial_execution.assert_financial_execution_allowed",
        lambda _operation: None,
    )

    dispatchers = tuple(
        TronDepositCreditDispatcher(
            worker_sessions,
            logger=get_logger("test.tron_deposit_credit"),
        )
        for _ in range(2)
    )
    await asyncio.gather(*(dispatcher.run_once() for dispatcher in dispatchers))

    async with worker_sessions() as session:
        observation = await session.scalar(
            select(TronDepositObservation).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        )
        assert observation is not None and observation.state == "CREDITED"
        assert await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.deposit_observation_id == observation.id,
                FinancialJournal.journal_type == "deposit",
                FinancialJournal.status == "posted",
            )
        ) == 1


@pytest.mark.asyncio
async def test_credit_pending_recovers_after_rollback_and_uncertain_response(
    worker_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wallet_address_id, recipient = await _create_wallet_address(worker_sessions)
    providers = _FakeProviders()
    providers.set_recipient(recipient)
    worker = _worker(worker_sessions, providers)
    await worker.run_once()
    providers.solidified_number = 1
    await worker.run_once()
    monkeypatch.setattr(
        "app.services.financial_ledger_service.financial_execution.assert_financial_execution_allowed",
        lambda _operation: None,
    )

    original_post = FinancialLedgerService._post_journal

    async def fail_after_post(self: FinancialLedgerService, **kwargs: Any) -> FinancialJournal:
        await original_post(self, **kwargs)
        raise RuntimeError("simulated worker crash before transaction commit")

    monkeypatch.setattr(FinancialLedgerService, "_post_journal", fail_after_post)
    failed = await TronDepositCreditDispatcher(
        worker_sessions,
        logger=get_logger("test.tron_deposit_credit"),
    ).run_once()
    assert failed.failed == 1
    async with worker_sessions() as session:
        observation = await session.scalar(
            select(TronDepositObservation).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        )
        assert observation is not None and observation.state == "CREDIT_PENDING"
        assert await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.deposit_observation_id == observation.id
            )
        ) == 0

    monkeypatch.setattr(FinancialLedgerService, "_post_journal", original_post)
    original_credit = TronDepositCreditDispatcher._credit

    async def commit_then_lose_response(
        self: TronDepositCreditDispatcher,
        observation_id: object,
    ) -> None:
        await original_credit(self, observation_id)  # type: ignore[arg-type]
        raise RuntimeError("simulated lost response after commit")

    monkeypatch.setattr(
        TronDepositCreditDispatcher,
        "_credit",
        commit_then_lose_response,
    )
    uncertain = await TronDepositCreditDispatcher(
        worker_sessions,
        logger=get_logger("test.tron_deposit_credit"),
    ).run_once()
    assert uncertain.failed == 1
    monkeypatch.setattr(TronDepositCreditDispatcher, "_credit", original_credit)
    retry = await TronDepositCreditDispatcher(
        worker_sessions,
        logger=get_logger("test.tron_deposit_credit"),
    ).run_once()
    assert retry.credited == 0
    async with worker_sessions() as session:
        observation = await session.scalar(
            select(TronDepositObservation).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        )
        assert observation is not None and observation.state == "CREDITED"
        assert await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.deposit_observation_id == observation.id,
                FinancialJournal.journal_type == "deposit",
            )
        ) == 1


@pytest.mark.asyncio
async def test_inconsistent_journal_moves_to_review_without_credit(
    worker_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wallet_address_id, recipient = await _create_wallet_address(worker_sessions)
    providers = _FakeProviders()
    providers.set_recipient(recipient)
    async with worker_sessions() as session:
        async with session.begin():
            await TronDepositObserver(session, providers).scan_address(
                wallet_address_id,
                batch_size=10,
                transaction_page_size=1,
            )
    providers.solidified_number = 1
    async with worker_sessions() as session:
        async with session.begin():
            await TronDepositObserver(session, providers).scan_address(
                wallet_address_id,
                batch_size=10,
                transaction_page_size=1,
            )

    async with worker_sessions() as session:
        async with session.begin():
            observation = await session.scalar(
                select(TronDepositObservation)
                .where(TronDepositObservation.wallet_address_id == wallet_address_id)
            )
            assert observation is not None
            session.add(
                FinancialJournal(
                    deposit_observation_id=observation.id,
                    journal_type="deposit",
                    idempotency_key=f"test-pending-journal:{observation.id}",
                    status="draft",
                )
            )
    monkeypatch.setattr(
        "app.services.financial_ledger_service.financial_execution.assert_financial_execution_allowed",
        lambda _operation: None,
    )

    result = await TronDepositCreditDispatcher(
        worker_sessions,
        logger=get_logger("test.tron_deposit_credit"),
    ).run_once()
    assert result.review_required == 1
    async with worker_sessions() as session:
        observation = await session.scalar(
            select(TronDepositObservation).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        )
        assert observation is not None
        assert observation.state == "CREDIT_REVIEW_REQUIRED"
        assert observation.credit_error_code == "ledger_invariant_conflict"
        assert await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.deposit_observation_id == observation.id,
                FinancialJournal.status == "posted",
            )
        ) == 0


@pytest.mark.asyncio
async def test_credit_failure_for_one_event_does_not_block_other_events(
    worker_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_address_id, first_recipient = await _create_wallet_address(worker_sessions)
    second_address_id, second_recipient = await _create_wallet_address(worker_sessions)
    providers = _FakeProviders()
    providers.set_recipient(first_recipient)
    providers.set_recipient(second_recipient)

    async with worker_sessions() as session:
        async with session.begin():
            observer = TronDepositObserver(session, providers)
            await observer.scan_address(first_address_id, batch_size=10)
            await observer.scan_address(second_address_id, batch_size=10)
    providers.solidified_number = 1
    async with worker_sessions() as session:
        async with session.begin():
            observer = TronDepositObserver(session, providers)
            await observer.scan_address(first_address_id, batch_size=10)
            await observer.scan_address(second_address_id, batch_size=10)

    async with worker_sessions() as session:
        async with session.begin():
            first_observation = await session.scalar(
                select(TronDepositObservation).where(
                    TronDepositObservation.wallet_address_id == first_address_id
                )
            )
            assert first_observation is not None
            session.add(
                FinancialJournal(
                    deposit_observation_id=first_observation.id,
                    journal_type="deposit",
                    idempotency_key=f"test-pending-journal:{first_observation.id}",
                    status="draft",
                )
            )

    monkeypatch.setattr(
        "app.services.financial_ledger_service.financial_execution.assert_financial_execution_allowed",
        lambda _operation: None,
    )
    result = await TronDepositCreditDispatcher(
        worker_sessions,
        logger=get_logger("test.tron_deposit_credit"),
    ).run_once()

    assert result.review_required == 1
    assert result.credited == 1
    async with worker_sessions() as session:
        first_observation = await session.scalar(
            select(TronDepositObservation).where(
                TronDepositObservation.wallet_address_id == first_address_id
            )
        )
        second_observation = await session.scalar(
            select(TronDepositObservation).where(
                TronDepositObservation.wallet_address_id == second_address_id
            )
        )
        assert first_observation is not None
        assert second_observation is not None
        assert first_observation.state == "CREDIT_REVIEW_REQUIRED"
        assert second_observation.state == "CREDITED"


@pytest.mark.asyncio
async def test_reorganization_before_credit_prevents_dispatch(
    worker_sessions: async_sessionmaker[AsyncSession],
) -> None:
    wallet_address_id, recipient = await _create_wallet_address(worker_sessions)
    providers = _FakeProviders()
    providers.set_recipient(recipient)
    worker = _worker(worker_sessions, providers)
    await worker.run_once()
    providers.solidified_number = 1
    await worker.run_once()

    original = providers.block
    providers.block = TronBlock(
        number=1,
        block_id="b" * 64,
        transactions=original.transactions,
        parent_hash="0" * 64,
    )
    result = await worker.run_once()

    assert result.review_required
    async with worker_sessions() as session:
        observation = await session.scalar(
            select(TronDepositObservation).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        )
        assert observation is not None
        assert observation.state == "REORG_DETECTED"
        assert await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.deposit_observation_id == observation.id,
                FinancialJournal.journal_type == "deposit",
            )
        ) == 0


@pytest.mark.asyncio
async def test_ineligible_wallet_is_permanently_rejected(
    worker_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wallet_address_id, recipient = await _create_wallet_address(worker_sessions)
    providers = _FakeProviders()
    providers.set_recipient(recipient)
    async with worker_sessions() as session:
        async with session.begin():
            await TronDepositObserver(session, providers).scan_address(
                wallet_address_id,
                batch_size=10,
                transaction_page_size=1,
            )
    providers.solidified_number = 1
    async with worker_sessions() as session:
        async with session.begin():
            await TronDepositObserver(session, providers).scan_address(
                wallet_address_id,
                batch_size=10,
                transaction_page_size=1,
            )
    async with worker_sessions() as session:
        async with session.begin():
            wallet = await session.scalar(
                select(Wallet)
                .join(WalletAddress, WalletAddress.wallet_id == Wallet.id)
                .where(WalletAddress.id == wallet_address_id)
                .with_for_update()
            )
            assert wallet is not None
            wallet.is_active = False

    monkeypatch.setattr(
        "app.services.financial_ledger_service.financial_execution.assert_financial_execution_allowed",
        lambda _operation: None,
    )
    result = await TronDepositCreditDispatcher(
        worker_sessions,
        logger=get_logger("test.tron_deposit_credit"),
    ).run_once()

    assert result.rejected == 1
    async with worker_sessions() as session:
        observation = await session.scalar(
            select(TronDepositObservation).where(
                TronDepositObservation.wallet_address_id == wallet_address_id
            )
        )
        assert observation is not None
        assert observation.state == "CREDIT_REJECTED"
        assert observation.credit_error_code == "deposit_wallet_ineligible"
        assert await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.deposit_observation_id == observation.id
            )
        ) == 0
