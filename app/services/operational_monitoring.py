from __future__ import annotations

import asyncio
import hashlib
import os
import re
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID, uuid4

from redis.exceptions import RedisError
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core import financial_execution
from app.core.config import Settings
from app.core.treasury_infrastructure import aws_kms_configuration_present
from app.core.tron_mainnet import (
    TRON_MAINNET_NETWORK_KEY,
    TRON_MAINNET_USDT_CONTRACT,
)
from app.core.worker_version import WORKER_VERSION
from app.database.models import (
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
    TronDepositWorkerStatus,
)
from app.services.treasury_readiness import load_treasury_readiness_report

MINIMUM_SUPPORTED_MIGRATION = "0044_worker_instance_monitoring"
SUPPORTED_MIGRATION_HEADS = frozenset(
    {
        "0044_worker_instance_monitoring",
        "0045_telegram_user_access",
        "0046_saved_recipients",
        "0047_admin_fee_rules",
        "0048_reviewed_withdrawals",
        "0049_quote_key_reuse",
        "0050_zero_fee_reviewed",
        "0051_schema_drift_alignment",
        "0052_fee_payout_policy_alignment",
        "0053_scoped_wallet_creation",
        "0054_hash_check_passwords",
        "0055_bind_quote_wallet",
        "0056_testnet_deposit_ledger",
        "0057_testnet_deposit_guard",
        "0058_solana_deposit_guard",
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
        "0081_mainnet_wallet_networks",
    }
)
MIGRATION_EXPECTATION = (
    "0044_worker_instance_monitoring through 0081_mainnet_wallet_networks"
)
ALERT_TYPES = frozenset(
    {
        "worker_stale",
        "database_unavailable",
        "provider_disagreement",
        "liquidity_evidence_stale",
        "payout_reconciliation_uncertain",
        "execution_gate_unexpected",
        "migration_mismatch",
        "repeated_worker_failures",
        "duplicate_worker_instance",
        "worker_lease_lost",
        "worker_restart_loop",
        "worker_shutdown_failed",
    }
)
ALERT_SEVERITIES = frozenset({"low", "medium", "high", "critical"})
WORKER_NAMES = frozenset(
    {
        "telegram_bot_process",
        "telegram_polling_bot",
        "tron-mainnet-deposit",
        "tron_deposit_credit_dispatcher",
        "tron_withdrawal_reconciliation",
        "treasury_chain_reconciliation",
        "treasury_outbox_recovery",
        "treasury_clearing_reconciliation",
        "treasury_bingx_reconciliation",
    }
)
_SAFE_CATEGORY = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}\Z")
_SAFE_SCOPE = re.compile(r"[A-Za-z0-9_.-]{1,64}\Z")
SINGLE_INSTANCE_WORKERS = frozenset(
    {"telegram_bot_process", "telegram_polling_bot"}
)
_PROCESS_IDENTITIES: dict[tuple[int, str], WorkerProcessIdentity] = {}


@dataclass(frozen=True)
class WorkerProcessIdentity:
    worker_name: str
    instance_id: UUID
    process_started_at: datetime
    host_identity: str
    process_id: int
    application_version: str


def worker_process_identity(worker_name: str) -> WorkerProcessIdentity:
    if worker_name not in WORKER_NAMES:
        raise ValueError("Unknown operational worker identity")
    process_id = os.getpid()
    key = (process_id, worker_name)
    if key in _PROCESS_IDENTITIES:
        return _PROCESS_IDENTITIES[key]
    return _new_worker_process_identity(worker_name, process_id)


def _new_worker_process_identity(
    worker_name: str,
    process_id: int,
) -> WorkerProcessIdentity:
    key = (process_id, worker_name)
    host_identity = (
        os.environ.get("HOSTNAME")
        or os.environ.get("COMPUTERNAME")
        or socket.gethostname()
    )
    identity = WorkerProcessIdentity(
        worker_name=worker_name,
        instance_id=uuid4(),
        process_started_at=datetime.now(UTC),
        host_identity=host_identity[:255],
        process_id=process_id,
        application_version=WORKER_VERSION,
    )
    _PROCESS_IDENTITIES[key] = identity
    return identity


@dataclass(frozen=True)
class OperationalAlertEvent:
    alert_type: str
    severity: str
    scope: str

    def __post_init__(self) -> None:
        if self.alert_type not in ALERT_TYPES:
            raise ValueError("Unsupported operational alert type")
        if self.severity not in ALERT_SEVERITIES:
            raise ValueError("Unsupported operational alert severity")
        if self.scope and not _SAFE_SCOPE.fullmatch(self.scope):
            raise ValueError("Operational alert scope must be a safe identifier")


class AlertDispatcher(Protocol):
    async def dispatch(self, event: OperationalAlertEvent) -> None: ...


class AdminTelegramAlertAdapter:
    def __init__(self, bot: object, admin_ids: str) -> None:
        self.bot = bot
        try:
            self.admin_ids = tuple(
                sorted(
                    {
                        int(part.strip())
                        for part in admin_ids.split(",")
                        if part.strip()
                    }
                )
            )
        except ValueError as exc:
            raise ValueError("Configured Telegram admin IDs are invalid") from exc
        if not self.admin_ids or any(admin_id <= 0 for admin_id in self.admin_ids):
            raise ValueError("At least one positive Telegram admin ID is required")

    async def dispatch(self, event: OperationalAlertEvent) -> None:
        if event.alert_type not in ALERT_TYPES or event.severity not in ALERT_SEVERITIES:
            raise ValueError("Refusing to dispatch an invalid operational alert")
        text_body = (
            "Nori operations alert\n"
            f"Type: {event.alert_type}\n"
            f"Severity: {event.severity}"
        )
        send_message = getattr(self.bot, "send_message", None)
        if send_message is None:
            raise RuntimeError("Telegram alert transport is unavailable")
        for admin_id in self.admin_ids:
            await send_message(chat_id=admin_id, text=text_body)


