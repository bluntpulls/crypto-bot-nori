from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app.api.dependencies.auth import settings_dep
from app.api.routes import operations
from app.core.config import Settings
from app.database.models import (
    FinancialAccount,
    OperationalAlert,
    OperationalWorkerInstance,
    OperationalWorkerInstanceEvent,
    OperationalWorkerLease,
    SupportedNetwork,
    SupportedToken,
    TreasuryAccount,
    TreasuryLiquidityPosition,
    TreasuryTronPayoutExecution,
    TreasuryWorkerStatus,
)
from app.services import operational_monitoring
from app.services.operational_monitoring import (
    AdminTelegramAlertAdapter,
    OperationalAlertEvent,
    OperationalAlertService,
    WorkerProcessIdentity,
    acquire_worker_lease,
    build_operational_health_report,
    record_treasury_worker_status,
    record_worker_instance_heartbeat,
    release_worker_lease,
    renew_worker_lease,
)

DATABASE_URL = os.environ.get("OPS_TEST_DATABASE_URL", "")


@pytest.fixture
async def operations_sessions() -> AsyncIterator[
    async_sessionmaker[AsyncSession]
]:
    if not DATABASE_URL:
        pytest.fail(
            "OPS_TEST_DATABASE_URL is required and must point to a dedicated "
            "disposable local PostgreSQL database"
        )
    parsed = make_url(DATABASE_URL)
    if (
        parsed.drivername != "postgresql+asyncpg"
        or parsed.host not in {"127.0.0.1", "localhost"}
        or not parsed.database
        or not parsed.database.startswith("operations_test_")
    ):
        pytest.fail("Refusing to use a non-local or non-operations test database")
    engine = create_async_engine(DATABASE_URL, poolclass=NullPool)
    async with engine.connect() as connection:
        revision = await connection.scalar(text("SELECT version_num FROM alembic_version"))
        if revision not in operational_monitoring.SUPPORTED_MIGRATION_HEADS:
            pytest.fail(
                "Expected a supported schema revision, "
                f"found {revision!r}"
            )
        await connection.execute(
            text(
                "TRUNCATE TABLE operational_worker_leases, "
                "operational_worker_instance_events, "
                "operational_worker_instances, operational_alerts, "
                "treasury_worker_status, tron_deposit_worker_status"
            )
        )
        await connection.commit()
    sessions = async_sessionmaker(
        engine,
        expire_on_commit=False,
        class_=AsyncSession,
    )
    yield sessions
    await engine.dispose()


def _settings(database_url: str = "postgresql+asyncpg://unused") -> Settings:
    return Settings(TELEGRAM_BOT_TOKEN="123:test", DATABASE_URL=database_url)


def _provider_settings() -> Settings:
    return Settings(
        TELEGRAM_BOT_TOKEN="123:test",
        DATABASE_URL=DATABASE_URL,
        TRON_MAINNET_RPC_URL="https://api.trongrid.io",
        TRON_MAINNET_PRIMARY_PROVIDER_ID="primary-test",
        TRON_MAINNET_SECONDARY_RPC_URL="https://tron-secondary.example.com",
        TRON_MAINNET_SECONDARY_PROVIDER_ID="secondary-test",
        TREASURY_TRON_MAINNET_ADDRESS="TMVQGm1qAQYVdetCeGRRkTWYYrLXuHK2HC",
    )


class _RecordingTransport:
    def __init__(self) -> None:
        self.messages: list[tuple[int, str]] = []

    async def send_message(self, *, chat_id: int, text: str) -> None:
        self.messages.append((chat_id, text))


class _FailingTransport:
    async def dispatch(self, event: OperationalAlertEvent) -> None:
        del event
        raise RuntimeError("customer token must not be persisted")


def _identity(
    worker_name: str,
    *,
    started_at: datetime | None = None,
) -> WorkerProcessIdentity:
    return WorkerProcessIdentity(
        worker_name=worker_name,
        instance_id=uuid4(),
        process_started_at=started_at or datetime.now(UTC),
        host_identity="isolated-test-host",
        process_id=1234,
        application_version="test-version",
    )


