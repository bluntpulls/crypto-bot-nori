from __future__ import annotations

import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl

from fastapi import Depends, Header, HTTPException, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.database.models import User
from app.database.session import get_session
from app.services.telegram_access_service import get_approved_telegram_user

bearer = HTTPBearer(auto_error=False)


def settings_dep() -> Settings:
    return get_settings()


def require_internal_service_auth(
    credentials: HTTPAuthorizationCredentials | None = Security(bearer),
    settings: Settings = Depends(settings_dep),
) -> None:
    token = credentials.credentials if credentials else ""
    if not token or not settings.internal_api_token or not hmac.compare_digest(
        token,
        settings.internal_api_token,
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")


def require_operator_auth(
    credentials: HTTPAuthorizationCredentials | None = Security(bearer),
    settings: Settings = Depends(settings_dep),
) -> None:
    token = credentials.credentials if credentials else ""
    if not token or not settings.operator_api_token or not hmac.compare_digest(
        token,
        settings.operator_api_token,
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")


def validate_telegram_init_data(
    init_data: str,
    bot_token: str,
    max_age_seconds: int,
) -> dict:
    if not init_data:
        raise HTTPException(401, "Missing Telegram initData")

    parsed = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = parsed.pop("hash", None)
    if not received_hash:
        raise HTTPException(401, "Invalid initData")

    data_check = "\n".join(f"{key}={value}" for key, value in sorted(parsed.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calculated_hash = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated_hash, received_hash):
        raise HTTPException(401, "initData signature mismatch")

    try:
        auth_date = int(parsed.get("auth_date", "0"))
    except (TypeError, ValueError) as exc:
        raise HTTPException(401, "Invalid Telegram auth_date") from exc
    age = int(time.time()) - auth_date
    if age < -300 or age > max_age_seconds:
        raise HTTPException(401, "Expired Telegram initData")

    user_raw = parsed.get("user")
    if not user_raw:
        raise HTTPException(401, "No user in initData")
    try:
        user = json.loads(user_raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(401, "Invalid Telegram user") from exc
    if not isinstance(user, dict) or not isinstance(user.get("id"), int):
        raise HTTPException(401, "Invalid Telegram user")
    return user


async def require_telegram_user(
    x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(settings_dep),
) -> User:
    user_data = validate_telegram_init_data(
        x_telegram_init_data or "",
        settings.bot_token.get_secret_value(),
        settings.telegram_init_data_max_age_seconds,
    )
    user = await get_approved_telegram_user(
        session,
        int(user_data["id"]),
        settings.admin_id_set,
    )
    if user is None:
        raise HTTPException(403, "Telegram account access is not approved.")
    return user


async def reject_init_data_replay(
    init_data: str,
    redis,
    ttl_seconds: int,
    request_fingerprint: str | None = None,
) -> None:
    digest = hashlib.sha256(init_data.encode()).hexdigest()
    key = f"telegram:initdata-replay:{digest}"
    fingerprint = request_fingerprint or "default"
    existing = await redis.get(key)
    if existing is not None:
        existing_value = existing.decode() if isinstance(existing, bytes) else existing
        if existing_value == fingerprint:
            return
        raise HTTPException(409, "Duplicate or replayed request")
    acquired = await redis.set(key, fingerprint, ex=ttl_seconds, nx=True)
    if not acquired:
        raise HTTPException(409, "Duplicate or replayed request")