class OperationalAlertService:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        dispatcher: AlertDispatcher | None,
        *,
        enabled: bool,
        rate_limit_seconds: int,
    ) -> None:
        if rate_limit_seconds < 1:
            raise ValueError("Alert rate limit must be positive")
        self.sessions = sessions
        self.dispatcher = dispatcher
        self.enabled = enabled
        self.rate_limit_seconds = rate_limit_seconds

    async def publish(
        self,
        event: OperationalAlertEvent,
        *,
        now: datetime | None = None,
    ) -> UUID:
        current_time = _utc(now) or datetime.now(UTC)
        dedupe_key = hashlib.sha256(
            f"{event.alert_type}:{event.scope}".encode()
        ).hexdigest()
        should_dispatch = False
        async with self.sessions() as session:
            async with session.begin():
                statement = (
                    pg_insert(OperationalAlert)
                    .values(
                        id=uuid4(),
                        deduplication_key=dedupe_key,
                        alert_type=event.alert_type,
                        severity=event.severity,
                        delivery_state="open",
                        first_seen_at=current_time,
                        last_seen_at=current_time,
                        occurrence_count=1,
                    )
                    .on_conflict_do_nothing(
                        index_elements=[OperationalAlert.deduplication_key]
                    )
                    .returning(OperationalAlert.id)
                )
                inserted_id = await session.scalar(statement)
                alert = await session.scalar(
                    select(OperationalAlert)
                    .where(OperationalAlert.deduplication_key == dedupe_key)
                    .with_for_update()
                )
                if alert is None:
                    raise RuntimeError("Operational alert record was not persisted")
                if inserted_id is None:
                    alert.last_seen_at = current_time
                    alert.occurrence_count += 1
                    alert.severity = event.severity
                due_at = (
                    alert.last_delivery_attempt_at
                    + timedelta(seconds=self.rate_limit_seconds)
                    if alert.last_delivery_attempt_at is not None
                    else None
                )
                should_dispatch = (
                    self.enabled
                    and self.dispatcher is not None
                    and (due_at is None or current_time >= due_at)
                )
                if should_dispatch:
                    alert.last_delivery_attempt_at = current_time
                    alert.delivery_state = "open"
                alert_id = alert.id

        if should_dispatch:
            try:
                await self.dispatcher.dispatch(event)  # type: ignore[union-attr]
            except Exception as exc:
                await self._set_delivery_result(
                    alert_id,
                    state="delivery_failed",
                    delivered_at=None,
                    error_category=_safe_error_category(exc),
                )
                raise
            await self._set_delivery_result(
                alert_id,
                state="delivered",
                delivered_at=current_time,
                error_category=None,
            )
        return alert_id

    async def _set_delivery_result(
        self,
        alert_id: UUID,
        *,
        state: str,
        delivered_at: datetime | None,
        error_category: str | None,
    ) -> None:
        async with self.sessions() as session:
            async with session.begin():
                alert = await session.get(OperationalAlert, alert_id)
                if alert is None:
                    raise RuntimeError("Operational alert disappeared after dispatch")
                alert.delivery_state = state
                alert.last_delivered_at = delivered_at or alert.last_delivered_at
                alert.last_error_category = error_category


async def record_treasury_worker_status(
    session: AsyncSession,
    *,
    worker_name: str,
    state: str,
    identity: WorkerProcessIdentity | None = None,
    successful_run: bool = False,
    started: bool = False,
    error_category: str | None = None,
    processed_count: int = 0,
) -> TreasuryWorkerStatus:
    if worker_name not in WORKER_NAMES:
        raise ValueError("Unknown operational worker identity")
    if state not in {
        "starting",
        "healthy",
        "degraded",
        "stopping",
        "stopped",
        "disabled",
    }:
        raise ValueError("Unknown operational worker state")
    if processed_count < 0:
        raise ValueError("Processed count cannot be negative")
    now = datetime.now(UTC)
    status = await session.scalar(
        select(TreasuryWorkerStatus)
        .where(TreasuryWorkerStatus.worker_name == worker_name)
        .with_for_update()
    )
    if status is None:
        status = TreasuryWorkerStatus(
            worker_name=worker_name,
            worker_version=WORKER_VERSION,
            state=state,
            last_started_at=now if started else None,
            last_heartbeat_at=now,
            last_attempted_at=now,
            last_successful_run_at=now if successful_run else None,
            consecutive_failures=1 if error_category else 0,
            processed_count=processed_count,
            last_error_code=_safe_error_category(error_category),
        )
        session.add(status)
        await session.flush()
    else:
        status.worker_version = WORKER_VERSION
        status.state = state
        status.last_heartbeat_at = now
        status.last_attempted_at = now
        if started:
            status.last_started_at = now
        if successful_run:
            status.last_successful_run_at = now
            status.consecutive_failures = 0
        elif error_category:
            status.consecutive_failures += 1
        status.processed_count += processed_count
        status.last_error_code = _safe_error_category(error_category)
        await session.flush()
    await record_worker_instance_heartbeat(
        session,
        worker_name=worker_name,
        state=state,
        successful_run=successful_run,
        error_category=error_category,
        identity=identity,
    )
    return status