@pytest.mark.asyncio
async def test_alert_adapter_sends_only_to_configured_admins() -> None:
    transport = _RecordingTransport()
    adapter = AdminTelegramAlertAdapter(transport, "22,11,22")

    await adapter.dispatch(
        OperationalAlertEvent("worker_stale", "high", "telegram_bot_process")
    )

    assert [chat_id for chat_id, _ in transport.messages] == [11, 22]
    assert all("customer token" not in body for _, body in transport.messages)
    assert all("telegram_bot_process" not in body for _, body in transport.messages)


@pytest.mark.asyncio
async def test_heartbeat_restart_stale_detection_and_disabled_worker(
    operations_sessions: async_sessionmaker[AsyncSession],
) -> None:
    settings = Settings(
        TELEGRAM_BOT_TOKEN="123:test",
        DATABASE_URL=DATABASE_URL,
        TREASURY_CHAIN_RECONCILIATION_ENABLED=True,
    )
    now = datetime.now(UTC)
    async with operations_sessions() as session:
        async with session.begin():
            status = await record_treasury_worker_status(
                session,
                worker_name="treasury_chain_reconciliation",
                state="healthy",
                successful_run=True,
                processed_count=4,
            )
            previous_success = status.last_successful_run_at
        async with session.begin():
            restarted = await record_treasury_worker_status(
                session,
                worker_name="treasury_chain_reconciliation",
                state="starting",
                started=True,
            )
            restarted.last_heartbeat_at = now - timedelta(hours=1)
            restarted.last_attempted_at = now - timedelta(hours=1)
            instance = await session.scalar(
                select(OperationalWorkerInstance).where(
                    OperationalWorkerInstance.worker_name
                    == "treasury_chain_reconciliation"
                )
            )
            assert instance is not None
            instance.last_heartbeat_at = now - timedelta(hours=1)
            instance.last_attempted_at = now - timedelta(hours=1)
            assert restarted.last_successful_run_at == previous_success
            assert restarted.worker_version == operational_monitoring.WORKER_VERSION

    report = await build_operational_health_report(
        settings,
        operations_sessions,
        now=now,
    )

    worker = report["workers"]["treasury_chain_reconciliation"]
    assert worker["status"] == "unavailable"
    assert worker["reason"] == "heartbeat_stale"
    assert report["workers"]["deposit_observer"]["status"] == "disabled_by_policy"
    assert report["execution"]["execution_permitted"] is False


@pytest.mark.asyncio
async def test_worker_instances_coexist_restart_and_preserve_lifecycle(
    operations_sessions: async_sessionmaker[AsyncSession],
) -> None:
    worker_name = "treasury_chain_reconciliation"
    started_at = datetime.now(UTC)
    first_identity = _identity(worker_name, started_at=started_at)

    async def register(identity: WorkerProcessIdentity, state: str) -> None:
        async with operations_sessions() as session:
            async with session.begin():
                await record_worker_instance_heartbeat(
                    session,
                    worker_name=worker_name,
                    state=state,
                    identity=identity,
                    now=started_at,
                )

    await asyncio.gather(
        register(first_identity, "starting"),
        register(first_identity, "healthy"),
    )
    second_identity = _identity(worker_name, started_at=started_at)
    await register(second_identity, "healthy")

    async with operations_sessions() as session:
        async with session.begin():
            await record_worker_instance_heartbeat(
                session,
                worker_name=worker_name,
                state="degraded",
                error_category="ProviderTimeout",
                identity=first_identity,
                now=started_at + timedelta(seconds=10),
            )
        rows = list(
            await session.scalars(
                select(OperationalWorkerInstance).where(
                    OperationalWorkerInstance.worker_name == worker_name
                )
            )
        )
        event_count = await session.scalar(
            select(func.count()).select_from(OperationalWorkerInstanceEvent)
        )
    assert len(rows) == 2
    states = {row.instance_id: row.state for row in rows}
    assert states[first_identity.instance_id] == "degraded"
    assert states[second_identity.instance_id] == "healthy"
    assert event_count == 4

    async with operations_sessions() as session:
        async with session.begin():
            await record_worker_instance_heartbeat(
                session,
                worker_name=worker_name,
                state="stopped",
                identity=first_identity,
                now=started_at + timedelta(seconds=20),
            )
    restarted_identity = _identity(
        worker_name,
        started_at=started_at + timedelta(seconds=30),
    )
    await register(restarted_identity, "starting")
    async with operations_sessions() as session:
        old_instance = await session.get(
            OperationalWorkerInstance,
            first_identity.instance_id,
        )
        new_instance = await session.get(
            OperationalWorkerInstance,
            restarted_identity.instance_id,
        )
    assert old_instance is not None and old_instance.state == "stopped"
    assert new_instance is not None and new_instance.state == "starting"
    async with operations_sessions() as session:
        with pytest.raises(RuntimeError, match="cannot be reactivated"):
            async with session.begin():
                await record_worker_instance_heartbeat(
                    session,
                    worker_name=worker_name,
                    state="healthy",
                    identity=first_identity,
                    now=started_at + timedelta(seconds=40),
                )


