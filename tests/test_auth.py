from __future__ import annotations

import hashlib
import hmac
import json
import time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.api.dependencies.auth import require_telegram_user, validate_telegram_init_data
from app.api.routes import miniapp
from app.core.config import Settings
from app.database.enums import UserStatus, WalletMode
from app.services.transaction_service import TransactionService


def make_init_data(bot_token: str, *, auth_date: int | str | None = None) -> str:
    auth_date = auth_date or int(time.time())
    fields = {
        "auth_date": str(auth_date),
        "query_id": "AAMSEn1",
        "user": json.dumps({"id": 42, "username": "alice"}),
    }
    data_check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    signature = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    encoded = "&".join(f"{key}={value.replace(' ', '+')}" for key, value in fields.items())
    return f"{encoded}&hash={signature}"


def test_validate_telegram_init_data_accepts_fresh_request() -> None:
    bot_token = "123456789:test"
    data = make_init_data(bot_token)
    user = validate_telegram_init_data(data, bot_token, max_age_seconds=300)
    assert user["id"] == 42


def test_validate_telegram_init_data_rejects_expired_request() -> None:
    bot_token = "123456789:test"
    data = make_init_data(bot_token, auth_date=int(time.time()) - 301)
    with pytest.raises(HTTPException) as exc:
        validate_telegram_init_data(data, bot_token, max_age_seconds=300)
    assert exc.value.status_code == 401


def test_validate_telegram_init_data_rejects_future_request() -> None:
    bot_token = "123456789:test"
    data = make_init_data(bot_token, auth_date=int(time.time()) + 301)
    with pytest.raises(HTTPException) as exc:
        validate_telegram_init_data(data, bot_token, max_age_seconds=300)
    assert exc.value.status_code == 401


def test_validate_telegram_init_data_rejects_bad_signature() -> None:
    bot_token = "123456789:test"
    data = make_init_data(bot_token)
    data = data.rsplit("&hash=", 1)[0] + "&hash=bad"
    with pytest.raises(HTTPException) as exc:
        validate_telegram_init_data(data, bot_token, max_age_seconds=300)
    assert exc.value.status_code == 401


@pytest.mark.parametrize("data", ["", "auth_date=123&user=%7B%7D", "%%%"])
def test_validate_telegram_init_data_rejects_missing_or_malformed_data(
    data: str,
) -> None:
    with pytest.raises(HTTPException) as exc:
        validate_telegram_init_data(
            data,
            "123456789:test",
            max_age_seconds=300,
        )
    assert exc.value.status_code == 401


def test_validate_telegram_init_data_rejects_malformed_auth_date() -> None:
    data = make_init_data("123456789:test", auth_date="not-a-date")
    with pytest.raises(HTTPException) as exc:
        validate_telegram_init_data(
            data,
            "123456789:test",
            max_age_seconds=300,
        )
    assert exc.value.status_code == 401


def test_test_fixture_signature_is_not_valid_for_another_bot_token() -> None:
    fixture_data = make_init_data("fixture-only-bot-token")
    with pytest.raises(HTTPException) as exc:
        validate_telegram_init_data(
            fixture_data,
            "separate-runtime-bot-token",
            max_age_seconds=300,
        )
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_user_api_denies_pending_user_without_loading_user_record() -> None:
    bot_token = "123456789:test"
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN=bot_token,
        ADMIN_IDS="",
    )
    session = MagicMock()
    session.get = AsyncMock(return_value=SimpleNamespace(status="pending"))
    session.scalar = AsyncMock()

    with pytest.raises(HTTPException) as exc:
        await require_telegram_user(
            make_init_data(bot_token),
            session,
            settings,
        )

    assert exc.value.status_code == 403
    session.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_user_api_allows_approved_active_user() -> None:
    bot_token = "123456789:test"
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN=bot_token,
        ADMIN_IDS="",
    )
    user = SimpleNamespace(telegram_id=42, status=UserStatus.ACTIVE)
    session = MagicMock()
    session.get = AsyncMock(return_value=SimpleNamespace(status="approved"))
    session.scalar = AsyncMock(return_value=user)

    result = await require_telegram_user(
        make_init_data(bot_token),
        session,
        settings,
    )

    assert result is user


@pytest.mark.asyncio
async def test_user_api_denies_blocked_existing_user() -> None:
    bot_token = "123456789:test"
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN=bot_token,
        ADMIN_IDS="",
    )
    session = MagicMock()
    session.get = AsyncMock(return_value=SimpleNamespace(status="approved"))
    session.scalar = AsyncMock(
        return_value=SimpleNamespace(status=UserStatus.BLOCKED)
    )

    with pytest.raises(HTTPException) as exc:
        await require_telegram_user(
            make_init_data(bot_token),
            session,
            settings,
        )

    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_configured_admin_keeps_existing_api_access() -> None:
    bot_token = "123456789:test"
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN=bot_token,
        ADMIN_IDS="42",
    )
    user = SimpleNamespace(telegram_id=42, status=UserStatus.BLOCKED)
    session = MagicMock()
    session.get = AsyncMock()
    session.scalar = AsyncMock(return_value=user)

    result = await require_telegram_user(
        make_init_data(bot_token),
        session,
        settings,
    )

    assert result is user
    session.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_user_without_access_record_is_denied() -> None:
    bot_token = "123456789:test"
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN=bot_token,
        ADMIN_IDS="",
    )
    session = MagicMock()
    session.get = AsyncMock(return_value=None)
    session.scalar = AsyncMock()

    with pytest.raises(HTTPException) as exc:
        await require_telegram_user(
            make_init_data(bot_token),
            session,
            settings,
        )

    assert exc.value.status_code == 403
    session.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_miniapp_uses_the_same_approval_gate(monkeypatch) -> None:
    bot_token = "123456789:test"
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN=bot_token,
        ADMIN_IDS="",
    )
    monkeypatch.setattr(miniapp, "get_settings", lambda: settings)
    session = MagicMock()
    session.get = AsyncMock(return_value=SimpleNamespace(status="pending"))
    session.scalar = AsyncMock()

    with pytest.raises(HTTPException) as exc:
        await miniapp._require_approved_user(
            session,
            make_init_data(bot_token),
            settings,
        )

    assert exc.value.status_code == 403
    session.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_transaction_rejects_wallet_mismatch_before_signing(
    allow_financial_execution: None,
) -> None:
    session = MagicMock()
    settings = MagicMock(custodial_enabled=True)
    adapters = MagicMock()
    prices = MagicMock()
    service = TransactionService(session, settings, adapters, prices)

    wallet = MagicMock()
    wallet.mode = WalletMode.CUSTODIAL
    wallet.user_id = 99

    with pytest.raises(PermissionError, match="does not belong"):
        await service.create_and_broadcast(
            user_id=42,
            wallet=wallet,
            network_key="ethereum",
            symbol="ETH",
            to_address="0x9858EfFD232B4033E47d90003D41EC34EcaEda94",
            amount=Decimal("1"),
            idempotency_key="wallet-mismatch-test",
        )

    adapters.get.assert_not_called()