async def record_worker_instance_heartbeat(
    session: AsyncSession,
    *,
    worker_name: str,
    state: str,
    successful_run: bool = False,
    error_category: str | None = None,
    identity: WorkerProcessIdentity | None = None,
    now: datetime | None = None,
) -> OperationalWorkerInstance:
    if worker_name not in WORKER_NAMES:
        raise ValueError("Unknown operational worker identity")
    if state not in {"starting", "healthy", "degraded", "stopping", "stopped"}:
        raise ValueError("Unknown operational worker state")
    identity_was_supplied = identity is not None
    if identity is None:
        identity = worker_process_identity(worker_name)
    if identity.worker_name != worker_name:
        raise ValueError("Worker instance identity does not match worker name")
    current_time = _utc(now) or datetime.now(UTC)
    safe_error = _safe_error_category(error_category)
    existing = await session.scalar(
        select(OperationalWorkerInstance)
        .where(OperationalWorkerInstance.instance_id == identity.instance_id)
        .with_for_update()
    )
    if existing is not None and existing.state == "stopped":
        if identity_was_supplied:
            raise RuntimeError("A stopped worker instance cannot be reactivated")
        cached_identity = _PROCESS_IDENTITIES.get((os.getpid(), worker_name))
        if (
            cached_identity is not None
            and cached_identity.instance_id != identity.instance_id
        ):
            identity = cached_identity
        else:
            identity = _new_worker_process_identity(worker_name, os.getpid())
        existing = None
    if existing is None:
        insertion = pg_insert(OperationalWorkerInstance).values(
            instance_id=identity.instance_id,
            worker_name=worker_name,
            process_started_at=identity.process_started_at,
            host_identity=identity.host_identity,
            process_id=identity.process_id,
            application_version=identity.application_version,
            state=state,
            last_heartbeat_at=current_time,
            last_attempted_at=current_time,
            last_successful_run_at=current_time if successful_run else None,
            consecutive_failures=1 if safe_error else 0,
            last_error_code=safe_error,
            stopped_at=current_time if state == "stopped" else None,
        )
        inserted_id = await session.scalar(
            insertion.on_conflict_do_nothing(
                index_elements=[OperationalWorkerInstance.instance_id]
            ).returning(OperationalWorkerInstance.instance_id)
        )
        if inserted_id is not None:
            session.add(
                OperationalWorkerInstanceEvent(
                    instance_id=identity.instance_id,
                    event_type="registered",
                    state=state,
                    occurred_at=current_time,
                    error_category=safe_error,
                )
            )
            await session.flush()
            persisted = await session.get(
                OperationalWorkerInstance,
                identity.instance_id,
            )
            if persisted is None:
                raise RuntimeError("Registered worker instance disappeared")
            return persisted
        existing = await session.scalar(
            select(OperationalWorkerInstance)
            .where(OperationalWorkerInstance.instance_id == identity.instance_id)
            .with_for_update()
        )
        if existing is None:
            raise RuntimeError("Concurrent worker registration was not persisted")
    if existing.worker_name != worker_name:
        raise RuntimeError("Worker instance ID is already bound to another worker")
    if existing.process_started_at != identity.process_started_at:
        raise RuntimeError("Worker instance start time does not match registration")
    existing.state = state
    existing.last_heartbeat_at = max(existing.last_heartbeat_at, current_time)
    existing.last_attempted_at = max(existing.last_attempted_at, current_time)
    existing.application_version = identity.application_version
    if successful_run:
        existing.last_successful_run_at = current_time
        existing.consecutive_failures = 0
    elif safe_error:
        existing.consecutive_failures += 1
    existing.last_error_code = safe_error
    if state == "stopped":
        existing.stopped_at = current_time
    event_type = (
        "stopped"
        if state == "stopped"
        else "stopping"
        if state == "stopping"
        else "failure"
        if safe_error
        else "heartbeat"
    )
    session.add(
        OperationalWorkerInstanceEvent(
            instance_id=identity.instance_id,
            event_type=event_type,
            state=state,
            occurred_at=current_time,
            error_category=safe_error,
        )
    )
    await session.flush()
    return existing


async def acquire_worker_lease(
    session: AsyncSession,
    *,
    worker_name: str,
    identity: WorkerProcessIdentity | None = None,
    lease_seconds: int = 60,
    now: datetime | None = None,
) -> bool:
    if worker_name not in SINGLE_INSTANCE_WORKERS:
        raise ValueError("Worker type does not require a singleton lease")
    if type(lease_seconds) is not int or lease_seconds < 3:
        raise ValueError("Worker lease must be at least three seconds")
    worker_identity = identity or worker_process_identity(worker_name)
    if worker_identity.worker_name != worker_name:
        raise ValueError("Worker instance identity does not match lease owner")
    current_time = _utc(now) or datetime.now(UTC)
    lease_table = OperationalWorkerLease.__table__
    insert_statement = pg_insert(OperationalWorkerLease).values(
        worker_name=worker_name,
        instance_id=worker_identity.instance_id,
        acquired_at=current_time,
        renewed_at=current_time,
        expires_at=current_time + timedelta(seconds=lease_seconds),
        released_at=None,
    )
    lease_statement = insert_statement.on_conflict_do_update(
        index_elements=[OperationalWorkerLease.worker_name],
        set_={
            "instance_id": insert_statement.excluded.instance_id,
            "acquired_at": current_time,
            "renewed_at": current_time,
            "expires_at": current_time + timedelta(seconds=lease_seconds),
            "released_at": None,
        },
        where=or_(
            lease_table.c.expires_at <= current_time,
            lease_table.c.released_at.is_not(None),
            lease_table.c.instance_id == worker_identity.instance_id,
        ),
    ).returning(OperationalWorkerLease.worker_name)
    acquired = await session.scalar(lease_statement)
    if acquired is not None:
        session.add(
            OperationalWorkerInstanceEvent(
                instance_id=worker_identity.instance_id,
                event_type="lease_acquired",
                state="healthy",
                occurred_at=current_time,
            )
        )
    else:
        session.add(
            OperationalWorkerInstanceEvent(
                instance_id=worker_identity.instance_id,
                event_type="lease_lost",
                state="degraded",
                occurred_at=current_time,
                error_category="LeaseNotAcquired",
            )
        )
    return acquired is not None


