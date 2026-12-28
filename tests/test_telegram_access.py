from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import Message
from sqlalchemy.dialects.postgresql import dialect

from app.bot.handlers import user_access
from app.bot.middlewares.access_control import AccessControlMiddleware
from app.core.config import Settings
from app.database.enums import UserStatus
from app.database.models import TelegramUserAccessEvent
from app.services.telegram_access_service import TelegramAccessService


def _settings(**updates: object) -> Settings:
    values: dict[str, object] = {
        "TELEGRAM_BOT_TOKEN": "123456789:test-token-for-tests",
        "REDIS_URL": "redis://127.0.0.1:6379/0",
    }
    values.update(updates)
    return Settings(_env_file=None, **values)


def _message(*, telegram_id: int, text: str) -> MagicMock:
    message = MagicMock(spec=Message)
    message.from_user = SimpleNamespace(id=telegram_id)
    message.text = text
    message.answer = AsyncMock()
    return message


@pytest.mark.asyncio
async def test_pending_user_cannot_reach_telegram_handlers() -> None:
    message = _message(telegram_id=42, text="My Wallet")
    session = MagicMock()
    session.get = AsyncMock(return_value=SimpleNamespace(status="pending"))
    session.scalar = AsyncMock(return_value=SimpleNamespace(status=UserStatus.ACTIVE))
    handler = AsyncMock(return_value="handled")
    middleware = AccessControlMiddleware(_settings())

    result = await middleware(handler, message, {"session": session})

    assert result is None
    handler.assert_not_awaited()
    message.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_approved_user_can_reach_telegram_handlers() -> None:
    message = _message(telegram_id=42, text="My Wallet")
    session = MagicMock()
    session.get = AsyncMock(return_value=SimpleNamespace(status="approved"))
    session.scalar = AsyncMock(return_value=SimpleNamespace(status=UserStatus.ACTIVE))
    handler = AsyncMock(return_value="handled")
    middleware = AccessControlMiddleware(_settings())

    result = await middleware(handler, message, {"session": session})

    assert result == "handled"
    handler.assert_awaited_once()
    message.answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_is_allowed_to_submit_access_request() -> None:
    message = _message(telegram_id=42, text="/start")
    handler = AsyncMock(return_value="handled")

    result = await AccessControlMiddleware(_settings())(handler, message, {})

    assert result == "handled"
    handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_configured_admin_can_approve_user(monkeypatch) -> None:
    message = _message(telegram_id=10, text="/approve 42")
    session = SimpleNamespace(commit=AsyncMock())
    approved_user = SimpleNamespace(telegram_id=42)
    approve = AsyncMock(return_value=approved_user)
    monkeypatch.setattr(user_access.TelegramAccessService, "approve", approve)

    await user_access.approve_user(
        message,
        session,
        _settings(ADMIN_IDS="10"),
    )

    approve.assert_awaited_once_with(42, 10, username=None, language=None)
    session.commit.assert_awaited_once()
    message.answer.assert_awaited_once()
    assert message.answer.await_args.args[0] == "✅ Доступ открыт для <code>42</code>."
    assert message.answer.await_args.kwargs["parse_mode"] == "HTML"


@pytest.mark.asyncio
async def test_non_admin_cannot_approve_users(monkeypatch) -> None:
    message = _message(telegram_id=11, text="/approve 42")
    approve = AsyncMock()
    monkeypatch.setattr(user_access.TelegramAccessService, "approve", approve)

    await user_access.approve_user(
        message,
        SimpleNamespace(),
        _settings(ADMIN_IDS="10"),
    )

    approve.assert_not_awaited()
    message.answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_configured_admin_can_block_user(monkeypatch) -> None:
    message = _message(telegram_id=10, text="/block 42")
    session = SimpleNamespace(commit=AsyncMock())
    block = AsyncMock()
    monkeypatch.setattr(user_access.TelegramAccessService, "block", block)

    await user_access.block_user(
        message,
        session,
        _settings(ADMIN_IDS="10"),
    )

    block.assert_awaited_once_with(42, 10)
    session.commit.assert_awaited_once()
    message.answer.assert_awaited_once()
    assert message.answer.await_args.args[0] == "❌ Доступ заблокирован для <code>42</code>."


@pytest.mark.asyncio
async def test_non_admin_cannot_block_users(monkeypatch) -> None:
    message = _message(telegram_id=11, text="/block 42")
    block = AsyncMock()
    monkeypatch.setattr(user_access.TelegramAccessService, "block", block)

    await user_access.block_user(
        message,
        SimpleNamespace(),
        _settings(ADMIN_IDS="10"),
    )

    block.assert_not_awaited()
    message.answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_access_review_actions_append_audit_events() -> None:
    session = MagicMock()
    session.execute = AsyncMock()
    session.scalar = AsyncMock(return_value=None)
    session.add = MagicMock()
    service = TelegramAccessService(session)

    await service.block(42, 10)

    events = [
        call.args[0]
        for call in session.add.call_args_list
        if isinstance(call.args[0], TelegramUserAccessEvent)
    ]
    assert len(events) == 1
    assert events[0].telegram_id == 42
    assert events[0].event_type == "blocked"
    assert events[0].admin_telegram_id == 10


@pytest.mark.asyncio
async def test_access_request_persists_pending_state_without_creating_user() -> None:
    session = MagicMock()
    session.execute = AsyncMock()
    session.scalar = AsyncMock(return_value=SimpleNamespace(status="pending"))

    status = await TelegramAccessService(session).request_access(
        42,
        "known_user",
        "en",
    )

    statement = session.execute.await_args.args[0]
    sql = str(statement.compile(dialect=dialect()))
    assert status == "pending"
    assert "INSERT INTO telegram_user_access" in sql
    assert "ON CONFLICT (telegram_id)" in sql
    assert "INSERT INTO users" not in sql


@pytest.mark.asyncio
async def test_approval_persists_user_and_review_audit_event() -> None:
    session = MagicMock()
    session.execute = AsyncMock()
    session.scalar = AsyncMock(return_value=SimpleNamespace(telegram_id=42))
    session.add = MagicMock()

    user = await TelegramAccessService(session).approve(
        42,
        10,
        username="known_user",
        language="en",
    )

    statements = [call.args[0] for call in session.execute.call_args_list]
    rendered = [str(statement.compile(dialect=dialect())) for statement in statements]
    events = [
        call.args[0]
        for call in session.add.call_args_list
        if isinstance(call.args[0], TelegramUserAccessEvent)
    ]
    assert user.telegram_id == 42
    assert "INSERT INTO telegram_user_access" in rendered[0]
    assert "INSERT INTO users" in str(session.scalar.await_args.args[0].compile(dialect=dialect()))
    assert len(events) == 1
    assert events[0].event_type == "approved"
    assert events[0].admin_telegram_id == 10
