#!/usr/bin/env python3
"""Create schema + seed networks. Prefer alembic in production."""

from __future__ import annotations

import asyncio

from app.core.config import get_settings
from app.core.logging import setup_logging
from app.database.base import Base
from app.database import models  # noqa: F401
from app.database.seed import seed_networks
from app.database.session import engine, SessionLocal


async def main() -> None:
    settings = get_settings()
    setup_logging(settings.log_level)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with SessionLocal() as session:
        await seed_networks(session, settings)
    print("schema ready + networks seeded")


if __name__ == "__main__":
    asyncio.run(main())