@pytest.mark.asyncio
async def test_current_migration_head_is_healthy_without_database_fixture(
                monkeypatch: pytest.MonkeyPatch,
) -> None:
                class Session:
                    def __init__(self) -> None:
                        self.scalar_results = iter(
                            ["0059_wallet_scan_bootstrap", None, None, 0]
                        )

                    async def scalar(self, _statement):
                        return next(self.scalar_results)

                    async def scalars(self, _statement):
                        return []

                    async def get(self, *_args):
                        return None

                class SessionContext:
                    async def __aenter__(self):
                        return Session()

                    async def __aexit__(self, *_args):
                        return None

                async def readiness(*_args, **_kwargs):
                    return SimpleNamespace(
                        provider_agreement_healthy=None,
                        treasury_liquidity_evidence_fresh=None,
                    )

                monkeypatch.setattr(
                    operational_monitoring,
                    "load_treasury_readiness_report",
                    readiness,
                )
                settings = Settings(
                    TELEGRAM_BOT_TOKEN="123:test",
                    NETWORK_MODE="testnet",
                    CUSTODIAL_ENABLED=False,
                    TESTNET_FINANCIAL_EXECUTION_ENABLED=False,
                    REDIS_URL="",
                )

                report = await build_operational_health_report(
                    settings,
                    lambda: SessionContext(),
                )

                assert report["migration"] == {
                    "status": "healthy",
                    "current": "0059_wallet_scan_bootstrap",
                    "expected": operational_monitoring.MIGRATION_EXPECTATION,
                }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "worker_name",
    ["telegram_bot_process", "telegram_polling_bot"],
)
async def test_singleton_lease_races_renews_expires_and_recovers(
    operations_sessions: async_sessionmaker[AsyncSession],
    worker_name: str,
) -> None:
    now = datetime.now(UTC)
    identities = [_identity(worker_name, started_at=now) for _ in range(2)]
    for identity in identities:
        async with operations_sessions() as session:
            async with session.begin():
                await record_worker_instance_heartbeat(
                    session,
                    worker_name=worker_name,
                    state="starting",
                    identity=identity,
                    now=now,
                )

    async def acquire(identity: WorkerProcessIdentity) -> bool:
        async with operations_sessions() as session:
            async with session.begin():
                return await acquire_worker_lease(
                    session,
                    worker_name=worker_name,
                    identity=identity,
                    lease_seconds=30,
                    now=now,
                )

    outcomes = await asyncio.gather(*(acquire(identity) for identity in identities))
    assert sum(outcomes) == 1
    owner = identities[outcomes.index(True)]
    other = identities[outcomes.index(False)]
    async with operations_sessions() as session:
        async with session.begin():
            assert await renew_worker_lease(
                session,
                worker_name=worker_name,
                identity=owner,
                lease_seconds=30,
                now=now + timedelta(seconds=10),
            )
            assert not await renew_worker_lease(
                session,
                worker_name=worker_name,
                identity=other,
                lease_seconds=30,
                now=now + timedelta(seconds=11),
            )
    async with operations_sessions() as session:
        async with session.begin():
            assert not await renew_worker_lease(
                session,
                worker_name=worker_name,
                identity=owner,
                lease_seconds=30,
                now=now + timedelta(seconds=41),
            )
            assert await acquire_worker_lease(
                session,
                worker_name=worker_name,
                identity=other,
                lease_seconds=30,
                now=now + timedelta(seconds=41),
            )
            assert await release_worker_lease(
                session,
                worker_name=worker_name,
                identity=other,
                now=now + timedelta(seconds=42),
            )
    async with operations_sessions() as session:
        lease = await session.get(OperationalWorkerLease, worker_name)
        lost_count = await session.scalar(
            select(func.count())
            .select_from(OperationalWorkerInstanceEvent)
            .where(OperationalWorkerInstanceEvent.event_type == "lease_lost")
        )
    assert lease is not None and lease.released_at == now + timedelta(seconds=42)
    assert lost_count == 3
    settings = Settings(TELEGRAM_BOT_TOKEN="123:test", DATABASE_URL=DATABASE_URL)
    report = await build_operational_health_report(
        settings,
        operations_sessions,
        now=now + timedelta(seconds=43),
    )
    assert any(
        candidate["alert_type"] == "duplicate_worker_instance"
        for candidate in report["alert_candidates"]
    )


