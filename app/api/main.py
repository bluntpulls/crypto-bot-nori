from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.routes import admin, miniapp, panel, wallets
from app.core.config import get_settings
from app.core.logging import setup_logging
from app.core.redis import close_redis
from app.database.seed import seed_networks
from app.database.session import SessionLocal


@asynccontextmanager
async def lifespan(_: FastAPI):
    settings = get_settings()
    setup_logging(settings.log_level)
    async with SessionLocal() as session:
        await seed_networks(session, settings)
    yield
    await close_redis()


app = FastAPI(title="Wallet Bot API", lifespan=lifespan)
app.include_router(wallets.router)
app.include_router(admin.router)
app.include_router(panel.router)
app.include_router(miniapp.router)


@app.get("/health")
async def root_health():
    settings = get_settings()
    return {
        "status": "ok",
        "network_mode": settings.network_mode,
        "custodial_enabled": settings.custodial_enabled,
    }
