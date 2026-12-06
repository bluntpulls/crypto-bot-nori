from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
from sqlalchemy.engine import make_url

from app.core import financial_execution
from app.core.config import Settings, get_settings

DATABASE_URL = os.environ.get("STAGE_2_6_TEST_DATABASE_URL", "")
ROOT = Path(__file__).resolve().parents[1]


async def _connect() -> asyncpg.Connection:
    parsed = make_url(DATABASE_URL)
    if (
        parsed.drivername not in {"postgresql", "postgresql+asyncpg"}
        or parsed.host not in {"127.0.0.1", "localhost"}
        or not parsed.database
        or not parsed.database.startswith("stage26_test_")
    ):
        pytest.fail("Refusing to use a non-local or non-stage26_test PostgreSQL database")
    dsn = parsed.set(drivername="postgresql").render_as_string(hide_password=False)
    return await asyncpg.connect(dsn)


async def _seed_treasury_context(
    connection: asyncpg.Connection,
) -> tuple[int, int, str]:
    suffix = uuid4().hex[:10]
    network_id = await connection.fetchval(
        "SELECT id FROM supported_networks WHERE key = 'ethereum'"
    )
    if network_id is None:
        network_id = await connection.fetchval(
            """
            INSERT INTO supported_networks
                (key, name, network_family, chain_id, is_testnet, native_symbol,
                 explorer_url, is_active, confirmations)
            VALUES
                ('ethereum', 'Ethereum Sepolia Custody Test', 'evm', 11155111,
                 TRUE, 'ETH', 'https://sepolia.etherscan.io', TRUE, 12)
            RETURNING id
            """
        )
    token_id = await connection.fetchval(
        """
        SELECT id FROM supported_tokens
        WHERE network_id = $1 AND symbol = 'USDT'
        """,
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
    treasury_id = await connection.fetchval(
        """
        SELECT id FROM treasury_accounts
        WHERE network_id = $1 AND asset_token_id = $2
        """,
        network_id,
        token_id,
    )
    if treasury_id is not None:
        return network_id, token_id, treasury_id
    async with connection.transaction():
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
            "0x" + suffix + "a" * (40 - len(suffix)),
        )
    return network_id, token_id, treasury_id


@pytest.mark.skipif(
    not DATABASE_URL,
    reason="Set STAGE_2_6_TEST_DATABASE_URL to isolated PostgreSQL",
)
@pytest.mark.asyncio
async def test_treasury_custody_identity_activation_and_customer_separation() -> None:
    connection = await _connect()
    try:
        version = await connection.fetchval("SELECT version_num FROM alembic_version")
        assert version == "0036_treasury_tron_guard"
        network_id, token_id, treasury_id = await _seed_treasury_context(connection)
        treasury_id_uuid = await connection.fetchval(
            "SELECT id FROM treasury_accounts WHERE id = $1",
            treasury_id,
        )
        assert treasury_id_uuid is not None
        treasury_address = await connection.fetchval(
            "SELECT address FROM treasury_accounts WHERE id = $1",
            treasury_id_uuid,
        )

        custody_id = await connection.fetchval(
            """
            INSERT INTO treasury_custody_records
                (id, treasury_account_id, network_id, asset_token_id,
                 custody_mode, custody_provider, status)
            VALUES ($1, $2, $3, $4, 'hsm', 'provider-neutral-hsm', 'pending')
            ON CONFLICT (treasury_account_id) DO UPDATE
            SET status='pending'
            RETURNING id
            """,
            uuid4(),
            treasury_id_uuid,
            network_id,
            token_id,
        )
        fingerprint = "sha256:" + "a" * 64
        await connection.execute(
            """
            INSERT INTO treasury_signer_identities
                (id, custody_record_id, treasury_account_id, external_signer_id,
                 public_key_fingerprint, status)
            VALUES ($1, $2, $3, 'external-signer-1', $4, 'active')
            ON CONFLICT (custody_record_id, external_signer_id) DO UPDATE
            SET status='active'
            """,
            uuid4(),
            custody_id,
            treasury_id_uuid,
            fingerprint,
        )
        await connection.execute(
            """
            INSERT INTO treasury_address_verifications
                (id, treasury_account_id, network_id, asset_token_id,
                 address, public_key_fingerprint, verification_method, status,
                 evidence_hash, verified_at)
            VALUES ($1, $2, $3, $4, $5, $6,
                    'public-key-derivation', 'verified', 'proof-hash', now())
            ON CONFLICT (treasury_account_id, address) DO UPDATE
            SET status='verified'
            """,
            uuid4(),
            treasury_id_uuid,
            network_id,
            token_id,
            treasury_address,
            fingerprint,
        )
        await connection.execute(
            """
            UPDATE treasury_custody_records
            SET status = 'active'
            WHERE id = $1
            """,
            custody_id,
        )
        assert await connection.fetchval(
            "SELECT status FROM treasury_custody_records WHERE id = $1",
            custody_id,
        ) == "active"
        assert not await connection.fetchval(
            "SELECT EXISTS (SELECT 1 FROM wallets WHERE id = $1)",
            0,
        )
    finally:
        await connection.close()