async def renew_worker_lease(
    session: AsyncSession,
    *,
    worker_name: str,
    identity: WorkerProcessIdentity | None = None,
    lease_seconds: int = 60,
    now: datetime | None = None,
) -> bool:
    if type(lease_seconds) is not int or lease_seconds < 3:
        raise ValueError("Worker lease must be at least three seconds")
    worker_identity = identity or worker_process_identity(worker_name)
    current_time = _utc(now) or datetime.now(UTC)
    result = await session.execute(
        update(OperationalWorkerLease)
        .where(
            OperationalWorkerLease.worker_name == worker_name,
            OperationalWorkerLease.instance_id == worker_identity.instance_id,
            OperationalWorkerLease.released_at.is_(None),
            OperationalWorkerLease.expires_at > current_time,
        )
        .values(
            renewed_at=current_time,
            expires_at=current_time + timedelta(seconds=lease_seconds),
        )
        .returning(OperationalWorkerLease.worker_name)
    )
    renewed = result.scalar_one_or_none() is not None
    if renewed:
        session.add(
            OperationalWorkerInstanceEvent(
                instance_id=worker_identity.instance_id,
                event_type="lease_renewed",
                state="healthy",
                occurred_at=current_time,
            )
        )
    else:
        session.add(
            OperationalWorkerInstanceEvent(
                instance_id=worker_identity.instance_id,
                event_type="lease_lost",
                state="degraded",
                occurred_at=current_time,
                error_category="LeaseLost",
            )
        )
    return renewed


async def release_worker_lease(
    session: AsyncSession,
    *,
    worker_name: str,
    identity: WorkerProcessIdentity | None = None,
    now: datetime | None = None,
) -> bool:
    worker_identity = identity or worker_process_identity(worker_name)
    current_time = _utc(now) or datetime.now(UTC)
    result = await session.execute(
        update(OperationalWorkerLease)
        .where(
            OperationalWorkerLease.worker_name == worker_name,
            OperationalWorkerLease.instance_id == worker_identity.instance_id,
            OperationalWorkerLease.released_at.is_(None),
        )
        .values(released_at=current_time, expires_at=current_time)
        .returning(OperationalWorkerLease.worker_name)
    )
    released = result.scalar_one_or_none() is not None
    if released:
        session.add(
            OperationalWorkerInstanceEvent(
                instance_id=worker_identity.instance_id,
                event_type="lease_released",
                state="stopped",
                occurred_at=current_time,
            )
        )
    return released


