from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.workers.main as worker_main
import app.workers.operations_monitoring as operations_worker


class _Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    def begin(self):
        return self


class _StoppedEvent:
    def is_set(self):
        return True

    def set(self):
        return None


class _RunningEvent:
    def __init__(self):
        self._is_set = False

    def is_set(self):
        return self._is_set

    def set(self):
        self._is_set = True


@pytest.mark.asyncio
@pytest.mark.parametrize("lease_acquired", [False, True])
async def test_worker_seeds_only_after_acquiring_singleton_lease(
    monkeypatch, lease_acquired
):
    events = []
    bot = SimpleNamespace(session=SimpleNamespace(close=AsyncMock()))
    database_engine = SimpleNamespace(dispose=AsyncMock())
    redis_close = AsyncMock()
    logger = SimpleNamespace(
        info=lambda *_args, **_kwargs: None,
        error=lambda *_args, **_kwargs: None,
        warning=lambda *_args, **_kwargs: None,
        exception=lambda *_args, **_kwargs: None,
    )

    async def acquire_lease(*_args, **_kwargs):
        events.append("lease")
        return lease_acquired

    async def seed(*_args, **_kwargs):
        events.append("seed")

    def create_bot(*_args):
        events.append("bot")
        return bot

    class _Loop:
        def add_signal_handler(self, *_args, **_kwargs):
            return None

    monkeypatch.setattr(
        worker_main,
        "get_settings",
        lambda: SimpleNamespace(log_level="INFO"),
    )
    monkeypatch.setattr(worker_main, "setup_logging", lambda *_args: None)
    monkeypatch.setattr(worker_main, "get_logger", lambda *_args: logger)
    monkeypatch.setattr(worker_main, "create_bot", create_bot)
    monkeypatch.setattr(worker_main, "AdapterRegistry", lambda *_args: object())
    monkeypatch.setattr(worker_main, "WatcherService", lambda *_args: object())
    monkeypatch.setattr(worker_main, "SessionLocal", _Session)
    monkeypatch.setattr(worker_main, "engine", database_engine)
    monkeypatch.setattr(worker_main, "close_redis", redis_close)
    monkeypatch.setattr(worker_main, "seed_networks", seed)
    monkeypatch.setattr(
        worker_main,
        "worker_process_identity",
        lambda *_args: SimpleNamespace(instance_id="worker-instance"),
    )
    monkeypatch.setattr(
        worker_main,
        "record_treasury_worker_status",
        AsyncMock(),
    )
    monkeypatch.setattr(worker_main, "acquire_worker_lease", acquire_lease)
    monkeypatch.setattr(
        worker_main,
        "release_worker_lease",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(worker_main.asyncio, "Event", _StoppedEvent)
    monkeypatch.setattr(
        worker_main.asyncio,
        "get_running_loop",
        lambda: _Loop(),
    )

    await worker_main.main()

    assert events == (
        ["lease", "bot", "seed"] if lease_acquired else ["lease"]
    )
    if lease_acquired:
        bot.session.close.assert_awaited_once()
    else:
        bot.session.close.assert_not_awaited()
    redis_close.assert_awaited_once()
    database_engine.dispose.assert_awaited_once()


@pytest.mark.asyncio
async def test_worker_startup_database_failure_closes_resources_without_creating_bot(
    monkeypatch,
):
    logger = SimpleNamespace(
        info=lambda *_args, **_kwargs: None,
        error=lambda *_args, **_kwargs: None,
        warning=lambda *_args, **_kwargs: None,
        exception=lambda *_args, **_kwargs: None,
    )
    database_engine = SimpleNamespace(dispose=AsyncMock())
    redis_close = AsyncMock()
    create_bot = MagicMock()

    monkeypatch.setattr(
        worker_main,
        "get_settings",
        lambda: SimpleNamespace(log_level="INFO"),
    )
    monkeypatch.setattr(worker_main, "setup_logging", lambda *_args: None)
    monkeypatch.setattr(worker_main, "get_logger", lambda *_args: logger)
    monkeypatch.setattr(worker_main, "create_bot", create_bot)
    monkeypatch.setattr(worker_main, "SessionLocal", _Session)
    monkeypatch.setattr(worker_main, "engine", database_engine)
    monkeypatch.setattr(worker_main, "close_redis", redis_close)
    monkeypatch.setattr(
        worker_main,
        "worker_process_identity",
        lambda *_args: SimpleNamespace(instance_id="worker-instance"),
    )
    monkeypatch.setattr(
        worker_main,
        "record_treasury_worker_status",
        AsyncMock(side_effect=RuntimeError("database unavailable")),
    )

    with pytest.raises(RuntimeError, match="database unavailable"):
        await worker_main.main()

    create_bot.assert_not_called()
    redis_close.assert_awaited_once()
    database_engine.dispose.assert_awaited_once()


@pytest.mark.asyncio
async def test_worker_seed_failure_releases_lease_and_closes_resources(monkeypatch):
    bot = SimpleNamespace(session=SimpleNamespace(close=AsyncMock()))
    database_engine = SimpleNamespace(dispose=AsyncMock())
    redis_close = AsyncMock()
    logger = SimpleNamespace(
        info=lambda *_args, **_kwargs: None,
        error=lambda *_args, **_kwargs: None,
        warning=lambda *_args, **_kwargs: None,
        exception=lambda *_args, **_kwargs: None,
    )

    class _Loop:
        def add_signal_handler(self, *_args, **_kwargs):
            return None

    async def record_worker_status(*_args, **kwargs):
        if kwargs["state"] == "stopping":
            raise RuntimeError("shutdown status failed")

    monkeypatch.setattr(
        worker_main,
        "get_settings",
        lambda: SimpleNamespace(log_level="INFO"),
    )
    monkeypatch.setattr(worker_main, "setup_logging", lambda *_args: None)
    monkeypatch.setattr(worker_main, "get_logger", lambda *_args: logger)
    monkeypatch.setattr(worker_main, "create_bot", lambda *_args: bot)
    monkeypatch.setattr(worker_main, "AdapterRegistry", lambda *_args: object())
    monkeypatch.setattr(worker_main, "WatcherService", lambda *_args: object())
    monkeypatch.setattr(worker_main, "SessionLocal", _Session)
    monkeypatch.setattr(worker_main, "engine", database_engine)
    monkeypatch.setattr(worker_main, "close_redis", redis_close)
    monkeypatch.setattr(
        worker_main,
        "seed_networks",
        AsyncMock(side_effect=RuntimeError("seed failed")),
    )
    monkeypatch.setattr(
        worker_main,
        "worker_process_identity",
        lambda *_args: SimpleNamespace(instance_id="worker-instance"),
    )
    monkeypatch.setattr(
        worker_main,
        "record_treasury_worker_status",
        AsyncMock(side_effect=record_worker_status),
    )
    monkeypatch.setattr(
        worker_main,
        "acquire_worker_lease",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        worker_main,
        "release_worker_lease",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(worker_main.asyncio, "Event", _StoppedEvent)
    monkeypatch.setattr(
        worker_main.asyncio,
        "get_running_loop",
        lambda: _Loop(),
    )

    with pytest.raises(RuntimeError, match="seed failed"):
        await worker_main.main()

    worker_main.release_worker_lease.assert_awaited_once()
    bot.session.close.assert_awaited_once()
    redis_close.assert_awaited_once()
    database_engine.dispose.assert_awaited_once()


@pytest.mark.asyncio
async def test_worker_resource_cleanup_continues_in_order_after_errors(monkeypatch):
    events = []

    async def close_bot():
        events.append("bot")
        raise RuntimeError("bot close failed")

    async def close_redis():
        events.append("redis")
        raise RuntimeError("Redis close failed")

    bot = SimpleNamespace(
        session=SimpleNamespace(close=AsyncMock(side_effect=close_bot))
    )
    redis_close = AsyncMock(side_effect=close_redis)
    database_engine = SimpleNamespace(
        dispose=AsyncMock(side_effect=lambda: events.append("database"))
    )
    logger = SimpleNamespace(error=MagicMock())

    monkeypatch.setattr(worker_main, "close_redis", redis_close)
    monkeypatch.setattr(worker_main, "engine", database_engine)

    await worker_main._close_worker_resources(bot, logger)

    assert events == ["bot", "redis", "database"]
    bot.session.close.assert_awaited_once()
    redis_close.assert_awaited_once()
    database_engine.dispose.assert_awaited_once()


@pytest.mark.asyncio
async def test_worker_does_not_run_jobs_after_lease_renewal_fails(monkeypatch):
    bot = SimpleNamespace(session=SimpleNamespace(close=AsyncMock()))
    database_engine = SimpleNamespace(dispose=AsyncMock())
    redis_close = AsyncMock()
    watcher = SimpleNamespace(run_once=AsyncMock())
    payout_worker = SimpleNamespace(run_once=AsyncMock())
    logger = SimpleNamespace(
        info=lambda *_args, **_kwargs: None,
        error=lambda *_args, **_kwargs: None,
        warning=lambda *_args, **_kwargs: None,
        exception=lambda *_args, **_kwargs: None,
    )

    class _Loop:
        def add_signal_handler(self, *_args, **_kwargs):
            return None

    class _Task:
        def cancel(self):
            return None

    def create_task(coroutine):
        coroutine.close()
        return _Task()

    monkeypatch.setattr(
        worker_main,
        "get_settings",
        lambda: SimpleNamespace(log_level="INFO"),
    )
    monkeypatch.setattr(worker_main, "setup_logging", lambda *_args: None)
    monkeypatch.setattr(worker_main, "get_logger", lambda *_args: logger)
    monkeypatch.setattr(worker_main, "create_bot", lambda *_args: bot)
    monkeypatch.setattr(worker_main, "AdapterRegistry", lambda *_args: object())
    monkeypatch.setattr(worker_main, "WatcherService", lambda *_args: watcher)
    monkeypatch.setattr(
        worker_main,
        "FeePayoutCreationWorker",
        lambda *_args: payout_worker,
    )
    monkeypatch.setattr(worker_main, "SessionLocal", _Session)
    monkeypatch.setattr(worker_main, "engine", database_engine)
    monkeypatch.setattr(worker_main, "close_redis", redis_close)
    monkeypatch.setattr(worker_main, "seed_networks", AsyncMock())
    monkeypatch.setattr(
        worker_main,
        "worker_process_identity",
        lambda *_args: SimpleNamespace(instance_id="worker-instance"),
    )
    monkeypatch.setattr(
        worker_main,
        "record_treasury_worker_status",
        AsyncMock(),
    )
    monkeypatch.setattr(
        worker_main,
        "acquire_worker_lease",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        worker_main,
        "renew_worker_lease",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        worker_main,
        "release_worker_lease",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(worker_main.asyncio, "Event", _RunningEvent)
    monkeypatch.setattr(worker_main.asyncio, "get_running_loop", lambda: _Loop())
    monkeypatch.setattr(worker_main.asyncio, "create_task", create_task)
    monkeypatch.setattr(
        worker_main.asyncio,
        "gather",
        AsyncMock(return_value=[]),
    )

    await worker_main.main()

    payout_worker.run_once.assert_not_awaited()
    watcher.run_once.assert_not_awaited()
    worker_main.release_worker_lease.assert_awaited_once()
    bot.session.close.assert_awaited_once()
    redis_close.assert_awaited_once()
    database_engine.dispose.assert_awaited_once()


@pytest.mark.asyncio
async def test_operations_monitor_closes_resources_after_health_check_failure(monkeypatch):
    bot = SimpleNamespace(session=SimpleNamespace(close=AsyncMock()))
    database_engine = SimpleNamespace(dispose=AsyncMock())
    redis_close = AsyncMock()
    logger = SimpleNamespace(error=lambda *_args, **_kwargs: None)
    settings = SimpleNamespace(
        log_level="INFO",
        operations_alerts_enabled=True,
        admin_ids="1",
        operations_alert_rate_limit_seconds=300,
    )

    monkeypatch.setattr(operations_worker, "get_settings", lambda: settings)
    monkeypatch.setattr(operations_worker, "setup_logging", lambda *_args: None)
    monkeypatch.setattr(operations_worker, "get_logger", lambda *_args: logger)
    monkeypatch.setattr(operations_worker, "create_bot", lambda *_args: bot)
    monkeypatch.setattr(
        operations_worker,
        "AdminTelegramAlertAdapter",
        lambda *_args: object(),
    )
    monkeypatch.setattr(
        operations_worker,
        "OperationalAlertService",
        lambda *_args, **_kwargs: object(),
    )
    monkeypatch.setattr(
        operations_worker,
        "build_operational_health_report",
        AsyncMock(side_effect=RuntimeError("health check failed")),
    )
    monkeypatch.setattr(operations_worker, "close_redis", redis_close)
    monkeypatch.setattr(operations_worker, "engine", database_engine)

    with pytest.raises(RuntimeError, match="health check failed"):
        await operations_worker._run(once=True)

    bot.session.close.assert_awaited_once()
    redis_close.assert_awaited_once()
    database_engine.dispose.assert_awaited_once()
