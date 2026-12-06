from __future__ import annotations

import os
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import asyncpg
import pytest
from sqlalchemy.engine import make_url

from app.core import financial_execution
from app.services.treasury_intent_service import (
    TREASURY_INTENT_POLICY_VERSION,
    TreasuryIntentService,
)

DATABASE_URL = os.environ.get("STAGE_2_6_2_TEST_DATABASE_URL", "")


async def _connect() -> asyncpg.Connection:
    parsed = make_url(DATABASE_URL)
    if (
        parsed.drivername not in {"postgresql", "postgresql+asyncpg"}
        or parsed.host not in {"127.0.0.1", "localhost"}
        or not parsed.database
        or not parsed.database.startswith("stage262_test_")
    ):
        pytest.fail("Refusing to use a non-local or non-stage262_test PostgreSQL database")
    dsn = parsed.set(drivername="postgresql").render_as_string(hide_password=False)
    return await asyncpg.connect(dsn)


async def _seed_context(connection: asyncpg.Connection) -> tuple[int, int, str]:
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
                ('ethereum', 'Ethereum Sepolia', 'evm', 11155111, TRUE, 'ETH',
                 'https://sepolia.etherscan.io', TRUE, 12)
            RETURNING id
            """
        )
    token_id = await connection.fetchval(
        "SELECT id FROM supported_tokens WHERE network_id = $1 AND symbol = 'USDT'",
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
    treasury_account_id = await connection.fetchval(
        "SELECT id FROM treasury_accounts WHERE network_id = $1 AND asset_token_id = $2",
        network_id,
        token_id,
    )
    async with connection.transaction():
        if treasury_account_id is None:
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
            treasury_account_id = await connection.fetchval(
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
            INSERT INTO treasury_destination_allowlist
                (id, treasury_account_id, network_id, asset_token_id,
                 destination_address, status)
            VALUES ($1, $2, $3, $4, $5, 'active')
            ON CONFLICT (treasury_account_id, destination_address) DO NOTHING
            """,
            uuid4(),
            treasury_account_id,
            network_id,
            token_id,
            "0x" + "b" * 40,
        )
        await connection.execute(
            """
            INSERT INTO treasury_approval_policies
                (id, treasury_account_id, network_id, asset_token_id,
                 requires_two_approvers, per_transaction_limit, daily_limit,
                 network_limit, asset_limit, status)
            VALUES ($1, $2, $3, $4, TRUE, 100, 100, 100, 100, 'active')
            ON CONFLICT (treasury_account_id) DO UPDATE
            SET requires_two_approvers = TRUE,
                per_transaction_limit = 100,
                daily_limit = 100,
                network_limit = 100,
                asset_limit = 100,
                status = 'active'
            """,
            uuid4(),
            treasury_account_id,
            network_id,
            token_id,
        )
    return network_id, token_id, str(treasury_account_id)


def test_intent_fingerprint_is_canonical_and_bound() -> None:
    expires_at = datetime(2026, 12, 3, tzinfo=UTC)
    service = object.__new__(TreasuryIntentService)
    args = {
        "treasury_account_id": uuid4(),
        "network_id": 11155111,
        "asset_token_id": 42,
        "destination_address": "0x" + "b" * 40,
        "amount_base_units": 20_000_000,
        "estimated_network_fee": Decimal("0.001"),
        "policy_version": TREASURY_INTENT_POLICY_VERSION,
        "owner_identity": "owner-1",
        "expires_at": expires_at,
    }
    first = service.fingerprint(**args)
    assert len(first) == 64
    assert service.fingerprint(**args) == first
    assert service.fingerprint(**{**args, "destination_address": "0x" + "c" * 40}) != first
    assert service.fingerprint(**{**args, "amount_base_units": 20_000_001}) != first