async def build_operational_health_report(
    settings: Settings,
    sessions: async_sessionmaker[AsyncSession],
    *,
    redis_ping: Callable[[], Awaitable[object]] | None = None,
    now: datetime | None = None,
) -> dict[str, object]:
    current_time = _utc(now) or datetime.now(UTC)
    try:
        async with asyncio.timeout(3):
            async with sessions() as session:
                migration_head = await session.scalar(
                    text("SELECT version_num FROM alembic_version")
                )
                if migration_head not in SUPPORTED_MIGRATION_HEADS:
                    report = _base_report(
                        current_time,
                        migration_head=str(migration_head) if migration_head else None,
                        database_status="healthy",
                    )
                    report["migration"] = {
                        "status": "degraded",
                        "current": migration_head,
                        "expected": MIGRATION_EXPECTATION,
                    }
                    report["alert_candidates"] = [
                        _alert_candidate("migration_mismatch", "high", "database")
                    ]
                    workers = _disabled_or_unavailable_workers(
                        settings,
                        current_time,
                    )
                    _set_unavailable_reason(workers, "migration_mismatch")
                    report["workers"] = workers
                    report["tron_provider"] = _provider_report(
                        settings,
                        evidence_at=None,
                        agreement=None,
                        evidence_fresh=None,
                    )
                    report["kms"] = _kms_report(settings)
                    report["execution"] = _execution_report()
                    report["alerts"] = []
                    await _add_redis_health(report, settings, redis_ping)
                    return _finish_report(report)

                treasury_statuses = list(
                    await session.scalars(select(TreasuryWorkerStatus))
                )
                worker_instances = list(
                    await session.scalars(
                        select(OperationalWorkerInstance).order_by(
                            OperationalWorkerInstance.process_started_at
                        )
                    )
                )
                worker_leases = list(
                    await session.scalars(select(OperationalWorkerLease))
                )
                recent_instance_events = list(
                    await session.scalars(
                        select(OperationalWorkerInstanceEvent).where(
                            OperationalWorkerInstanceEvent.occurred_at
                            >= current_time - timedelta(hours=1),
                            OperationalWorkerInstanceEvent.event_type.in_(
                                ("lease_lost",)
                            ),
                        )
                    )
                )
                deposit_status = await session.get(
                    TronDepositWorkerStatus,
                    "tron-mainnet-deposit",
                )
                readiness = await load_treasury_readiness_report(
                    session,
                    settings,
                    now=current_time,
                )
                mainnet_network = await session.scalar(
                    select(SupportedNetwork).where(
                        SupportedNetwork.key == TRON_MAINNET_NETWORK_KEY
                    )
                )
                mainnet_usdt = None
                if mainnet_network is not None:
                    mainnet_usdt = await session.scalar(
                        select(SupportedToken).where(
                            SupportedToken.network_id == mainnet_network.id,
                            SupportedToken.symbol == "USDT",
                            SupportedToken.contract_address
                            == TRON_MAINNET_USDT_CONTRACT,
                            SupportedToken.decimals == 6,
                        )
                    )
                evidence_at = await session.scalar(
                    select(func.max(TreasuryLiquidityPosition.verified_at))
                    .join(
                        TreasuryAccount,
                        TreasuryAccount.id
                        == TreasuryLiquidityPosition.treasury_account_id,
                    )
                    .join(
                        SupportedNetwork,
                        SupportedNetwork.id == TreasuryAccount.network_id,
                    )
                    .where(SupportedNetwork.key == TRON_MAINNET_NETWORK_KEY)
                )
                uncertain_payout_count = await session.scalar(
                    select(func.count())
                    .select_from(TreasuryTronPayoutExecution)
                    .where(
                        TreasuryTronPayoutExecution.status.in_(
                            ("uncertain", "failed", "manual_review")
                        )
                    )
                )
                alert_rows = list(
                    await session.scalars(
                        select(OperationalAlert)
                        .order_by(OperationalAlert.last_seen_at.desc())
                        .limit(20)
                    )
                )
    except (SQLAlchemyError, TimeoutError, OSError) as exc:
        report = _base_report(
            current_time,
            migration_head=None,
            database_status="unavailable",
        )
        database = report["database"]
        if isinstance(database, dict):
            database["error_category"] = _safe_error_category(exc)
        report["migration"] = {
            "status": "unavailable",
            "current": None,
            "expected": MIGRATION_EXPECTATION,
        }
        workers = _disabled_or_unavailable_workers(settings, current_time)
        _set_unavailable_reason(workers, "database_unavailable")
        report["workers"] = workers
        report["tron_provider"] = _provider_report(
            settings,
            evidence_at=None,
            agreement=None,
            evidence_fresh=None,
        )
        report["kms"] = _kms_report(settings)
        report["execution"] = _execution_report()
        report["alerts"] = []
        report["alert_candidates"] = [
            _alert_candidate("database_unavailable", "critical", "database")
        ]
        await _add_redis_health(report, settings, redis_ping)
        return _finish_report(report)

    report = _base_report(
        current_time,
        migration_head=str(migration_head),
        database_status="healthy",
    )
    report["migration"] = {
        "status": "healthy",
        "current": migration_head,
        "expected": MIGRATION_EXPECTATION,
    }
    treasury_by_name = {item.worker_name: item for item in treasury_statuses}
    workers = _disabled_or_unavailable_workers(settings, current_time)
    workers["deposit_credit_dispatcher"] = _persisted_worker_report(
        treasury_by_name.get("tron_deposit_credit_dispatcher"),
        enabled=settings.tron_deposit_worker_enabled,
        max_age=settings.tron_deposit_health_max_age_seconds,
        now=current_time,
    )
    workers["deposit_observer"] = _deposit_worker_report(
        deposit_status,
        enabled=settings.tron_deposit_worker_enabled,
        max_age=settings.tron_deposit_health_max_age_seconds,
        now=current_time,
    )
    worker_bindings = {
        "telegram_bot": ("telegram_polling_bot", True),
        "background_worker": ("telegram_bot_process", True),
        "withdrawal_reconciliation": (
            "tron_withdrawal_reconciliation",
            settings.tron_withdrawal_reconciliation_enabled,
        ),
        "treasury_chain_reconciliation": (
            "treasury_chain_reconciliation",
            settings.treasury_chain_reconciliation_enabled,
        ),
        "treasury_outbox": (
            "treasury_outbox_recovery",
            settings.treasury_outbox_recovery_enabled
            and settings.treasury_payout_processing_enabled
            and settings.treasury_outbox_release_enabled,
        ),
        "treasury_clearing": (
            "treasury_clearing_reconciliation",
            settings.treasury_clearing_reconciliation_enabled,
        ),
        "bingx_reconciliation": (
            "treasury_bingx_reconciliation",
            settings.treasury_bingx_reconciliation_enabled
            and settings.bingx_deposit_history_enabled,
        ),
    }
    for key, (worker_name, enabled) in worker_bindings.items():
        workers[key] = _persisted_worker_report(
            treasury_by_name.get(worker_name),
            enabled=enabled,
            max_age=settings.treasury_worker_health_max_age_seconds,
            now=current_time,
        )
    instance_max_ages = {
        "telegram_bot_process": settings.treasury_worker_health_max_age_seconds,
        "telegram_polling_bot": settings.treasury_worker_health_max_age_seconds,
        "tron-mainnet-deposit": settings.tron_deposit_health_max_age_seconds,
        "tron_deposit_credit_dispatcher": settings.tron_deposit_health_max_age_seconds,
        "tron_withdrawal_reconciliation": settings.treasury_worker_health_max_age_seconds,
        "treasury_chain_reconciliation": settings.treasury_worker_health_max_age_seconds,
        "treasury_outbox_recovery": settings.treasury_worker_health_max_age_seconds,
        "treasury_clearing_reconciliation": settings.treasury_worker_health_max_age_seconds,
        "treasury_bingx_reconciliation": settings.treasury_worker_health_max_age_seconds,
    }
    _add_worker_instance_reports(
        workers,
        worker_instances,
        worker_leases,
        max_ages=instance_max_ages,
        now=current_time,
    )
    report["workers"] = workers
    provider = _provider_report(
        settings,
        evidence_at=evidence_at,
        agreement=readiness.provider_agreement_healthy,
        evidence_fresh=readiness.treasury_liquidity_evidence_fresh,
    )
    report["tron_provider"] = provider
    report["kms"] = _kms_report(settings)
    report["execution"] = _execution_report(
        mainnet_active=(
            mainnet_network.is_active if mainnet_network is not None else None
        ),
        usdt_active=mainnet_usdt.is_active if mainnet_usdt is not None else None,
    )
    report["alerts"] = [
        {
            "type": alert.alert_type,
            "severity": alert.severity,
            "delivery_state": alert.delivery_state,
            "first_seen_at": alert.first_seen_at.isoformat(),
            "last_seen_at": alert.last_seen_at.isoformat(),
            "occurrences": alert.occurrence_count,
            "last_error_category": _safe_category_or_none(
                alert.last_error_category
            ),
        }
        for alert in alert_rows
    ]
    candidates: list[dict[str, str]] = []
    for key, item in workers.items():
        if item["status"] in {"unavailable", "degraded"}:
            worker_name = str(item.get("worker_name") or key)
            candidates.append(_alert_candidate("worker_stale", "high", worker_name))
        failure_count = item.get("consecutive_failures")
        if isinstance(failure_count, int) and failure_count >= 3:
            candidates.append(
                _alert_candidate(
                    "repeated_worker_failures",
                    "high",
                    str(item.get("worker_name") or key),
                )
            )
        instances = item.get("instances")
        if isinstance(instances, list):
            stale_instances = [
                instance
                for instance in instances
                if isinstance(instance, dict)
                and instance.get("lifecycle_state") == "stale"
            ]
            active_instances = [
                instance
                for instance in instances
                if isinstance(instance, dict)
                and instance.get("lifecycle_state") == "active"
            ]
            worker_name = str(item.get("worker_name") or "")
            healthy_sibling = any(
                instance.get("status") == "healthy"
                for instance in active_instances
            )
            if stale_instances:
                scope = (
                    str(stale_instances[0].get("instance_id") or worker_name)
                    if len(stale_instances) == 1 and healthy_sibling
                    else worker_name or key
                )
                candidates.append(_alert_candidate("worker_stale", "high", scope))
            if (
                worker_name in SINGLE_INSTANCE_WORKERS
                and len(active_instances) > 1
            ):
                candidates.append(
                    _alert_candidate(
                        "duplicate_worker_instance",
                        "high",
                        worker_name,
                    )
                )
            for instance in instances:
                if (
                    isinstance(instance, dict)
                    and instance.get("state") == "stopping"
                    and instance.get("lifecycle_state") == "stale"
                    and instance.get("status") == "stale"
                ):
                    candidates.append(
                        _alert_candidate(
                            "worker_shutdown_failed",
                            "high",
                            str(instance.get("instance_id")),
                        )
                    )
            for instance in active_instances:
                if (
                    worker_name in SINGLE_INSTANCE_WORKERS
                    and instance.get("lease_status") != "held"
                ):
                    candidates.append(
                        _alert_candidate(
                            "worker_lease_lost",
                            "high",
                            str(instance.get("instance_id")),
                        )
                    )
    instances_by_name: dict[str, list[OperationalWorkerInstance]] = {}
    for instance in worker_instances:
        instances_by_name.setdefault(instance.worker_name, []).append(instance)
    for worker_name in SINGLE_INSTANCE_WORKERS:
        recent_starts: list[OperationalWorkerInstance] = []
        for instance in instances_by_name.get(worker_name, []):
            started_at = _utc(instance.process_started_at)
            if (
                started_at is not None
                and started_at >= current_time - timedelta(hours=1)
            ):
                recent_starts.append(instance)
        if len(recent_starts) >= 3:
            candidates.append(
                _alert_candidate("worker_restart_loop", "high", worker_name)
            )
    for event in recent_instance_events:
        instance = next(
            (
                item
                for item in worker_instances
                if item.instance_id == event.instance_id
            ),
            None,
        )
        duplicate_attempt = event.error_category == "LeaseNotAcquired"
        candidates.append(
            _alert_candidate(
                "duplicate_worker_instance"
                if duplicate_attempt
                else "worker_lease_lost",
                "high",
                instance.worker_name
                if duplicate_attempt and instance is not None
                else str(event.instance_id),
            )
        )
    if readiness.provider_agreement_healthy is False:
        candidates.append(
            _alert_candidate("provider_disagreement", "critical", "tron_provider")
        )
    if readiness.treasury_liquidity_evidence_fresh is False or evidence_at is None:
        candidates.append(
            _alert_candidate("liquidity_evidence_stale", "high", "tron_liquidity")
        )
    if uncertain_payout_count:
        candidates.append(
            _alert_candidate(
                "payout_reconciliation_uncertain",
                "high",
                "treasury_payouts",
            )
        )
    if (
        financial_execution.FINANCIAL_EXECUTION_ENABLED
        or (mainnet_network is not None and mainnet_network.is_active)
        or (mainnet_usdt is not None and mainnet_usdt.is_active)
    ):
        candidates.append(
            _alert_candidate("execution_gate_unexpected", "critical", "execution")
        )
    report["alert_candidates"] = list(
        {
            (candidate["alert_type"], candidate["scope"]): candidate
            for candidate in candidates
        }.values()
    )
    await _add_redis_health(report, settings, redis_ping)
    return _finish_report(report)