@pytest.mark.skipif(
    not DATABASE_URL,
    reason="Set STAGE_2_6_TEST_DATABASE_URL to isolated PostgreSQL",
)
@pytest.mark.asyncio
async def test_mismatch_duplicate_and_mainnet_custody_fail_closed() -> None:
    connection = await _connect()
    try:
        network_id, token_id, treasury_id = await _seed_treasury_context(connection)
        await connection.execute(
            """
            UPDATE supported_networks
            SET is_testnet = TRUE,
                chain_id = 11155111,
                network_family = 'evm',
                key = 'ethereum'
            WHERE id = $1
            """,
            network_id,
        )
        treasury_id_uuid = await connection.fetchval(
            "SELECT id FROM treasury_accounts WHERE id = $1",
            treasury_id,
        )
        with pytest.raises(asyncpg.PostgresError):
            await connection.execute(
                """
                INSERT INTO treasury_custody_records
                    (id, treasury_account_id, network_id, asset_token_id,
                     custody_mode, custody_provider, status)
                VALUES ($1, $2, $3, $4, 'external_signer',
                        'second-provider', 'pending')
                """,
                uuid4(),
                treasury_id_uuid,
                network_id,
                token_id,
            )

        await connection.execute(
            "UPDATE supported_networks SET is_testnet = FALSE WHERE id = $1",
            network_id,
        )
        mainnet_id = network_id
        mainnet_token_id = await connection.fetchval(
            """
            SELECT id FROM supported_tokens
            WHERE network_id=$1 AND symbol='USDC'
            """,
            mainnet_id,
        )
        if mainnet_token_id is None:
            mainnet_token_id = await connection.fetchval(
                """
                INSERT INTO supported_tokens
                    (network_id, symbol, name, kind, decimals, is_active)
                VALUES ($1, 'USDC', 'USD Coin', 'erc20', 6, FALSE)
                RETURNING id
                """,
                mainnet_id,
            )
        async with connection.transaction():
            mainnet_account_id = await connection.fetchval(
                """
                SELECT id FROM financial_accounts
                WHERE account_type='treasury'
                  AND network_id=$1 AND asset_token_id=$2
                """,
                mainnet_id,
                mainnet_token_id,
            )
            if mainnet_account_id is None:
                mainnet_account_id = await connection.fetchval(
                    """
                    INSERT INTO financial_accounts
                        (id, account_type, wallet_id, network_id, asset_token_id)
                    VALUES ($1, 'treasury', NULL, $2, $3)
                    RETURNING id
                    """,
                    uuid4(),
                    mainnet_id,
                    mainnet_token_id,
                )
            mainnet_treasury_id = await connection.fetchval(
                "SELECT id FROM treasury_accounts WHERE network_id=$1 AND asset_token_id=$2",
                mainnet_id,
                mainnet_token_id,
            )
            if mainnet_treasury_id is None:
                mainnet_treasury_id = await connection.fetchval(
                    """
                    INSERT INTO treasury_accounts
                        (id, financial_account_id, network_id, asset_token_id,
                         address, status)
                    VALUES ($1, $2, $3, $4, $5, 'active')
                    RETURNING id
                    """,
                    uuid4(),
                    mainnet_account_id,
                    mainnet_id,
                    mainnet_token_id,
                    "0x" + "b" * 40,
                )
        with pytest.raises(asyncpg.PostgresError):
            await connection.execute(
                """
                INSERT INTO treasury_custody_records
                    (id, treasury_account_id, network_id, asset_token_id,
                     custody_mode, custody_provider, status)
                VALUES ($1, $2, $3, $4, 'hsm', 'mainnet-must-fail', 'pending')
                """,
                uuid4(),
                mainnet_treasury_id,
                mainnet_id,
                mainnet_token_id,
            )
    finally:
        await connection.close()


def test_treasury_signing_configuration_is_disabled_and_fail_closed() -> None:
    settings = get_settings()
    assert settings.treasury_signing_enabled is False
    assert settings.treasury_signing_mode == "disabled"
    with pytest.raises(ValueError):
        Settings(
            TELEGRAM_BOT_TOKEN="123456789:TEST",
            NETWORK_MODE="testnet",
            TREASURY_SIGNING_ENABLED=True,
            TREASURY_SIGNING_MODE="disabled",
        )
    assert financial_execution.FINANCIAL_EXECUTION_ENABLED is False


@pytest.mark.skipif(
    not DATABASE_URL,
    reason="Set STAGE_2_6_TEST_DATABASE_URL to isolated PostgreSQL",
)
@pytest.mark.asyncio
async def test_downgrade_is_rejected_while_custody_records_exist() -> None:
    connection = await _connect()
    try:
        network_id, token_id, treasury_id = await _seed_treasury_context(connection)
        await connection.execute(
            """
            UPDATE supported_networks
            SET is_testnet = TRUE,
                chain_id = 11155111,
                network_family = 'evm',
                key = 'ethereum'
            WHERE id = $1
            """,
            network_id,
        )
        treasury_id_uuid = await connection.fetchval(
            "SELECT id FROM treasury_accounts WHERE id = $1",
            treasury_id,
        )
        await connection.execute(
            """
            INSERT INTO treasury_settlement_intents
                (id, treasury_account_id, network_id, asset_token_id,
                 destination_address, amount_base_units, estimated_network_fee,
                 idempotency_key, policy_version, intent_fingerprint,
                 owner_identity, status, expires_at)
            VALUES ($1, $2, $3, $4, $5, 1000000, 0,
                    $7, 'stage2.6.2-treasury-intent-v1',
                    $6, 'owner', 'awaiting_approval', now() + interval '1 hour')
            ON CONFLICT (idempotency_key) DO NOTHING
            """,
            uuid4(),
            treasury_id_uuid,
            network_id,
            token_id,
            "0x" + "a" * 40,
            "a" * 64,
            f"downgrade-intent-{uuid4().hex}",
        )
    finally:
        await connection.close()

    environment = os.environ.copy()
    environment["DATABASE_URL"] = DATABASE_URL
    environment["NETWORK_MODE"] = "testnet"
    environment.setdefault("TELEGRAM_BOT_TOKEN", "123456789:TEST")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "downgrade",
            "0020_treasury_custody_foundation",
        ],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "settlement intents exist" in result.stderr