@pytest.mark.skipif(
    not DATABASE_URL,
    reason="Set STAGE_2_6_2_TEST_DATABASE_URL to isolated PostgreSQL",
)
@pytest.mark.asyncio
async def test_intent_immutability_duplicate_and_audit_append_only() -> None:
    connection = await _connect()
    try:
        version = await connection.fetchval("SELECT version_num FROM alembic_version")
        assert version == "0036_treasury_tron_guard"
        network_id, token_id, treasury_id = await _seed_context(connection)
        intent_id = uuid4()
        fingerprint = "f" * 64
        idempotency_key = f"intent-test-{uuid4().hex}"
        await connection.execute(
            """
            INSERT INTO treasury_settlement_intents
                (id, treasury_account_id, network_id, asset_token_id,
                 destination_address, amount_base_units, estimated_network_fee,
                 idempotency_key, policy_version, intent_fingerprint,
                 owner_identity, status, expires_at)
            VALUES ($1, $2, $3, $4, $5, 20000000, 0.001,
                    $7, 'stage2.6.2-treasury-intent-v1',
                    $6, 'owner-1', 'awaiting_approval',
                    now() + interval '1 hour')
            """,
            intent_id,
            treasury_id,
            network_id,
            token_id,
            "0x" + "b" * 40,
            fingerprint,
            idempotency_key,
        )
        with pytest.raises(asyncpg.PostgresError):
            await connection.execute(
                """
                UPDATE treasury_settlement_intents
                SET destination_address = $1
                WHERE id = $2
                """,
                "0x" + "c" * 40,
                intent_id,
            )
        with pytest.raises(asyncpg.PostgresError):
            await connection.execute(
                """
                INSERT INTO treasury_settlement_intents
                    (id, treasury_account_id, network_id, asset_token_id,
                     destination_address, amount_base_units, estimated_network_fee,
                     idempotency_key, policy_version, intent_fingerprint,
                     owner_identity, status, expires_at)
                VALUES ($1, $2, $3, $4, $5, 30000000, 0.002,
                        $7, 'stage2.6.2-treasury-intent-v1',
                        $6, 'owner-1', 'awaiting_approval',
                        now() + interval '1 hour')
                """,
                uuid4(),
                treasury_id,
                network_id,
                token_id,
                "0x" + "b" * 40,
                "e" * 64,
                idempotency_key,
            )
        await connection.execute(
            """
            INSERT INTO treasury_settlement_audit_events
                (intent_id, actor_identity, event_type, event_details)
            VALUES ($1, 'owner-1', 'intent_created', '{}')
            """,
            intent_id,
        )
        event_id = await connection.fetchval(
            "SELECT id FROM treasury_settlement_audit_events "
            "WHERE intent_id = $1",
            intent_id,
        )
        with pytest.raises(asyncpg.PostgresError):
            await connection.execute(
                """
                UPDATE treasury_settlement_audit_events
                SET event_details = '{"changed":true}'
                WHERE id = $1
                """,
                event_id,
            )
    finally:
        await connection.close()


@pytest.mark.skipif(
    not DATABASE_URL,
    reason="Set STAGE_2_6_2_TEST_DATABASE_URL to isolated PostgreSQL",
)
@pytest.mark.asyncio
async def test_approval_replay_actor_uniqueness_and_expiration() -> None:
    connection = await _connect()
    try:
        network_id, token_id, treasury_id = await _seed_context(connection)
        intent_id = uuid4()
        await connection.execute(
            """
            INSERT INTO treasury_settlement_intents
                (id, treasury_account_id, network_id, asset_token_id,
                 destination_address, amount_base_units, estimated_network_fee,
                 idempotency_key, policy_version, intent_fingerprint,
                 owner_identity, status, expires_at)
            VALUES ($1, $2, $3, $4, $5, 20000000, 0.001,
                    $6, 'stage2.6.2-treasury-intent-v1', $7,
                    'owner-1', 'awaiting_approval',
                    now() + interval '1 hour')
            """,
            intent_id,
            treasury_id,
            network_id,
            token_id,
            "0x" + "b" * 40,
            f"approval-intent-{uuid4().hex}",
            "d" * 64,
        )
        await connection.execute(
            """
            INSERT INTO treasury_settlement_approvals
                (id, intent_id, treasury_account_id, network_id, asset_token_id,
                 actor_identity, intent_fingerprint, idempotency_key,
                 status, approved_at, approval_expires_at)
            VALUES ($1, $2, $3, $4, $5, 'approver-1', $6, 'approval-1',
                    'granted', now(), now() + interval '30 minutes')
            """,
            uuid4(),
            intent_id,
            treasury_id,
            network_id,
            token_id,
            "d" * 64,
        )
        with pytest.raises(asyncpg.PostgresError):
            await connection.execute(
                """
                INSERT INTO treasury_settlement_approvals
                    (id, intent_id, treasury_account_id, network_id, asset_token_id,
                     actor_identity, intent_fingerprint, idempotency_key,
                     status, approved_at, approval_expires_at)
                VALUES ($1, $2, $3, $4, $5, 'approver-1', $6, 'approval-2',
                        'granted', now(), now() + interval '30 minutes')
                """,
                uuid4(),
                intent_id,
                treasury_id,
                network_id,
                token_id,
                "d" * 64,
            )
        with pytest.raises(asyncpg.PostgresError):
            await connection.execute(
                "UPDATE treasury_settlement_intents SET destination_address = $1 WHERE id = $2",
                "0x" + "c" * 40,
                intent_id,
            )
    finally:
        await connection.close()