def _add_worker_instance_reports(
    workers: dict[str, dict[str, object]],
    instances: list[OperationalWorkerInstance],
    leases: list[OperationalWorkerLease],
    *,
    max_ages: dict[str, int],
    now: datetime,
) -> None:
    report_names = {
        "telegram_bot": "telegram_polling_bot",
        "background_worker": "telegram_bot_process",
        "deposit_observer": "tron-mainnet-deposit",
        "deposit_credit_dispatcher": "tron_deposit_credit_dispatcher",
        "withdrawal_reconciliation": "tron_withdrawal_reconciliation",
        "treasury_chain_reconciliation": "treasury_chain_reconciliation",
        "treasury_outbox": "treasury_outbox_recovery",
        "treasury_clearing": "treasury_clearing_reconciliation",
        "bingx_reconciliation": "treasury_bingx_reconciliation",
    }
    grouped: dict[str, list[OperationalWorkerInstance]] = {}
    for instance in instances:
        grouped.setdefault(instance.worker_name, []).append(instance)
    lease_by_name = {lease.worker_name: lease for lease in leases}
    for report_key, worker_name in report_names.items():
        report = workers[report_key]
        enabled = report["status"] != "disabled_by_policy"
        worker_instances = grouped.get(worker_name, [])
        lease = lease_by_name.get(worker_name)
        rendered: list[dict[str, object]] = []
        for instance in worker_instances:
            heartbeat = _utc(instance.last_heartbeat_at)
            stale = (
                instance.state not in {"stopped"}
                and (
                    heartbeat is None
                    or now - heartbeat
                    > timedelta(seconds=max_ages[worker_name])
                )
            )
            lifecycle = (
                "stopped"
                if instance.state == "stopped"
                else "stale"
                if stale
                else "active"
            )
            lease_status: str | None = None
            if worker_name in SINGLE_INSTANCE_WORKERS:
                lease_expires_at = _utc(lease.expires_at) if lease else None
                if lease is None:
                    lease_status = "not_acquired"
                elif lease.released_at is not None:
                    lease_status = "released"
                elif lease_expires_at is None or lease_expires_at <= now:
                    lease_status = "expired"
                elif lease.instance_id == instance.instance_id:
                    lease_status = "held"
                else:
                    lease_status = "held_by_another_instance"
            rendered.append(
                {
                    "worker_name": worker_name,
                    "instance_id": str(instance.instance_id),
                    "lifecycle_state": lifecycle,
                    "state": instance.state,
                    "status": "stale" if stale else instance.state,
                    "process_started_at": _iso(instance.process_started_at),
                    "host_identity": instance.host_identity,
                    "process_id": instance.process_id,
                    "application_version": instance.application_version,
                    "last_heartbeat_at": _iso(heartbeat),
                    "last_attempted_at": _iso(instance.last_attempted_at),
                    "last_successful_run_at": _iso(
                        instance.last_successful_run_at
                    ),
                    "uptime_seconds": max(
                        0,
                        int(
                            (
                                (instance.stopped_at or now)
                                - instance.process_started_at
                            ).total_seconds()
                        ),
                    ),
                    "consecutive_failures": instance.consecutive_failures,
                    "error_category": _safe_category_or_none(
                        instance.last_error_code
                    ),
                    "lease_status": lease_status,
                    "lease_expires_at": (
                        _iso(lease.expires_at)
                        if lease is not None
                        and lease.instance_id == instance.instance_id
                        and lease.released_at is None
                        else None
                    ),
                }
            )
        report["worker_name"] = worker_name
        report["instances"] = rendered
        report["aggregate_status"] = report["status"]
        if not enabled or not worker_instances:
            continue
        statuses = [str(instance["status"]) for instance in rendered]
        active_instances = [
            instance
            for instance in rendered
            if instance["lifecycle_state"] == "active"
        ]
        active_statuses = [str(instance["status"]) for instance in active_instances]
        stale_exists = "stale" in statuses
        lease_lost = (
            worker_name in SINGLE_INSTANCE_WORKERS
            and any(
                instance["lease_status"] != "held"
                for instance in active_instances
            )
        )
        if "healthy" in active_statuses:
            report["status"] = (
                "degraded"
                if stale_exists
                or any(status != "healthy" for status in active_statuses)
                or lease_lost
                else "healthy"
            )
            report["reason"] = (
                "instance_stale"
                if stale_exists
                else "lease_lost"
                if lease_lost
                else "some_instances_degraded"
                if report["status"] == "degraded"
                else "ok"
            )
        elif active_instances:
            report["status"] = "degraded"
            report["reason"] = "no_healthy_instances"
        elif stale_exists:
            report["status"] = "unavailable"
            report["reason"] = "heartbeat_stale"
        else:
            report["status"] = "unavailable"
            report["reason"] = "all_instances_stopped"
        report["aggregate_status"] = report["status"]


