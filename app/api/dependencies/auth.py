from __future__ import annotations

from fastapi import Depends, HTTPException, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import Settings, get_settings

bearer = HTTPBearer(auto_error=False)


def settings_dep() -> Settings:
    return get_settings()


def require_api_auth(
    credentials: HTTPAuthorizationCredentials | None = Security(bearer),
    settings: Settings = Depends(settings_dep),
) -> None:
    token = credentials.credentials if credentials else ""
    if not token or token != settings.api_auth_token:
        raise HTTPException(status_code=401, detail="Unauthorized")
