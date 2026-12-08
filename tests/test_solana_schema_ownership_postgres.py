from __future__ import annotations

import os

import asyncpg
import pytest

from scripts.provision_isolated_test_databases import parse_runner_database_url


@pytest.mark.asyncio
async def test_solana_withdrawal_audit_relation_is_owned_by_test_runner() -> None:
    raw_url = os.environ.get("SOLANA_PROVISIONING_TEST_DATABASE_URL")
    if not raw_url:
        pytest.skip(
            "Set SOLANA_PROVISIONING_TEST_DATABASE_URL to the isolated migration database"
        )
    database_url = parse_runner_database_url(
        raw_url,
        "nori_ci_migration_0071",
    )
    connection = await asyncpg.connect(
        host=database_url.host,
        port=database_url.port,
        user=database_url.username,
        password=database_url.password,
        database=database_url.database,
    )
    try:
        row = await connection.fetchrow(
            """
            SELECT current_user AS role,
                   pg_get_userbyid(d.datdba) AS database_owner,
                   pg_get_userbyid(c.relowner) AS relation_owner,
                   (SELECT version_num FROM alembic_version) AS revision
            FROM pg_database AS d
            JOIN pg_class AS c ON c.relname = 'solana_withdrawal_audit_events'
            JOIN pg_namespace AS n
              ON n.oid = c.relnamespace AND n.nspname = 'public'
            WHERE d.datname = current_database()
            """
        )
        assert row is not None, "Solana withdrawal audit relation is missing"
        assert row["role"] == "norix_test_runner"
        assert row["database_owner"] == "norix_test_runner"
        assert row["relation_owner"] == "norix_test_runner"
        assert row["revision"] == "0073_ethereum_mainnet_usdt_identity"
    finally:
        await connection.close()