@pytest.mark.asyncio
async def test_repeated_singleton_restarts_are_reported(
    operations_sessions: async_sessionmaker[AsyncSession],
) -> None:
    now = datetime.now(UTC)
    for minutes in (3, 2, 1):
        identity = _identity(
            "telegram_bot_process",
            started_at=now - timedelta(minutes=minutes),
        )
        async with operations_sessions() as session:
            async with session.begin():
                await record_worker_instance_heartbeat(
                    session,
                    worker_name=identity.worker_name,
                    state="stopped",
                    identity=identity,
                    now=now - timedelta(minutes=minutes),
                )
    report = await build_operational_health_report(
        Settings(TELEGRAM_BOT_TOKEN="123:test", DATABASE_URL=DATABASE_URL),
        operations_sessions,
        now=now,
    )
    assert any(
        candidate["alert_type"] == "worker_restart_loop"
        for candidate in report["alert_candidates"]
    )


@pytest.mark.asyncio
async def test_polling_bot_heartbeat_is_reported_separately_from_background_worker(
    operations_sessions: async_sessionmaker[AsyncSession],
) -> None:
    now = datetime.now(UTC)
    identity = _identity("telegram_polling_bot", started_at=now)
    async with operations_sessions() as session:
        async with session.begin():
            await record_treasury_worker_status(
                session,
                worker_name="telegram_polling_bot",
                state="healthy",
                identity=identity,
                successful_run=True,
            )
            assert await acquire_worker_lease(
                session,
                worker_name="telegram_polling_bot",
                identity=identity,
                now=now,
            )

    report = await build_operational_health_report(
        _settings(DATABASE_URL),
        operations_sessions,
        now=now,
    )
    polling_bot = report["workers"]["telegram_bot"]
    background_worker = report["workers"]["background_worker"]

    assert polling_bot["status"] == "healthy"
    assert polling_bot["instances"][0]["instance_id"] == str(identity.instance_id)
    assert polling_bot["instances"][0]["lease_status"] == "held"
    assert background_worker["status"] == "unavailable"


@pytest.mark.asyncio
async def test_instance_health_aggregates_stale_and_healthy_and_alerts_per_instance(
    operations_sessions: async_sessionmaker[AsyncSession],
) -> None:
    worker_name = "treasury_chain_reconciliation"
    now = datetime.now(UTC)
    healthy_identity = _identity(worker_name, started_at=now - timedelta(minutes=2))
    stale_identity = _identity(worker_name, started_at=now - timedelta(hours=1))
    for identity, heartbeat in (
        (healthy_identity, now),
        (stale_identity, now - timedelta(hours=1)),
    ):
        async with operations_sessions() as session:
            async with session.begin():
                await record_worker_instance_heartbeat(
                    session,
                    worker_name=worker_name,
                    state="healthy",
                    identity=identity,
                    now=heartbeat,
                )
    settings = Settings(
        TELEGRAM_BOT_TOKEN="123:test",
        DATABASE_URL=DATABASE_URL,
        TREASURY_CHAIN_RECONCILIATION_ENABLED=True,
    )
    report = await build_operational_health_report(
        settings,
        operations_sessions,
        now=now,
    )
    worker = report["workers"]["treasury_chain_reconciliation"]
    assert worker["status"] == "degraded"
    assert worker["aggregate_status"] == "degraded"
    instance_statuses = {
        instance["instance_id"]: instance["status"]
        for instance in worker["instances"]
    }
    assert instance_statuses[str(healthy_identity.instance_id)] == "healthy"
    assert instance_statuses[str(stale_identity.instance_id)] == "stale"
    stale_alerts = [
        item
        for item in report["alert_candidates"]
        if item["alert_type"] == "worker_stale"
    ]
    assert any(item["scope"] == str(stale_identity.instance_id) for item in stale_alerts)


