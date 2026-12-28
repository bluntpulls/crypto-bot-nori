from __future__ import annotations

import os
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.routes.wallets import (
    TronWithdrawalConfirmIn,
    confirm_tron_withdrawal_quote,
)
from app.core.config import Settings
from app.database.models import User
from app.services.withdrawal_pin_service import (
    WithdrawalPinLocked,
    WithdrawalPinService,
)
from scripts.provision_isolated_test_databases import parse_runner_database_url


@pytest.fixture
async def postgres_sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    database_url = os.environ.get("STAGE22_TEST_DATABASE_URL", "")
    if not database_url:
        pytest.skip("Set STAGE22_TEST_DATABASE_URL to isolated PostgreSQL 17")
    try:
        parse_runner_database_url(
            database_url,
            "stage22_test",
            expected_port=int(os.environ.get("NORIX_TEST_DATABASE_PORT", "55433")),
        )
    except ValueError as exc:
        pytest.fail(str(exc))

    engine = create_async_engine(database_url, poolclass=NullPool)
    async with engine.connect() as connection:
        revision = await connection.scalar(text("SELECT version_num FROM alembic_version"))
        if revision != "0080_ledger_status_nonce_lock":
            pytest.fail(
                "Expected migration 0080_ledger_status_nonce_lock, "
                f"found {revision!r}"
            )
    yield async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    await engine.dispose()


@pytest.mark.asyncio
async def test_withdrawal_pin_create_verify_reset_and_lockout() -> None:
    session = MagicMock()
    session.commit = AsyncMock()
    service = WithdrawalPinService(session)
    user = User(
        telegram_id=123,
        withdrawal_pin_failed_attempts=0,
        withdrawal_pin_locked_until=None,
    )
    session.scalar = AsyncMock(return_value=user)

    await service.set_pin(user, "1234")
    assert user.withdrawal_pin_hash
    assert "$" in user.withdrawal_pin_hash
    assert await service.verify_pin(user, "1234")

    for _ in range(5):
        assert not await service.verify_pin(user, "0000")
    assert user.withdrawal_pin_failed_attempts == 5
    assert user.withdrawal_pin_locked_until is not None
    with pytest.raises(WithdrawalPinLocked):
        await service.verify_pin(user, "1234")

    user.withdrawal_pin_locked_until = datetime.now(UTC)
    user.withdrawal_pin_failed_attempts = 5
    assert await service.verify_pin(user, "1234")

    await service.reset_pin(user, "1234", "6543")
    assert await service.verify_pin(user, "6543")


@pytest.mark.asyncio
async def test_postgres_withdrawal_pin_lifecycle_and_confirmation(
    postgres_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with postgres_sessions() as session:
        user = User(
            telegram_id=time.time_ns() % (2**62),
            language="en",
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        user_id = user.id

        try:
            service = WithdrawalPinService(session)
            await service.set_pin(user, "1234")
            await session.refresh(user)
            initial_hash = user.withdrawal_pin_hash
            assert initial_hash and "$" in initial_hash
            assert "1234" not in initial_hash

            assert await service.verify_pin(user, "1234")
            await session.refresh(user)
            assert user.withdrawal_pin_failed_attempts == 0

            for _ in range(service.MAX_FAILED_ATTEMPTS):
                assert not await service.verify_pin(user, "0000")
            await session.refresh(user)
            assert user.withdrawal_pin_failed_attempts == service.MAX_FAILED_ATTEMPTS
            assert user.withdrawal_pin_locked_until is not None
            with pytest.raises(WithdrawalPinLocked):
                await service.verify_pin(user, "1234")

            user.withdrawal_pin_locked_until = datetime.now(UTC)
            await session.commit()
            assert await service.verify_pin(user, "1234")
            await session.refresh(user)
            assert user.withdrawal_pin_failed_attempts == 0
            assert user.withdrawal_pin_locked_until is None

            await service.reset_pin(user, "1234", "6543")
            await session.refresh(user)
            assert user.withdrawal_pin_hash != initial_hash
            assert await service.verify_pin(user, "6543")

            settings = Settings(
                _env_file=None,
                TELEGRAM_BOT_TOKEN="123456789:postgres-pin-test",
                NETWORK_MODE="testnet",
            )
            with pytest.raises(HTTPException) as invalid_pin:
                await confirm_tron_withdrawal_quote(
                    uuid4(),
                    TronWithdrawalConfirmIn(confirm=True, pin="0000"),
                    session,
                    settings,
                    user,
                )
            assert invalid_pin.value.status_code == 403
            await session.refresh(user)
            assert user.withdrawal_pin_failed_attempts == 1

            with pytest.raises(HTTPException) as valid_pin:
                await confirm_tron_withdrawal_quote(
                    uuid4(),
                    TronWithdrawalConfirmIn(confirm=True, pin="6543"),
                    session,
                    settings,
                    user,
                )
            assert valid_pin.value.status_code == 404
        finally:
            await session.rollback()
            persisted_user = await session.get(User, user_id)
            if persisted_user is not None:
                await session.delete(persisted_user)
                await session.commit()


def test_withdrawal_pin_rejects_non_numeric_or_wrong_length() -> None:
    with pytest.raises(ValueError, match="exactly 4 digits"):
        WithdrawalPinService.validate_pin("123")
    with pytest.raises(ValueError, match="exactly 4 digits"):
        WithdrawalPinService.validate_pin("12a4")
    with pytest.raises(ValueError, match="exactly 4 digits"):
        WithdrawalPinService.validate_pin("123456")