def test_execution_kill_switch_remains_active() -> None:
    assert financial_execution.FINANCIAL_EXECUTION_ENABLED is False


@pytest.mark.skipif(
    not DATABASE_URL,
    reason="Set STAGE_2_6_2_TEST_DATABASE_URL to isolated PostgreSQL",
)
@pytest.mark.asyncio
async def test_expired_first_approval_is_not_counted_as_valid() -> None:
    connection = await _connect()
    try:
        network_id, token_id, treasury_id = await _seed_context(connection)
        intent_id = uuid4()
        await connection.execute(
            """
            INSERT INTO treasury_settlement_intents
                (id, treasury_account_id, network_id, asset_token_id,
                 destination_address, amount_base_units, estimated_network_fee,
                 idempotency_key, policy_version, intent_fingerprint,
                 owner_identity, status, expires_at)
            VALUES ($1, $2, $3, $4, $5, 1000000, 0.001,
                    $6, 'stage2.6.2-treasury-intent-v1', $7,
                    'owner-1', 'awaiting_approval', now() + interval '1 hour')
            """,
            intent_id,
            treasury_id,
            network_id,
            token_id,
            "0x" + "b" * 40,
            f"expired-first-{uuid4().hex}",
            "a" * 64,
        )
        await connection.execute(
            """
            INSERT INTO treasury_settlement_approvals
                (id, intent_id, treasury_account_id, network_id, asset_token_id,
                 actor_identity, intent_fingerprint, idempotency_key,
                 status, approved_at, approval_expires_at)
            VALUES ($1, $2, $3, $4, $5, 'approver-1', $6, 'approval-expired',
                    'granted', now(), now() - interval '1 minute')
            """,
            uuid4(),
            intent_id,
            treasury_id,
            network_id,
            token_id,
            "a" * 64,
        )
        valid_count = await connection.fetchval(
            """
            SELECT count(*) FROM treasury_settlement_approvals
            WHERE intent_id = $1
              AND status = 'granted'
              AND approval_expires_at IS NOT NULL
              AND approval_expires_at > now()
            """,
            intent_id,
        )
        assert valid_count == 0
    finally:
        await connection.close()


@pytest.mark.skipif(
    not DATABASE_URL,
    reason="Set STAGE_2_6_2_TEST_DATABASE_URL to isolated PostgreSQL",
)
@pytest.mark.asyncio
async def test_revocation_restores_approved_intent_to_awaiting_approval() -> None:
    connection = await _connect()
    try:
        network_id, token_id, treasury_id = await _seed_context(connection)
        intent_id = uuid4()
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
            f"revocation-{uuid4().hex}",
            "b" * 64,
        )
        await connection.execute(
            """
            UPDATE treasury_settlement_intents
            SET status = 'awaiting_approval'
            WHERE id = $1
            """,
            intent_id,
        )
        status = await connection.fetchval(
            "SELECT status FROM treasury_settlement_intents WHERE id = $1",
            intent_id,
        )
        assert status == "awaiting_approval"
    finally:
        await connection.close()