@pytest.mark.asyncio
async def test_alert_deduplication_is_scoped_to_worker_instance(
    operations_sessions: async_sessionmaker[AsyncSession],
) -> None:
    service = OperationalAlertService(
        operations_sessions,
        None,
        enabled=False,
        rate_limit_seconds=30,
    )
    first_id = str(uuid4())
    second_id = str(uuid4())
    first = OperationalAlertEvent("worker_stale", "high", first_id)
    second = OperationalAlertEvent("worker_stale", "high", second_id)
    now = datetime.now(UTC)
    first_alert_id = await service.publish(first, now=now)
    duplicate_alert_id = await service.publish(first, now=now + timedelta(seconds=1))
    second_alert_id = await service.publish(second, now=now)
    assert first_alert_id == duplicate_alert_id
    assert first_alert_id != second_alert_id
    async with operations_sessions() as session:
        count = await session.scalar(select(func.count()).select_from(OperationalAlert))
    assert count == 2


@pytest.mark.asyncio
async def test_worker_migration_refuses_to_discard_instance_evidence(
    operations_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with operations_sessions() as session:
        starting_revision = await session.scalar(
            text("SELECT version_num FROM alembic_version")
        )
    if starting_revision != operational_monitoring.MINIMUM_SUPPORTED_MIGRATION:
        pytest.skip(
            "This downgrade-guard test requires the pre-0054 migration test schema"
        )

    identity = _identity("treasury_chain_reconciliation")
    async with operations_sessions() as session:
        async with session.begin():
            revision_before = await session.scalar(
                text("SELECT version_num FROM alembic_version")
            )
            await record_worker_instance_heartbeat(
                session,
                worker_name=identity.worker_name,
                state="healthy",
                identity=identity,
            )

    environment = os.environ.copy()
    environment["DATABASE_URL"] = DATABASE_URL
    environment["TELEGRAM_BOT_TOKEN"] = "123456789:TEST"
    environment["NETWORK_MODE"] = "testnet"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "downgrade",
            "0043_operational_monitoring",
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "worker instance, lease, or lifecycle evidence" in result.stderr
    async with operations_sessions() as session:
        instance = await session.get(
            OperationalWorkerInstance,
            identity.instance_id,
        )
        revision = await session.scalar(text("SELECT version_num FROM alembic_version"))
    assert instance is not None
    assert revision == revision_before


@pytest.mark.asyncio
async def test_concurrent_alerts_deduplicate_and_rate_limit(
    operations_sessions: async_sessionmaker[AsyncSession],
) -> None:
    transport = _RecordingTransport()
    dispatcher = AdminTelegramAlertAdapter(transport, "17")
    service = OperationalAlertService(
        operations_sessions,
        dispatcher,
        enabled=True,
        rate_limit_seconds=30,
    )
    event = OperationalAlertEvent(
        "provider_disagreement",
        "critical",
        "tron_provider",
    )
    now = datetime.now(UTC)

    alert_ids = await asyncio.gather(
        *(service.publish(event, now=now) for _ in range(8))
    )
    await service.publish(event, now=now + timedelta(seconds=10))
    await service.publish(event, now=now + timedelta(seconds=31))

    async with operations_sessions() as session:
        alert = await session.scalar(
            select(OperationalAlert).where(OperationalAlert.id == alert_ids[0])
        )
        count = await session.scalar(
            select(func.count()).select_from(OperationalAlert)
        )
    assert len(set(alert_ids)) == 1
    assert count == 1
    assert alert is not None and alert.occurrence_count == 10
    assert len(transport.messages) == 2


@pytest.mark.asyncio
async def test_alert_failure_stores_only_error_category_and_has_no_financial_effects(
    operations_sessions: async_sessionmaker[AsyncSession],
) -> None:
    service = OperationalAlertService(
        operations_sessions,
        _FailingTransport(),
        enabled=True,
        rate_limit_seconds=30,
    )
    async with operations_sessions() as session:
        before = await session.scalar(
            select(func.count()).select_from(TreasuryTronPayoutExecution)
        )

    with pytest.raises(RuntimeError, match="customer token"):
        await service.publish(
            OperationalAlertEvent(
                "payout_reconciliation_uncertain",
                "high",
                "treasury_payouts",
            )
        )

    async with operations_sessions() as session:
        alert = await session.scalar(select(OperationalAlert))
        after = await session.scalar(
            select(func.count()).select_from(TreasuryTronPayoutExecution)
        )
    assert alert is not None
    assert alert.delivery_state == "delivery_failed"
    assert alert.last_error_category == "RuntimeError"
    assert "customer token" not in str(alert.last_error_category)
    assert after == before


@pytest.mark.asyncio
async def test_health_endpoint_requires_operator_auth_and_sanitizes_report(
    operations_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        TELEGRAM_BOT_TOKEN="123:test",
        DATABASE_URL=DATABASE_URL,
        OPERATOR_API_TOKEN="operator-token-for-tests",
    )
    monkeypatch.setattr(operations, "get_settings", lambda: settings)
    monkeypatch.setattr(operations, "SessionLocal", operations_sessions)
    app = FastAPI()
    app.include_router(operations.router)
    app.dependency_overrides[settings_dep] = lambda: settings

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        unauthorized = await client.get("/admin/operations/health")
        authorized = await client.get(
            "/admin/operations/health",
            headers={"Authorization": "Bearer operator-token-for-tests"},
        )

    assert unauthorized.status_code == 401
    assert authorized.status_code == 200
    body = authorized.json()
    serialized = str(body)
    assert body["execution"]["execution_permitted"] is False
    assert "operator-token-for-tests" not in serialized
    assert "123:test" not in serialized


@pytest.mark.asyncio
async def test_database_outage_is_reported_without_leaking_error_text() -> None:
    dead_engine = create_async_engine(
        "postgresql+asyncpg://test:test@127.0.0.1:1/operations_test_unavailable",
        connect_args={"timeout": 0.1},
        poolclass=NullPool,
    )
    try:
        sessions = async_sessionmaker(
            dead_engine,
            expire_on_commit=False,
            class_=AsyncSession,
        )
        report = await build_operational_health_report(_settings(), sessions)
    finally:
        await dead_engine.dispose()

    assert report["database"]["status"] == "unavailable"
    assert report["alert_candidates"][0]["alert_type"] == "database_unavailable"
    assert "@" not in str(report["database"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "supported_revision",
    [
        "0045_telegram_user_access",
        "0051_schema_drift_alignment",
        "0052_fee_payout_policy_alignment",
        "0053_scoped_wallet_creation",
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
        "0080_ledger_status_nonce_lock",
    ],
)
async def test_supported_migration_revisions_are_healthy(
    operations_sessions: async_sessionmaker[AsyncSession],
    supported_revision: str,
) -> None:
    async with operations_sessions() as session:
        original_revision = await session.scalar(
            text("SELECT version_num FROM alembic_version")
        )
        await session.execute(
            text("UPDATE alembic_version SET version_num = :revision"),
            {"revision": supported_revision},
        )
        await session.commit()

    try:
        report = await build_operational_health_report(
            _settings(DATABASE_URL),
            operations_sessions,
        )
        assert report["migration"]["status"] == "healthy"
        assert report["migration"]["current"] == supported_revision
    finally:
        async with operations_sessions() as session:
            await session.execute(
                text("UPDATE alembic_version SET version_num = :revision"),
                {"revision": original_revision},
            )
            await session.commit()


@pytest.mark.asyncio
async def test_migration_mismatch_is_visible(
    operations_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        operational_monitoring,
        "SUPPORTED_MIGRATION_HEADS",
        frozenset({"different_migration_head"}),
    )

    report = await build_operational_health_report(
        _settings(DATABASE_URL),
        operations_sessions,
    )

    assert report["migration"]["status"] == "degraded"
    assert report["alert_candidates"][0]["alert_type"] == "migration_mismatch"


@pytest.mark.asyncio
async def test_liquidity_evidence_stale_and_provider_disagreement_are_reported(
    operations_sessions: async_sessionmaker[AsyncSession],
) -> None:
    settings = _provider_settings()
    now = datetime.now(UTC)
    async with operations_sessions() as session:
        async with session.begin():
            network = await session.scalar(
                select(SupportedNetwork).where(
                    SupportedNetwork.key == "tron_mainnet"
                )
            )
            assert network is not None
            tokens = {
                token.symbol: token
                for token in await session.scalars(
                    select(SupportedToken).where(
                        SupportedToken.network_id == network.id,
                        SupportedToken.symbol.in_(("USDT", "TRX")),
                    )
                )
            }
            assert set(tokens) == {"USDT", "TRX"}
            for symbol, token in tokens.items():
                account = await session.scalar(
                    select(TreasuryAccount).where(
                        TreasuryAccount.network_id == network.id,
                        TreasuryAccount.asset_token_id == token.id,
                    )
                )
                if account is None:
                    financial_account = FinancialAccount(
                        account_type="treasury",
                        wallet_id=None,
                        network_id=network.id,
                        asset_token_id=token.id,
                    )
                    session.add(financial_account)
                    await session.flush()
                    account = TreasuryAccount(
                        financial_account_id=financial_account.id,
                        network_id=network.id,
                        asset_token_id=token.id,
                        address=settings.treasury_tron_mainnet_address,
                        status="active",
                    )
                    session.add(account)
                    await session.flush()
                position = await session.scalar(
                    select(TreasuryLiquidityPosition).where(
                        TreasuryLiquidityPosition.treasury_account_id == account.id
                    )
                )
                if position is None:
                    position = TreasuryLiquidityPosition(
                        treasury_account_id=account.id,
                        network_id=network.id,
                        asset_token_id=token.id,
                        verified_balance_base_units=1,
                        observed_block_number=100,
                        observed_block_id=("a" if symbol == "USDT" else "b") * 64,
                        evidence_hash=("c" if symbol == "USDT" else "d") * 64,
                        requires_refresh=False,
                        verified_at=now - timedelta(hours=1),
                    )
                    session.add(position)
                else:
                    position.verified_balance_base_units = 1
                    position.observed_block_number = 100
                    position.observed_block_id = (
                        "a" if symbol == "USDT" else "b"
                    ) * 64
                    position.evidence_hash = (
                        "c" if symbol == "USDT" else "d"
                    ) * 64
                    position.requires_refresh = False
                    position.verified_at = now - timedelta(hours=1)

    report = await build_operational_health_report(
        settings,
        operations_sessions,
        now=now,
    )

    assert report["tron_provider"]["status"] == "degraded"
    assert report["tron_provider"]["provider_agreement_healthy"] is False
    assert any(
        item["alert_type"] == "provider_disagreement"
        for item in report["alert_candidates"]
    )
    assert any(
        item["alert_type"] == "liquidity_evidence_stale"
        for item in report["alert_candidates"]
    )


@pytest.mark.asyncio
async def test_migration_backfills_attempt_time_without_losing_worker_status(
    operations_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with operations_sessions() as session:
        starting_revision = await session.scalar(
            text("SELECT version_num FROM alembic_version")
        )
    if starting_revision != operational_monitoring.MINIMUM_SUPPORTED_MIGRATION:
        pytest.skip(
            "This migration backfill test requires the pre-0054 migration test schema"
        )

    environment = os.environ.copy()
    environment["DATABASE_URL"] = DATABASE_URL
    environment["TELEGRAM_BOT_TOKEN"] = "123456789:TEST"
    environment["NETWORK_MODE"] = "testnet"
    project_root = Path(__file__).resolve().parents[1]
    downgrade = subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade", "0042_treasury_infra"],
        cwd=project_root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert downgrade.returncode == 0, downgrade.stdout + downgrade.stderr
    attempted_at = datetime.now(UTC)
    async with operations_sessions() as session:
        await session.execute(
            text(
                "INSERT INTO treasury_worker_status "
                "(worker_name, state, last_heartbeat_at, consecutive_failures, "
                "processed_count) VALUES "
                "('treasury_chain_reconciliation', 'healthy', :attempted_at, 0, 3)"
            ),
            {"attempted_at": attempted_at},
        )
        await session.commit()
    upgrade = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "upgrade",
            operational_monitoring.MINIMUM_SUPPORTED_MIGRATION,
        ],
        cwd=project_root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert upgrade.returncode == 0, upgrade.stdout + upgrade.stderr

    async with operations_sessions() as session:
        status = await session.get(
            TreasuryWorkerStatus,
            "treasury_chain_reconciliation",
        )
        revision = await session.scalar(text("SELECT version_num FROM alembic_version"))
    assert status is not None
    assert status.processed_count == 3
    assert status.worker_version == "legacy"
    assert status.last_attempted_at == status.last_heartbeat_at
    assert revision == operational_monitoring.MINIMUM_SUPPORTED_MIGRATION
