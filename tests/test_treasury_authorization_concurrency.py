from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import asyncpg
import pytest
from sqlalchemy.engine import make_url

DATABASE_URL = os.environ.get("STAGE_2_6_3_TEST_DATABASE_URL", "")


async def _connect() -> asyncpg.Connection:
    parsed = make_url(DATABASE_URL)
    if (
        parsed.drivername not in {"postgresql", "postgresql+asyncpg"}
        or parsed.host not in {"127.0.0.1", "localhost"}
        or not parsed.database
        or not parsed.database.startswith("stage263_test_")
    ):
        pytest.fail("Refusing to use a non-local or non-stage263_test PostgreSQL database")
    dsn = parsed.set(drivername="postgresql").render_as_string(hide_password=False)
    return await asyncpg.connect(dsn)


@pytest.mark.skipif(
    not DATABASE_URL,
    reason="Set STAGE_2_6_3_TEST_DATABASE_URL to isolated PostgreSQL",
)
@pytest.mark.asyncio
async def test_concurrent_authorization_consumption_has_one_winner() -> None:
    connection = await _connect()
    try:
        intent_id = uuid4()
        replay_key = f"concurrent-{uuid4().hex}"

        network_id = await connection.fetchval(
            "SELECT id FROM supported_networks WHERE key = 'ethereum'"
        )
        if network_id is None:
            network_id = await connection.fetchval(
                """
                INSERT INTO supported_networks
                    (key, name, network_family, chain_id, is_testnet,
                     native_symbol, explorer_url, is_active, confirmations)
                VALUES ('ethereum', 'Ethereum Sepolia', 'evm', 11155111,
                        TRUE, 'ETH', 'https://sepolia.etherscan.io', TRUE, 12)
                RETURNING id
                """
            )
        token_id = await connection.fetchval(
            "SELECT id FROM supported_tokens WHERE network_id=$1 AND symbol='USDT'",
            network_id,
        )
        if token_id is None:
            token_id = await connection.fetchval(
                """
                INSERT INTO supported_tokens
                    (network_id, symbol, name, kind, decimals, is_active)
                VALUES ($1, 'USDT', 'Tether USD', 'erc20', 6, TRUE)
                RETURNING id
                """,
                network_id,
            )

        async with connection.transaction():
            account_id = await connection.fetchval(
                """
                SELECT id FROM financial_accounts
                WHERE account_type='treasury'
                  AND network_id=$1 AND asset_token_id=$2
                """,
                network_id,
                token_id,
            )
            if account_id is None:
                account_id = await connection.fetchval(
                    """
                    INSERT INTO financial_accounts
                        (id, account_type, wallet_id, network_id, asset_token_id)
                    VALUES ($1, 'treasury', NULL, $2, $3)
                    RETURNING id
                    """,
                    uuid4(),
                    network_id,
                    token_id,
                )
            treasury_id = await connection.fetchval(
                """
                SELECT id FROM treasury_accounts
                WHERE network_id=$1 AND asset_token_id=$2
                """,
                network_id,
                token_id,
            )
            if treasury_id is None:
                treasury_id = await connection.fetchval(
                    """
                    INSERT INTO treasury_accounts
                        (id, financial_account_id, network_id, asset_token_id,
                         address, status)
                    VALUES ($1, $2, $3, $4, $5, 'active')
                    RETURNING id
                    """,
                    uuid4(),
                    account_id,
                    network_id,
                    token_id,
                    "0x" + "a" * 40,
                )
            await connection.execute(
                """
                INSERT INTO treasury_settlement_intents
                    (id, treasury_account_id, network_id, asset_token_id,
                     destination_address, amount_base_units, estimated_network_fee,
                     idempotency_key, policy_version, intent_fingerprint,
                     owner_identity, status, expires_at)
                VALUES ($1, $2, $3, $4, $5, 1000000, 0.001,
                        $6, 'stage2.6.2-treasury-intent-v1', $7,
                        'owner-1', 'approved', now() + interval '1 hour')
                """,
                intent_id,
                treasury_id,
                network_id,
                token_id,
                "0x" + "b" * 40,
                f"intent-{uuid4().hex}",
                "a" * 64,
            )
            await connection.execute(
                """
                INSERT INTO treasury_signing_authorizations
                    (id, intent_id, signer_id, signer_public_key_fingerprint,
                     signing_request_fingerprint, payload_hash, replay_key, status)
                VALUES ($1, $2, 'signer-1', $3, $4, $5, $6, 'active')
                """,
                uuid4(),
                intent_id,
                "b" * 64,
                "c" * 64,
                "d" * 64,
                replay_key,
            )

        async def consume() -> str:
            conn = await _connect()
            try:
                async with conn.transaction():
                    row = await conn.fetchrow(
                        """
                        SELECT id, status
                        FROM treasury_signing_authorizations
                        WHERE replay_key = $1
                        FOR UPDATE
                        """,
                        replay_key,
                    )
                    if row is None or row["status"] != "active":
                        return "loser"
                    await conn.execute(
                        """
                        UPDATE treasury_signing_authorizations
                        SET status = 'consumed', consumed_at = now()
                        WHERE replay_key = $1
                        """,
                        replay_key,
                    )
                    return "winner"
            finally:
                await conn.close()

        results = await asyncio.gather(
            consume(),
            consume(),
        )
        assert sorted(results).count("winner") == 1
        assert await connection.fetchval(
            """
            SELECT status FROM treasury_signing_authorizations
            WHERE replay_key = $1
            """,
            replay_key,
        ) == "consumed"
    finally:
        await connection.close()
