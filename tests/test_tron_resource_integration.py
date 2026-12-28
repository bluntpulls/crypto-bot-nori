from __future__ import annotations

import os
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.blockchain.adapters.tron import TronAdapter

DATABASE_URL = os.environ.get("STAGE243_TEST_DATABASE_URL", "")
SENDER_ADDRESS = os.environ.get("STAGE243_TRON_SENDER_ADDRESS", "")
RECIPIENT_ADDRESS = os.environ.get("STAGE243_TRON_RECIPIENT_ADDRESS", "")
SHASTA_RPC_URL = "https://api.shasta.trongrid.io"
MAX_FEE_SUN = 5_000_000


@pytest.mark.asyncio
@pytest.mark.skipif(
    not (DATABASE_URL and SENDER_ADDRESS and RECIPIENT_ADDRESS),
    reason=(
        "Set isolated STAGE243_TEST_DATABASE_URL and Shasta sender/recipient "
        "addresses to run the read-only integration test"
    ),
)
async def test_live_shasta_fee_estimation_with_isolated_postgresql() -> None:
    parsed = make_url(DATABASE_URL)
    if (
        parsed.drivername != "postgresql+asyncpg"
        or parsed.host not in {"127.0.0.1", "localhost"}
        or not parsed.database
        or not parsed.database.startswith("stage243_test")
    ):
        pytest.fail("Refusing to use a non-local or non-stage243_test PostgreSQL database")

    engine = create_async_engine(DATABASE_URL, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            revision = await connection.scalar(text("SELECT version_num FROM alembic_version"))
            assert revision == "0051_schema_drift_alignment"

        adapter = TronAdapter(SHASTA_RPC_URL, max_fee_sun=MAX_FEE_SUN)
        assert adapter.rpc_url == SHASTA_RPC_URL
        estimate = await adapter.estimate_fee(
            from_address=SENDER_ADDRESS,
            to_address=RECIPIENT_ADDRESS,
            value=Decimal("0.000001"),
        )
        assert estimate.bandwidth_required is not None
        assert estimate.bandwidth_required > 64
        assert estimate.estimated_fee_sun is not None
        assert estimate.estimated_fee_sun <= MAX_FEE_SUN
    finally:
        await engine.dispose()
