from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI

from app.api.dependencies.auth import require_operator_auth
from app.api.routes import admin, miniapp, operations, panel, wallets
from app.core.config import get_settings
from app.core.logging import setup_logging
from app.core.redis import close_redis
from app.core.logging import get_logger
from app.database.seed import seed_networks
from app.database.session import SessionLocal, engine
from app.services.treasury_readiness import load_treasury_readiness_report


@asynccontextmanager
async def lifespan(_: FastAPI):
    settings = get_settings()
    setup_logging(settings.log_level)
    try:
        async with SessionLocal() as session:
            await seed_networks(session, settings)
        if settings.is_testnet and not settings.tron_shasta_usdt_contract:
            get_logger(__name__).warning(
                "tron_shasta_usdt_unconfigured",
                reason="TRON_SHASTA_USDT_CONTRACT is not configured",
            )
        yield
    finally:
        try:
            await close_redis()
        finally:
            await engine.dispose()


_settings_for_docs = get_settings()
_docs_enabled = _settings_for_docs.deployment_environment != "production"
app = FastAPI(
    title="Wallet Bot API",
    lifespan=lifespan,
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
)
app.include_router(wallets.router)
app.include_router(admin.router)
app.include_router(operations.router)
app.include_router(panel.router)
app.include_router(miniapp.router)


@app.middleware("http")
async def panel_security_headers(request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/panel"):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' https://telegram.org; "
            "style-src 'self' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com; "
            "img-src 'self' data:; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'none'; "
            "form-action 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
    if request.url.path.startswith("/panel/api/"):
        response.headers["Cache-Control"] = "no-store, private"
    return response


@app.get("/health")
async def root_health():
    settings = get_settings()
    return {
        "status": "ok",
        "network_mode": settings.network_mode,
        "custodial_enabled": settings.custodial_enabled,
        "tron_shasta_usdt": (
            "configured"
            if settings.tron_shasta_usdt_contract
            else "unavailable"
        ),
    }


@app.get(
    "/health/treasury-readiness",
    dependencies=[Depends(require_operator_auth)],
)
async def treasury_readiness():
    settings = get_settings()
    async with SessionLocal() as session:
        report = await load_treasury_readiness_report(session, settings)
    return report.as_dict()