async def _add_redis_health(
    report: dict[str, object],
    settings: Settings,
    redis_ping: Callable[[], Awaitable[object]] | None,
) -> None:
    if not settings.redis_url.strip():
        report["redis"] = {"status": "configuration_missing", "optional": True}
        return
    if redis_ping is None:
        report["redis"] = {"status": "unavailable", "error_category": "probe_missing"}
        return
    try:
        async with asyncio.timeout(2):
            await redis_ping()
        report["redis"] = {"status": "healthy", "optional": True}
    except (RedisError, TimeoutError, OSError) as exc:
        report["redis"] = {
            "status": "unavailable",
            "optional": True,
            "error_category": _safe_error_category(exc),
        }


def _base_report(
    now: datetime,
    *,
    migration_head: str | None,
    database_status: str,
) -> dict[str, object]:
    return {
        "generated_at": now.isoformat(),
        "overall_status": "healthy",
        "database": {
            "status": database_status,
            "migration_head": migration_head,
        },
        "migration": {
            "status": "unknown",
            "current": migration_head,
            "expected": MIGRATION_EXPECTATION,
        },
        "workers": {},
        "redis": {"status": "unknown"},
        "tron_provider": {},
        "kms": {},
        "execution": {},
        "alerts": [],
        "alert_candidates": [],
    }


def _disabled_or_unavailable_workers(
    settings: Settings,
    now: datetime,
) -> dict[str, dict[str, object]]:
    del now
    configured = {
        "telegram_bot": True,
        "background_worker": True,
        "deposit_observer": settings.tron_deposit_worker_enabled,
        "deposit_credit_dispatcher": settings.tron_deposit_worker_enabled,
        "withdrawal_reconciliation": settings.tron_withdrawal_reconciliation_enabled,
        "treasury_chain_reconciliation": settings.treasury_chain_reconciliation_enabled,
        "treasury_outbox": (
            settings.treasury_outbox_recovery_enabled
            and settings.treasury_payout_processing_enabled
            and settings.treasury_outbox_release_enabled
        ),
        "treasury_clearing": settings.treasury_clearing_reconciliation_enabled,
        "bingx_reconciliation": (
            settings.treasury_bingx_reconciliation_enabled
            and settings.bingx_deposit_history_enabled
        ),
    }
    return {
        key: {
            "status": "unavailable" if enabled else "disabled_by_policy",
            "worker_name": key,
            "reason": "heartbeat_missing" if enabled else "worker_disabled",
            "worker_version": None,
            "last_successful_run_at": None,
            "last_attempted_at": None,
            "last_heartbeat_at": None,
            "consecutive_failures": 0,
            "error_category": None,
        }
        for key, enabled in configured.items()
    }


def _persisted_worker_report(
    row: TreasuryWorkerStatus | None,
    *,
    enabled: bool,
    max_age: int,
    now: datetime,
) -> dict[str, object]:
    if not enabled:
        return _worker_missing("disabled_by_policy", "worker_disabled")
    if row is None:
        return _worker_missing("unavailable", "heartbeat_missing")
    heartbeat = _utc(row.last_heartbeat_at)
    status = row.state
    reason = "ok"
    if heartbeat is None or now - heartbeat > timedelta(seconds=max_age):
        status, reason = "unavailable", "heartbeat_stale"
    elif row.state == "stopped":
        status, reason = "unavailable", "worker_stopped"
    elif row.state != "healthy":
        status, reason = "degraded", "worker_not_healthy"
    return {
        "status": status,
        "worker_name": row.worker_name,
        "worker_version": row.worker_version,
        "reason": reason,
        "last_successful_run_at": _iso(row.last_successful_run_at),
        "last_attempted_at": _iso(row.last_attempted_at),
        "last_heartbeat_at": _iso(heartbeat),
        "consecutive_failures": row.consecutive_failures,
        "error_category": _safe_category_or_none(row.last_error_code),
    }


def _deposit_worker_report(
    row: TronDepositWorkerStatus | None,
    *,
    enabled: bool,
    max_age: int,
    now: datetime,
) -> dict[str, object]:
    if not enabled:
        return _worker_missing("disabled_by_policy", "worker_disabled")
    if row is None:
        return _worker_missing("unavailable", "heartbeat_missing")
    heartbeat = _utc(row.last_heartbeat_at)
    status, reason = row.state, "ok"
    if heartbeat is None or now - heartbeat > timedelta(seconds=max_age):
        status, reason = "unavailable", "heartbeat_stale"
    elif row.state == "stopped":
        status, reason = "unavailable", "worker_stopped"
    elif row.state != "healthy":
        status, reason = "degraded", "worker_not_healthy"
    return {
        "status": status,
        "worker_name": row.worker_name,
        "worker_version": row.worker_version,
        "reason": reason,
        "last_successful_run_at": _iso(row.last_successful_scan_at),
        "last_attempted_at": _iso(row.last_attempted_at),
        "last_heartbeat_at": _iso(heartbeat),
        "consecutive_failures": row.consecutive_failures,
        "error_category": _safe_category_or_none(row.last_error_code),
    }


def _worker_missing(status: str, reason: str) -> dict[str, object]:
    return {
        "status": status,
        "worker_name": None,
        "worker_version": None,
        "reason": reason,
        "last_successful_run_at": None,
        "last_attempted_at": None,
        "last_heartbeat_at": None,
        "consecutive_failures": 0,
        "error_category": None,
    }


def _set_unavailable_reason(
    workers: dict[str, dict[str, object]],
    reason: str,
) -> None:
    for worker in workers.values():
        if worker["status"] == "unavailable":
            worker["reason"] = reason


def _provider_report(
    settings: Settings,
    *,
    evidence_at: datetime | None,
    agreement: bool | None,
    evidence_fresh: bool | None,
) -> dict[str, object]:
    configured = bool(
        settings.tron_mainnet_rpc_url.strip()
        and settings.tron_mainnet_secondary_rpc_url.strip()
        and settings.tron_mainnet_primary_provider_id.strip()
        and settings.tron_mainnet_secondary_provider_id.strip()
        and settings.tron_mainnet_primary_provider_id
        != settings.tron_mainnet_secondary_provider_id
        and settings.treasury_tron_mainnet_address.strip()
    )
    if not configured:
        state = "configuration_missing"
    elif agreement is False:
        state = "degraded"
    elif evidence_fresh is False or evidence_at is None:
        state = "stale_evidence"
    elif agreement is True and evidence_fresh is True:
        state = "healthy"
    else:
        state = "degraded"
    return {
        "status": state,
        "primary_rpc_configured": bool(settings.tron_mainnet_rpc_url.strip()),
        "secondary_rpc_configured": bool(
            settings.tron_mainnet_secondary_rpc_url.strip()
        ),
        "provider_agreement_healthy": agreement,
        "liquidity_evidence_fresh": evidence_fresh,
        "last_successful_evidence_at": _iso(evidence_at),
    }


def _kms_report(settings: Settings) -> dict[str, object]:
    configured = aws_kms_configuration_present(settings)
    if settings.treasury_signing_mode == "disabled":
        state = "disabled_by_policy"
    elif settings.treasury_signing_mode == "kms" and not configured:
        state = "configuration_missing"
    else:
        state = "unavailable"
    return {
        "status": state,
        "signer_interface_present": True,
        "aws_kms_adapter_implemented": False,
        "aws_kms_configured": configured,
        "kms_connectivity_verified": False,
        "signer_identity_verified": False,
        "production_signer_approved": False,
    }


def _execution_report(
    *,
    mainnet_active: bool | None = None,
    usdt_active: bool | None = None,
) -> dict[str, object]:
    enabled = financial_execution.FINANCIAL_EXECUTION_ENABLED
    activation_state = (
        "unknown"
        if mainnet_active is None or usdt_active is None
        else "active"
        if mainnet_active or usdt_active
        else "inactive"
    )
    return {
        "status": (
            "degraded"
            if enabled or activation_state == "active"
            else "disabled_by_policy"
            if activation_state == "inactive"
            else "configuration_missing"
        ),
        "financial_execution_enabled": enabled,
        "execution_permitted": False,
        "mainnet_activation_state": (
            "unknown" if mainnet_active is None else "active" if mainnet_active else "inactive"
        ),
        "usdt_activation_state": (
            "unknown" if usdt_active is None else "active" if usdt_active else "inactive"
        ),
    }


def _alert_candidate(
    alert_type: str,
    severity: str,
    scope: str,
) -> dict[str, str]:
    return {"alert_type": alert_type, "severity": severity, "scope": scope}


def _finish_report(report: dict[str, object]) -> dict[str, object]:
    components = (
        report["database"],
        report["migration"],
        report["workers"],
        report["tron_provider"],
        report["kms"],
        report["execution"],
        report["redis"],
    )
    degraded = False
    for component in components:
        if not isinstance(component, dict):
            continue
        statuses = (
            [item.get("status") for item in component.values() if isinstance(item, dict)]
            if "status" not in component
            else [component.get("status")]
        )
        for status in statuses:
            if status in {"unavailable", "degraded", "stale_evidence"}:
                degraded = True
            if (
                status == "configuration_missing"
                and not component.get("optional")
            ):
                degraded = True
    if degraded:
        report["overall_status"] = "degraded"
    return report


def _safe_error_category(error: BaseException | str | None) -> str | None:
    if error is None:
        return None
    candidate = type(error).__name__ if isinstance(error, BaseException) else error
    return candidate if _SAFE_CATEGORY.fullmatch(candidate) else "unknown_error"


def _safe_category_or_none(value: str | None) -> str | None:
    if value is None:
        return None
    return value if _SAFE_CATEGORY.fullmatch(value) else "unknown_error"


def _utc(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is None or value.utcoffset() is None:
        return None
    return value.astimezone(UTC)


def _iso(value: datetime | None) -> str | None:
    normalized = _utc(value)
    return normalized.isoformat() if normalized is not None else None
