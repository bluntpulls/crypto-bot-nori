from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from uuid import UUID, uuid4

import asyncpg
import pytest
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
DATABASE_URL = os.environ.get(
    "STAGE_2_5_POSTGRES_URL",
    os.environ.get("STAGE_2_2_POSTGRES_URL", ""),
)


def _migration(
    url: str,
    *arguments: str,
    expected_success: bool = True,
) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    environment["DATABASE_URL"] = url
    environment["NETWORK_MODE"] = "testnet"
    environment.setdefault("TELEGRAM_BOT_TOKEN", "123456789:TEST")
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *arguments],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    if expected_success and result.returncode != 0:
        raise AssertionError(result.stdout + result.stderr)
    if not expected_success and result.returncode == 0:
        raise AssertionError("Expected Alembic downgrade to be rejected")
    return result


async def _connect(url: str) -> asyncpg.Connection:
    parsed = make_url(url)
    if parsed.host not in ("localhost", "127.0.0.1", "::1"):
        raise AssertionError("Migration tests require a local isolated PostgreSQL server")
    if parsed.database not in {"stage22_test", "stage25_test", "stage2511_test"} and not (
        parsed.database.startswith("stage31_test_")
    ):
        raise AssertionError("Migration tests require a dedicated Stage 2.x or 3.1 test database")
    dsn = parsed.set(drivername="postgresql").render_as_string(hide_password=False)
    return await asyncpg.connect(dsn)


async def _exercise_financial_schema(
    connection: asyncpg.Connection,
    *,
    persist: bool,
) -> None:
    quote_id = uuid4()
    operation_id = uuid4()
    sender_account_id = uuid4()
    reserved_account_id = uuid4()
    fee_payable_account_id = uuid4()
    treasury_financial_account_id = uuid4()
    other_treasury_financial_account_id = uuid4()
    revenue_account_id = uuid4()
    cross_asset_fee_account_id = uuid4()
    cross_asset_revenue_account_id = uuid4()
    treasury_account_id = uuid4()
    other_treasury_account_id = uuid4()
    reservation_journal_id = uuid4()
    assessment_id = uuid4()
    accrual_journal_id = uuid4()
    settlement_id = uuid4()

    class RollbackProbe(Exception):
        pass

    try:
        async with connection.transaction():
            await connection.execute(
                """
                INSERT INTO users (id, telegram_id, language, status)
                VALUES (9001, 9001001, 'en', 'active')
                """
            )
            await connection.execute(
                """
                INSERT INTO wallets
                    (id, user_id, mode, label, is_active, status, wallet_type, is_selected)
                VALUES
                    (9001, 9001, 'custodial', 'schema-test', TRUE, 'active',
                     'custodial', TRUE)
                """
            )
            await connection.execute(
                """
                INSERT INTO supported_networks
                    (id, key, name, network_family, chain_id, is_testnet, native_symbol,
                     explorer_url, is_active, confirmations)
                VALUES
                    (9001, 'ethereum', 'Ethereum Sepolia', 'evm', 11155111, TRUE,
                     'ETH', 'https://sepolia.etherscan.io', TRUE, 12)
                """
            )
            await connection.execute(
                """
                INSERT INTO supported_networks
                    (id, key, name, network_family, chain_id, is_testnet, native_symbol,
                     explorer_url, is_active, confirmations)
                VALUES
                    (9002, 'polygon', 'Polygon Amoy', 'evm', 80002, TRUE,
                     'POL', 'https://amoy.polygonscan.com', TRUE, 12)
                """
            )
            await connection.execute(
                """
                INSERT INTO supported_tokens
                    (id, network_id, symbol, name, kind, decimals, coingecko_id, is_active)
                VALUES
                    (9001, 9001, 'ETH', 'Ether', 'native', 18, 'ethereum', TRUE),
                    (9002, 9001, 'USDT', 'Test USD Token', 'erc20', 6, 'tether', TRUE),
                    (9003, 9002, 'POL', 'Polygon Amoy', 'native', 18, NULL, TRUE)
                """
            )
            await connection.execute(
                """
                INSERT INTO transfer_quotes
                    (id, user_id, wallet_id, operation_type, network_id, asset_token_id,
                     recipient_address, amount, recipient_amount, amount_usd, fee_token_id,
                     platform_fee_amount, platform_fee_usd, network_fee_token_id,
                     estimated_network_fee, estimated_network_fee_usd, maximum_network_fee,
                     maximum_network_fee_usd, price_provenance, policy_version,
                     request_fingerprint, expires_at)
                VALUES
                    ($1, 9001, 9001, 'withdrawal', 9001, 9001,
                     '0x1111111111111111111111111111111111111111',
                     1, 1, 100, 9002, 20, 20, 9001, 0.001, 3, 0.002, 6,
                     '{"ETH":{"price_usd":"3000","sources":[{"name":"test","price_usd":"3000"}]},'
                     '"USDT":{"price_usd":"1","sources":[{"name":"test","price_usd":"1"}]}}',
                     'fee-policy-v1', $2, now() + interval '1 hour')
                """,
                quote_id,
                "a" * 64,
            )
            with pytest.raises(asyncpg.PostgresError):
                async with connection.transaction():
                    await connection.execute(
                        "UPDATE transfer_quotes SET amount = 2 WHERE id = $1",
                        quote_id,
                    )
            with pytest.raises(asyncpg.PostgresError):
                async with connection.transaction():
                    await connection.execute(
                        "DELETE FROM transfer_quotes WHERE id = $1",
                        quote_id,
                    )

            await connection.execute(
                """
                UPDATE transfer_quotes
                SET status = 'confirmed', confirmed_at = now()
                WHERE id = $1
                """,
                quote_id,
            )
            expiring_quote_id = uuid4()
            await connection.execute(
                """
                INSERT INTO transfer_quotes
                    (id, user_id, wallet_id, operation_type, network_id, asset_token_id,
                     recipient_address, amount, recipient_amount, amount_usd, fee_token_id,
                     platform_fee_amount, platform_fee_usd, network_fee_token_id,
                     estimated_network_fee, estimated_network_fee_usd, maximum_network_fee,
                     maximum_network_fee_usd, price_provenance, policy_version,
                     request_fingerprint, expires_at)
                SELECT $2, user_id, wallet_id, operation_type, network_id, asset_token_id,
                       recipient_address, amount, recipient_amount, amount_usd, fee_token_id,
                       platform_fee_amount, platform_fee_usd, network_fee_token_id,
                       estimated_network_fee, estimated_network_fee_usd, maximum_network_fee,
                       maximum_network_fee_usd, price_provenance, policy_version,
                       request_fingerprint, clock_timestamp() + interval '1 second'
                FROM transfer_quotes WHERE id = $1
                """,
                quote_id,
                expiring_quote_id,
            )
            with pytest.raises(asyncpg.PostgresError):
                async with connection.transaction():
                    await connection.execute(
                        """
                        UPDATE transfer_quotes
                        SET status = 'expired'
                        WHERE id = $1
                        """,
                        expiring_quote_id,
                    )
            await connection.execute("SELECT pg_sleep(1.1)")
            with pytest.raises(asyncpg.PostgresError):
                async with connection.transaction():
                    await connection.execute(
                        """
                        UPDATE transfer_quotes
                        SET status = 'confirmed', confirmed_at = statement_timestamp()
                        WHERE id = $1
                        """,
                        expiring_quote_id,
                    )
            await connection.execute(
                "UPDATE transfer_quotes SET status = 'expired' WHERE id = $1",
                expiring_quote_id,
            )
            await connection.execute(
                """
                INSERT INTO financial_operations
                    (id, quote_id, operation_type, idempotency_key, status)
                VALUES ($1, $2, 'withdrawal', 'schema-test-operation', 'reserved')
                """,
                operation_id,
                quote_id,
            )
            await connection.execute(
                """
                INSERT INTO financial_accounts
                    (id, account_type, wallet_id, network_id, asset_token_id)
                VALUES
                    ($1, 'customer_wallet', 9001, 9001, 9002),
                    ($2, 'customer_reserved', 9001, 9001, 9002),
                    ($3, 'platform_fee_payable', NULL, 9001, 9002),
                    ($4, 'treasury', NULL, 9001, 9002),
                    ($5, 'treasury', NULL, 9002, 9003),
                    ($6, 'platform_revenue', NULL, 9001, 9002),
                    ($7, 'platform_fee_payable', NULL, 9001, 9001),
                    ($8, 'platform_revenue', NULL, 9001, 9001)
                """,
                sender_account_id,
                reserved_account_id,
                fee_payable_account_id,
                treasury_financial_account_id,
                other_treasury_financial_account_id,
                revenue_account_id,
                cross_asset_fee_account_id,
                cross_asset_revenue_account_id,
            )
            await connection.execute(
                """
                INSERT INTO treasury_accounts
                    (id, financial_account_id, network_id, asset_token_id, address, status)
                VALUES ($1, $2, 9001, 9002, NULL, 'unconfigured')
                """,
                treasury_account_id,
                treasury_financial_account_id,
            )
            await connection.execute(
                """
                INSERT INTO treasury_accounts
                    (id, financial_account_id, network_id, asset_token_id, address, status)
                VALUES ($1, $2, 9002, 9003, NULL, 'unconfigured')
                """,
                other_treasury_account_id,
                other_treasury_financial_account_id,
            )
            await connection.execute(
                """
                INSERT INTO financial_journals
                    (id, operation_id, journal_type, idempotency_key)
                VALUES ($1, $2, 'reservation', 'schema-test-reservation')
                """,
                reservation_journal_id,
                operation_id,
            )
            await connection.execute(
                """
                INSERT INTO financial_postings (journal_id, account_id, side, amount)
                VALUES
                    ($1, $2, 'debit', 20),
                    ($1, $3, 'credit', 20)
                """,
                reservation_journal_id,
                sender_account_id,
                reserved_account_id,
            )
            await connection.execute(
                """
                UPDATE financial_journals
                SET status = 'posted', posted_at = now()
                WHERE id = $1
                """,
                reservation_journal_id,
            )
            await connection.execute(
                """
                INSERT INTO fee_assessments
                    (id, operation_id, network_id, fee_token_id,
                     fee_amount, fee_usd_amount, status)
                VALUES ($1, $2, 9001, 9002, 20, 20, 'reserved')
                """,
                assessment_id,
                operation_id,
            )
            with pytest.raises(asyncpg.PostgresError):
                async with connection.transaction():
                    await connection.execute(
                        "UPDATE fee_assessments SET status = 'accrued' WHERE id = $1",
                        assessment_id,
                    )
            await connection.execute(
                """
                INSERT INTO financial_journals
                    (id, operation_id, journal_type, idempotency_key)
                VALUES ($1, $2, 'accrual', 'schema-test-accrual')
                """,
                accrual_journal_id,
                operation_id,
            )
            await connection.execute(
                """
                INSERT INTO financial_postings (journal_id, account_id, side, amount)
                VALUES
                    ($1, $2, 'debit', 20),
                    ($1, $3, 'credit', 20)
                """,
                accrual_journal_id,
                reserved_account_id,
                fee_payable_account_id,
            )
            await connection.execute(
                """
                UPDATE financial_journals
                SET status = 'posted', posted_at = now()
                WHERE id = $1
                """,
                accrual_journal_id,
            )
            await connection.execute(
                """
                UPDATE fee_assessments SET status = 'accrued'
                WHERE operation_id = $1
                """,
                operation_id,
            )
            await connection.execute(
                "UPDATE financial_operations SET status = 'succeeded' WHERE id = $1",
                operation_id,
            )
            for duplicate_key in (
                "schema-test-duplicate-accrual-a",
                "schema-test-duplicate-accrual-b",
            ):
                with pytest.raises(asyncpg.PostgresError):
                    async with connection.transaction():
                        await connection.execute(
                            """
                            INSERT INTO financial_journals
                                (id, operation_id, journal_type, idempotency_key)
                            VALUES ($1, $2, 'accrual', $3)
                            """,
                            uuid4(),
                            operation_id,
                            duplicate_key,
                        )

            with pytest.raises(asyncpg.PostgresError):
                async with connection.transaction():
                    await connection.execute(
                        "UPDATE fee_assessments SET status = 'reversed' WHERE id = $1",
                        assessment_id,
                    )

            class RollbackReversalProbe(Exception):
                pass

            try:
                async with connection.transaction():
                    valid_reversal_id = uuid4()
                    await connection.execute(
                        """
                        INSERT INTO financial_journals
                            (id, operation_id, journal_type, idempotency_key,
                             reversal_of_id)
                        VALUES ($1, $2, 'reversal', 'schema-test-valid-accrual-reversal', $3)
                        """,
                        valid_reversal_id,
                        operation_id,
                        accrual_journal_id,
                    )
                    await connection.execute(
                        """
                        INSERT INTO financial_postings
                            (journal_id, account_id, side, amount)
                        VALUES
                            ($1, $2, 'debit', 20),
                            ($1, $3, 'credit', 20)
                        """,
                        valid_reversal_id,
                        fee_payable_account_id,
                        reserved_account_id,
                    )
                    await connection.execute(
                        """
                        UPDATE financial_journals SET status = 'posted', posted_at = now()
                        WHERE id = $1
                        """,
                        valid_reversal_id,
                    )
                    await connection.execute(
                        "UPDATE fee_assessments SET status = 'reversed' WHERE id = $1",
                        assessment_id,
                    )
                    await connection.execute("SET CONSTRAINTS ALL IMMEDIATE")
                    with pytest.raises(asyncpg.PostgresError):
                        async with connection.transaction():
                            await connection.execute(
                                """
                                INSERT INTO financial_journals
                                    (operation_id, journal_type, idempotency_key,
                                     reversal_of_id)
                                VALUES ($1, 'reversal',
                                        'schema-test-duplicate-reversal', $2)
                                """,
                                operation_id,
                                accrual_journal_id,
                            )
                    raise RollbackReversalProbe()
            except RollbackReversalProbe:
                pass

            partial_reversal_id = uuid4()
            with pytest.raises(asyncpg.PostgresError):
                async with connection.transaction():
                    await connection.execute(
                        """
                        INSERT INTO financial_journals
                            (id, operation_id, journal_type, idempotency_key,
                             reversal_of_id)
                        VALUES ($1, $2, 'reversal',
                                'schema-test-partial-accrual-reversal', $3)
                        """,
                        partial_reversal_id,
                        operation_id,
                        accrual_journal_id,
                    )
                    await connection.execute(
                        """
                        INSERT INTO financial_postings
                            (journal_id, account_id, side, amount)
                        VALUES
                            ($1, $2, 'debit', 19),
                            ($1, $3, 'credit', 19)
                        """,
                        partial_reversal_id,
                        fee_payable_account_id,
                        reserved_account_id,
                    )
                    await connection.execute(
                        """
                        UPDATE financial_journals SET status = 'posted', posted_at = now()
                        WHERE id = $1
                        """,
                        partial_reversal_id,
                    )

            with pytest.raises(asyncpg.PostgresError):
                async with connection.transaction():
                    await connection.execute(
                        "UPDATE financial_journals SET idempotency_key = 'changed' WHERE id = $1",
                        accrual_journal_id,
                    )
            with pytest.raises(asyncpg.PostgresError):
                async with connection.transaction():
                    await connection.execute(
                        "UPDATE financial_postings SET amount = 21 WHERE journal_id = $1",
                        accrual_journal_id,
                    )
            with pytest.raises(asyncpg.PostgresError):
                async with connection.transaction():
                    await connection.execute(
                        """
                        INSERT INTO financial_journals
                            (operation_id, journal_type, idempotency_key)
                        VALUES ($1, 'release', 'schema-test-unbalanced')
                        RETURNING id
                        """,
                        operation_id,
                    )
                    journal_id = await connection.fetchval(
                        "SELECT id FROM financial_journals "
                        "WHERE idempotency_key = 'schema-test-unbalanced'"
                    )
                    await connection.execute(
                        """
                        INSERT INTO financial_postings (journal_id, account_id, side, amount)
                        VALUES ($1, $2, 'debit', 20)
                        """,
                        journal_id,
                        sender_account_id,
                    )
                    await connection.execute(
                        """
                        UPDATE financial_journals
                        SET status = 'posted', posted_at = now()
                        WHERE id = $1
                        """,
                        journal_id,
                    )
            with pytest.raises(asyncpg.PostgresError):
                async with connection.transaction():
                    await connection.execute(
                        """
                        INSERT INTO fee_assessments
                            (id, operation_id, network_id, fee_token_id,
                             fee_amount, fee_usd_amount, status)
                        VALUES ($1, $2, 9001, 9002, 20, 20, 'reserved')
                        """,
                        uuid4(),
                        operation_id,
                    )
            with pytest.raises(asyncpg.PostgresError):
                async with connection.transaction():
                    await connection.execute(
                        "UPDATE fee_assessments SET status = 'released' WHERE operation_id = $1",
                        operation_id,
                    )
            with pytest.raises(asyncpg.PostgresError):
                async with connection.transaction():
                    await connection.execute(
                        """
                        UPDATE financial_accounts SET asset_token_id = 9001
                        WHERE id = $1
                        """,
                        sender_account_id,
                    )

            await connection.execute(
                """
                INSERT INTO treasury_settlements
                    (id, treasury_account_id, network_id, asset_token_id,
                     idempotency_key, expected_amount, expected_usd_amount)
                VALUES ($1, $2, 9001, 9002, 'schema-test-settlement', 20, 20)
                """,
                settlement_id,
                treasury_account_id,
            )
            for bad_treasury_id, bad_network_id, bad_asset_id in (
                (treasury_account_id, 9002, 9003),
                (treasury_account_id, 9001, 9001),
                (other_treasury_account_id, 9001, 9002),
            ):
                with pytest.raises(asyncpg.PostgresError):
                    async with connection.transaction():
                        await connection.execute(
                            """
                            INSERT INTO treasury_settlements
                                (id, treasury_account_id, network_id, asset_token_id,
                                 idempotency_key, expected_amount, expected_usd_amount)
                            VALUES ($1, $2, $3, $4, $5, 20, 20)
                            """,
                            uuid4(),
                            bad_treasury_id,
                            bad_network_id,
                            bad_asset_id,
                            f"schema-test-invalid-settlement-{uuid4().hex}",
                        )
            with pytest.raises(asyncpg.PostgresError):
                async with connection.transaction():
                    await connection.execute(
                        """
                        INSERT INTO treasury_settlements
                            (id, treasury_account_id, network_id, asset_token_id,
                             idempotency_key, expected_amount, expected_usd_amount)
                        VALUES ($1, $2, 9001, 9002, 'schema-test-settlement', 20, 20)
                        """,
                        uuid4(),
                        treasury_account_id,
                    )
            with pytest.raises(asyncpg.PostgresError):
                async with connection.transaction():
                    await connection.execute(
                        """
                        UPDATE treasury_settlements SET expected_amount = 21
                        WHERE id = $1
                        """,
                        settlement_id,
                    )
            mismatched_settlement_id = uuid4()
            with pytest.raises(asyncpg.PostgresError):
                async with connection.transaction():
                    await connection.execute(
                        """
                        INSERT INTO treasury_settlements
                            (id, treasury_account_id, network_id, asset_token_id,
                             idempotency_key, expected_amount, expected_usd_amount)
                        VALUES ($1, $2, 9001, 9002,
                                'schema-test-mismatched-aggregation', 21, 20)
                        """,
                        mismatched_settlement_id,
                        treasury_account_id,
                    )
                    mismatched_journal_id = uuid4()
                    await connection.execute(
                        """
                        INSERT INTO treasury_settlement_items
                            (settlement_id, fee_assessment_id, amount)
                        SELECT $1, id, fee_amount FROM fee_assessments
                        WHERE operation_id = $2
                        """,
                        mismatched_settlement_id,
                        operation_id,
                    )
                    await connection.execute(
                        """
                        INSERT INTO financial_journals
                            (id, journal_type, settlement_id, settlement_network_id,
                             settlement_asset_token_id, idempotency_key)
                        VALUES ($1, 'settlement', $2, 9001, 9002,
                                'schema-test-mismatched-aggregation-journal')
                        """,
                        mismatched_journal_id,
                        mismatched_settlement_id,
                    )
                    await connection.execute(
                        """
                        INSERT INTO financial_postings
                            (journal_id, account_id, side, amount)
                        VALUES
                            ($1, $2, 'debit', 21),
                            ($1, $3, 'credit', 21)
                        """,
                        mismatched_journal_id,
                        fee_payable_account_id,
                        treasury_financial_account_id,
                    )
                    await connection.execute(
                        """
                        UPDATE financial_journals SET status = 'posted', posted_at = now()
                        WHERE id = $1
                        """,
                        mismatched_journal_id,
                    )
            await connection.execute(
                """
                INSERT INTO treasury_settlement_items
                    (settlement_id, fee_assessment_id, amount)
                SELECT $1, id, fee_amount FROM fee_assessments
                WHERE operation_id = $2
                """,
                settlement_id,
                operation_id,
            )
            with pytest.raises(asyncpg.PostgresError):
                async with connection.transaction():
                    reversal_id = uuid4()
                    await connection.execute(
                        """
                        INSERT INTO financial_journals
                            (id, operation_id, journal_type, idempotency_key, reversal_of_id)
                        VALUES ($1, $2, 'reversal',
                                'schema-test-reversal-after-settlement-item', $3)
                        """,
                        reversal_id,
                        operation_id,
                        accrual_journal_id,
                    )
                    await connection.execute(
                        """
                        INSERT INTO financial_postings
                            (journal_id, account_id, side, amount)
                        VALUES
                            ($1, $2, 'debit', 20),
                            ($1, $3, 'credit', 20)
                        """,
                        reversal_id,
                        fee_payable_account_id,
                        reserved_account_id,
                    )
                    await connection.execute(
                        """
                        UPDATE financial_journals SET status = 'posted', posted_at = now()
                        WHERE id = $1
                        """,
                        reversal_id,
                    )
            with pytest.raises(asyncpg.PostgresError):
                async with connection.transaction():
                    await connection.execute(
                        """
                        INSERT INTO treasury_settlement_items
                            (settlement_id, fee_assessment_id, amount)
                        SELECT $1, id, fee_amount FROM fee_assessments
                        WHERE operation_id = $2
                        """,
                        settlement_id,
                        operation_id,
                    )
            with pytest.raises(asyncpg.PostgresError):
                async with connection.transaction():
                    await connection.execute(
                        """
                        UPDATE treasury_settlements SET status = 'reconciled'
                        WHERE id = $1
                        """,
                        settlement_id,
                    )
            with pytest.raises(asyncpg.PostgresError):
                async with connection.transaction():
                    await connection.execute(
                        """
                        INSERT INTO financial_journals
                            (id, journal_type, settlement_id, settlement_network_id,
                             settlement_asset_token_id, idempotency_key)
                        VALUES ($1, 'settlement', $2, 9002, 9003,
                                'schema-test-invalid-settlement-journal-identity')
                        """,
                        uuid4(),
                        settlement_id,
                    )

            async def assert_settlement_journal_rejected(
                journal_idempotency_key: str,
                postings: list[tuple[UUID, str, int]],
            ) -> None:
                with pytest.raises(asyncpg.PostgresError):
                    async with connection.transaction():
                        journal_id = uuid4()
                        await connection.execute(
                            """
                            INSERT INTO financial_journals
                                (id, journal_type, settlement_id, settlement_network_id,
                                 settlement_asset_token_id, idempotency_key)
                            VALUES ($1, 'settlement', $2, 9001, 9002, $3)
                            """,
                            journal_id,
                            settlement_id,
                            journal_idempotency_key,
                        )
                        await connection.executemany(
                            """
                            INSERT INTO financial_postings
                                (journal_id, account_id, side, amount)
                            VALUES ($1, $2, $3, $4)
                            """,
                            [
                                (journal_id, account_id, side, amount)
                                for account_id, side, amount in postings
                            ],
                        )
                        await connection.execute(
                            """
                            UPDATE financial_journals
                            SET status = 'posted', posted_at = now()
                            WHERE id = $1
                            """,
                            journal_id,
                        )

            await assert_settlement_journal_rejected(
                "schema-test-wrong-treasury-journal",
                [
                    (fee_payable_account_id, "debit", 20),
                    (revenue_account_id, "credit", 20),
                ],
            )
            await assert_settlement_journal_rejected(
                "schema-test-wrong-asset-journal",
                [
                    (fee_payable_account_id, "debit", 20),
                    (treasury_financial_account_id, "credit", 20),
                    (cross_asset_fee_account_id, "debit", 1),
                    (cross_asset_revenue_account_id, "credit", 1),
                ],
            )
            await assert_settlement_journal_rejected(
                "schema-test-wrong-amount-journal",
                [
                    (fee_payable_account_id, "debit", 21),
                    (treasury_financial_account_id, "credit", 21),
                ],
            )

            missing_items_settlement_id = uuid4()
            with pytest.raises(asyncpg.PostgresError):
                async with connection.transaction():
                    await connection.execute(
                        """
                        INSERT INTO treasury_settlements
                            (id, treasury_account_id, network_id, asset_token_id,
                             idempotency_key, expected_amount, expected_usd_amount)
                        VALUES ($1, $2, 9001, 9002, 'schema-test-missing-items', 20, 20)
                        """,
                        missing_items_settlement_id,
                        treasury_account_id,
                    )
                    missing_items_journal_id = uuid4()
                    await connection.execute(
                        """
                        INSERT INTO financial_journals
                            (id, journal_type, settlement_id, settlement_network_id,
                             settlement_asset_token_id, idempotency_key)
                        VALUES ($1, 'settlement', $2, 9001, 9002,
                                'schema-test-missing-items-journal')
                        """,
                        missing_items_journal_id,
                        missing_items_settlement_id,
                    )
                    await connection.execute(
                        """
                        INSERT INTO financial_postings
                            (journal_id, account_id, side, amount)
                        VALUES
                            ($1, $2, 'debit', 20),
                            ($1, $3, 'credit', 20)
                        """,
                        missing_items_journal_id,
                        fee_payable_account_id,
                        treasury_financial_account_id,
                    )
                    await connection.execute(
                        """
                        UPDATE financial_journals SET status = 'posted', posted_at = now()
                        WHERE id = $1
                        """,
                        missing_items_journal_id,
                    )

            settlement_journal_id = uuid4()
            await connection.execute(
                """
                INSERT INTO financial_journals
                    (id, journal_type, settlement_id, settlement_network_id,
                     settlement_asset_token_id, idempotency_key)
                VALUES ($1, 'settlement', $2, 9001, 9002,
                        'schema-test-settlement-journal')
                """,
                settlement_journal_id,
                settlement_id,
            )
            await connection.execute(
                """
                INSERT INTO financial_postings (journal_id, account_id, side, amount)
                VALUES
                    ($1, $2, 'debit', 20),
                    ($1, $3, 'credit', 20)
                """,
                settlement_journal_id,
                fee_payable_account_id,
                treasury_financial_account_id,
            )
            await connection.execute(
                """
                UPDATE financial_journals
                SET status = 'posted', posted_at = now()
                WHERE id = $1
                """,
                settlement_journal_id,
            )
            evidence_cases = (
                ("bad-amount", 19, 9001, 9002, 19),
                ("bad-network", 20, 9002, 9002, 20),
                ("bad-asset", 20, 9001, 9001, 20),
                ("", 20, 9001, 9002, 20),
            )
            for (
                evidence_hash,
                reconciled_amount,
                evidence_network,
                evidence_asset,
                evidence_amount,
            ) in evidence_cases:
                with pytest.raises(asyncpg.PostgresError):
                    async with connection.transaction():
                        await connection.execute(
                            """
                            UPDATE treasury_settlements
                            SET status = 'reconciled', external_tx_hash = $2,
                                reconciled_amount = $3, reconciled_at = now(),
                                evidence_network_id = $4, evidence_asset_token_id = $5,
                                evidence_amount = $6
                            WHERE id = $1
                            """,
                            settlement_id,
                            evidence_hash,
                            reconciled_amount,
                            evidence_network,
                            evidence_asset,
                            evidence_amount,
                        )
            await connection.execute(
                """
                UPDATE treasury_settlements
                SET status = 'reconciled', external_tx_hash = 'test-only-hash',
                    reconciled_amount = 20, reconciled_at = now(),
                    evidence_network_id = 9001, evidence_asset_token_id = 9002,
                    evidence_amount = 20
                WHERE id = $1
                """,
                settlement_id,
            )

            with pytest.raises(asyncpg.PostgresError):
                async with connection.transaction():
                    await connection.execute(
                        "DELETE FROM treasury_accounts WHERE id = $1",
                        treasury_account_id,
                    )
            if not persist:
                raise RollbackProbe()
    except RollbackProbe:
        pass


async def _exercise_journal_posting_concurrency(url: str) -> None:
    dsn = make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)
    admin = await asyncpg.connect(dsn)
    insert_connection = await asyncpg.connect(dsn)
    post_connection = await asyncpg.connect(dsn)
    try:
        operation_id = await admin.fetchval(
            """
            SELECT id FROM financial_operations
            WHERE idempotency_key = 'schema-test-operation'
            """
        )
        account_ids = await admin.fetch(
            """
            SELECT id, account_type
            FROM financial_accounts
            WHERE wallet_id = 9001 AND asset_token_id = 9002
            """
        )
        accounts = {row["account_type"]: row["id"] for row in account_ids}
        debit_account = accounts["customer_wallet"]
        credit_account = accounts["customer_reserved"]

        async def create_balanced_draft(idempotency_key: str) -> UUID:
            journal_id = uuid4()
            await admin.execute(
                """
                INSERT INTO financial_journals
                    (id, operation_id, journal_type, idempotency_key)
                VALUES ($1, $2, 'release', $3)
                """,
                journal_id,
                operation_id,
                idempotency_key,
            )
            await admin.execute(
                """
                INSERT INTO financial_postings (journal_id, account_id, side, amount)
                VALUES ($1, $2, 'debit', 10), ($1, $3, 'credit', 10)
                """,
                journal_id,
                debit_account,
                credit_account,
            )
            return journal_id

        insert_first_id = await create_balanced_draft(
            f"concurrency-insert-first-{uuid4().hex}"
        )
        insert_transaction = insert_connection.transaction()
        await insert_transaction.start()
        await insert_connection.execute(
            """
            INSERT INTO financial_postings (journal_id, account_id, side, amount)
            VALUES ($1, $2, 'debit', 1)
            """,
            insert_first_id,
            debit_account,
        )

        async def post_insert_first_journal() -> None:
            async with post_connection.transaction():
                await post_connection.execute(
                    """
                    UPDATE financial_journals
                    SET status = 'posted', posted_at = now()
                    WHERE id = $1
                    """,
                    insert_first_id,
                )

        post_task = asyncio.create_task(post_insert_first_journal())
        await asyncio.sleep(0.1)
        assert not post_task.done(), "posting must wait for the in-flight posting insert"
        await insert_transaction.commit()
        with pytest.raises(asyncpg.PostgresError):
            await asyncio.wait_for(post_task, timeout=5)

        insert_first_state = await admin.fetchrow(
            """
            SELECT journals.status,
                   sum(CASE WHEN postings.side = 'debit' THEN postings.amount ELSE 0 END) debit,
                   sum(CASE WHEN postings.side = 'credit' THEN postings.amount ELSE 0 END) credit
            FROM financial_journals AS journals
            JOIN financial_postings AS postings ON postings.journal_id = journals.id
            WHERE journals.id = $1
            GROUP BY journals.status
            """,
            insert_first_id,
        )
        assert insert_first_state["status"] == "draft"
        assert insert_first_state["debit"] != insert_first_state["credit"]

        post_first_id = await create_balanced_draft(
            f"concurrency-post-first-{uuid4().hex}"
        )
        post_transaction = post_connection.transaction()
        await post_transaction.start()
        await post_connection.execute(
            """
            UPDATE financial_journals
            SET status = 'posted', posted_at = now()
            WHERE id = $1
            """,
            post_first_id,
        )

        async def insert_after_posting() -> None:
            async with insert_connection.transaction():
                await insert_connection.execute(
                    """
                    INSERT INTO financial_postings (journal_id, account_id, side, amount)
                    VALUES ($1, $2, 'debit', 1)
                    """,
                    post_first_id,
                    debit_account,
                )

        insert_task = asyncio.create_task(insert_after_posting())
        await asyncio.sleep(0.1)
        assert not insert_task.done(), "posting insert must wait for the journal transition"
        await post_transaction.commit()
        with pytest.raises(asyncpg.PostgresError):
            await asyncio.wait_for(insert_task, timeout=5)

        multi_insert_id = uuid4()
        await admin.execute(
            """
            INSERT INTO financial_journals
                (id, operation_id, journal_type, idempotency_key)
            VALUES ($1, $2, 'release', $3)
            """,
            multi_insert_id,
            operation_id,
            f"concurrency-multiple-inserts-{uuid4().hex}",
        )

        async def insert_posting(side: str, amount: int) -> None:
            connection = await asyncpg.connect(dsn)
            try:
                async with connection.transaction():
                    await connection.execute(
                        """
                        INSERT INTO financial_postings
                            (journal_id, account_id, side, amount)
                        VALUES ($1, $2, $3, $4)
                        """,
                        multi_insert_id,
                        debit_account if side == "debit" else credit_account,
                        side,
                        amount,
                    )
            finally:
                await connection.close()

        await asyncio.gather(
            *(insert_posting(side, amount) for side, amount in (
                ("debit", 1),
                ("debit", 2),
                ("debit", 3),
                ("credit", 1),
                ("credit", 2),
                ("credit", 3),
            ))
        )
        await admin.execute(
            """
            UPDATE financial_journals
            SET status = 'posted', posted_at = now()
            WHERE id = $1
            """,
            multi_insert_id,
        )
        with pytest.raises(asyncpg.PostgresError):
            await admin.execute(
                """
                INSERT INTO financial_postings (journal_id, account_id, side, amount)
                VALUES ($1, $2, 'debit', 1)
                """,
                multi_insert_id,
                debit_account,
            )

        isolation_journal_id = await create_balanced_draft(
            f"concurrency-isolation-{uuid4().hex}"
        )
        repeatable_connection = await asyncpg.connect(dsn)
        try:
            with pytest.raises(asyncpg.PostgresError):
                async with repeatable_connection.transaction(isolation="repeatable_read"):
                    await repeatable_connection.execute(
                        """
                        INSERT INTO financial_postings
                            (journal_id, account_id, side, amount)
                        VALUES ($1, $2, 'debit', 1)
                        """,
                        isolation_journal_id,
                        debit_account,
                    )
        finally:
            await repeatable_connection.close()

        unbalanced_posted_count = await admin.fetchval(
            """
            SELECT count(*) FROM (
                SELECT journals.id
                FROM financial_journals AS journals
                JOIN financial_postings AS postings ON postings.journal_id = journals.id
                JOIN financial_accounts AS accounts ON accounts.id = postings.account_id
                WHERE journals.status = 'posted'
                GROUP BY journals.id, accounts.network_id, accounts.asset_token_id
                HAVING
                    sum(CASE WHEN postings.side = 'debit' THEN postings.amount ELSE 0 END)
                    <>
                    sum(CASE WHEN postings.side = 'credit' THEN postings.amount ELSE 0 END)
            ) AS unbalanced
            """
        )
        assert unbalanced_posted_count == 0
    finally:
        await insert_connection.close()
        await post_connection.close()
        await admin.close()


async def _exercise_treasury_reconciliation_concurrency(url: str) -> None:
    dsn = make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)
    setup = await asyncpg.connect(dsn)
    settlement_id = uuid4()
    try:
        original_quote_id = await setup.fetchval(
            """
            SELECT quote_id FROM financial_operations
            WHERE idempotency_key = 'schema-test-operation'
            """
        )
        quote_id = uuid4()
        operation_id = uuid4()
        reservation_journal_id = uuid4()
        assessment_id = uuid4()
        accrual_journal_id = uuid4()
        settlement_journal_id = uuid4()
        accounts = {
            row["account_type"]: row["id"]
            for row in await setup.fetch(
                """
                SELECT id, account_type FROM financial_accounts
                WHERE network_id = 9001 AND asset_token_id = 9002
                """
            )
        }
        treasury_account_id = await setup.fetchval(
            """
            SELECT id FROM treasury_accounts
            WHERE network_id = 9001 AND asset_token_id = 9002
            """
        )
        async with setup.transaction():
            await setup.execute(
                """
                INSERT INTO transfer_quotes
                    (id, user_id, wallet_id, operation_type, network_id, asset_token_id,
                     recipient_address, amount, recipient_amount, amount_usd, fee_token_id,
                     platform_fee_amount, platform_fee_usd, network_fee_token_id,
                     estimated_network_fee, estimated_network_fee_usd, maximum_network_fee,
                     maximum_network_fee_usd, price_provenance, policy_version,
                     request_fingerprint, expires_at)
                SELECT $2, user_id, wallet_id, operation_type, network_id, asset_token_id,
                       recipient_address, amount, recipient_amount, amount_usd, fee_token_id,
                       platform_fee_amount, platform_fee_usd, network_fee_token_id,
                       estimated_network_fee, estimated_network_fee_usd, maximum_network_fee,
                       maximum_network_fee_usd, price_provenance, policy_version,
                       repeat('b', 64), now() + interval '1 hour'
                FROM transfer_quotes WHERE id = $1
                """,
                original_quote_id,
                quote_id,
            )
            await setup.execute(
                """
                UPDATE transfer_quotes
                SET status = 'confirmed', confirmed_at = statement_timestamp()
                WHERE id = $1
                """,
                quote_id,
            )
            await setup.execute(
                """
                INSERT INTO financial_operations
                    (id, quote_id, operation_type, idempotency_key, status)
                VALUES ($1, $2, 'withdrawal', 'schema-test-concurrent-operation', 'reserved')
                """,
                operation_id,
                quote_id,
            )
            await setup.execute(
                """
                INSERT INTO financial_journals (id, operation_id, journal_type, idempotency_key)
                VALUES ($1, $2, 'reservation', 'schema-test-concurrent-reservation')
                """,
                reservation_journal_id,
                operation_id,
            )
            await setup.execute(
                """
                INSERT INTO financial_postings (journal_id, account_id, side, amount)
                VALUES
                    ($1, $2, 'debit', 20),
                    ($1, $3, 'credit', 20)
                """,
                reservation_journal_id,
                accounts["customer_wallet"],
                accounts["customer_reserved"],
            )
            await setup.execute(
                """
                UPDATE financial_journals SET status = 'posted', posted_at = now()
                WHERE id = $1
                """,
                reservation_journal_id,
            )
            await setup.execute(
                """
                INSERT INTO fee_assessments
                    (id, operation_id, network_id, fee_token_id,
                     fee_amount, fee_usd_amount, status)
                VALUES ($1, $2, 9001, 9002, 20, 20, 'reserved')
                """,
                assessment_id,
                operation_id,
            )
            await setup.execute(
                """
                INSERT INTO financial_journals (id, operation_id, journal_type, idempotency_key)
                VALUES ($1, $2, 'accrual', 'schema-test-concurrent-accrual')
                """,
                accrual_journal_id,
                operation_id,
            )
            await setup.execute(
                """
                INSERT INTO financial_postings (journal_id, account_id, side, amount)
                VALUES
                    ($1, $2, 'debit', 20),
                    ($1, $3, 'credit', 20)
                """,
                accrual_journal_id,
                accounts["customer_reserved"],
                accounts["platform_fee_payable"],
            )
            await setup.execute(
                """
                UPDATE financial_journals SET status = 'posted', posted_at = now()
                WHERE id = $1
                """,
                accrual_journal_id,
            )
            await setup.execute(
                "UPDATE fee_assessments SET status = 'accrued' WHERE id = $1",
                assessment_id,
            )
            await setup.execute(
                "UPDATE financial_operations SET status = 'succeeded' WHERE id = $1",
                operation_id,
            )
            await setup.execute(
                """
                INSERT INTO treasury_settlements
                    (id, treasury_account_id, network_id, asset_token_id,
                     idempotency_key, expected_amount, expected_usd_amount)
                VALUES ($1, $2, 9001, 9002,
                        'schema-test-concurrent-settlement', 20, 20)
                """,
                settlement_id,
                treasury_account_id,
            )
            await setup.execute(
                """
                INSERT INTO treasury_settlement_items
                    (settlement_id, fee_assessment_id, amount)
                VALUES ($1, $2, 20)
                """,
                settlement_id,
                assessment_id,
            )
            await setup.execute(
                """
                INSERT INTO financial_journals
                    (id, journal_type, settlement_id, settlement_network_id,
                     settlement_asset_token_id, idempotency_key)
                VALUES ($1, 'settlement', $2, 9001, 9002,
                        'schema-test-concurrent-settlement-journal')
                """,
                settlement_journal_id,
                settlement_id,
            )
            await setup.execute(
                """
                INSERT INTO financial_postings (journal_id, account_id, side, amount)
                VALUES
                    ($1, $2, 'debit', 20),
                    ($1, $3, 'credit', 20)
                """,
                settlement_journal_id,
                accounts["platform_fee_payable"],
                accounts["treasury"],
            )
            await setup.execute(
                """
                UPDATE financial_journals SET status = 'posted', posted_at = now()
                WHERE id = $1
                """,
                settlement_journal_id,
            )
    finally:
        await setup.close()

    first = await asyncpg.connect(dsn)
    second = await asyncpg.connect(dsn)
    try:
        first_transaction = first.transaction()
        await first_transaction.start()
        await first.execute(
            """
            UPDATE treasury_settlements
            SET status = 'reconciled', external_tx_hash = 'concurrent-first',
                reconciled_amount = 20, reconciled_at = now(),
                evidence_network_id = 9001, evidence_asset_token_id = 9002,
                evidence_amount = 20
            WHERE id = $1
            """,
            settlement_id,
        )

        async def reconcile_second() -> None:
            async with second.transaction():
                await second.execute(
                    """
                    UPDATE treasury_settlements
                    SET status = 'reconciled', external_tx_hash = 'concurrent-second',
                        reconciled_amount = 20, reconciled_at = now(),
                        evidence_network_id = 9001, evidence_asset_token_id = 9002,
                        evidence_amount = 20
                    WHERE id = $1
                    """,
                    settlement_id,
                )

        task = asyncio.create_task(reconcile_second())
        await asyncio.sleep(0.1)
        assert not task.done(), "concurrent reconciliation must wait for the row lock"
        await first_transaction.commit()
        with pytest.raises(asyncpg.PostgresError):
            await asyncio.wait_for(task, timeout=5)

        persisted_hash = await first.fetchval(
            "SELECT external_tx_hash FROM treasury_settlements WHERE id = $1",
            settlement_id,
        )
        assert persisted_hash == "concurrent-first"
    finally:
        await first.close()
        await second.close()


async def _exercise_fee_accrual_concurrency(url: str) -> None:
    dsn = make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)
    setup = await asyncpg.connect(dsn)
    quote_id = uuid4()
    operation_id = uuid4()
    reservation_journal_id = uuid4()
    assessment_id = uuid4()
    try:
        original_quote_id = await setup.fetchval(
            """
            SELECT quote_id FROM financial_operations
            WHERE idempotency_key = 'schema-test-operation'
            """
        )
        accounts = {
            row["account_type"]: row["id"]
            for row in await setup.fetch(
                """
                SELECT id, account_type FROM financial_accounts
                WHERE network_id = 9001 AND asset_token_id = 9002
                """
            )
        }
        treasury_account_id = await setup.fetchval(
            """
            SELECT id FROM treasury_accounts
            WHERE network_id = 9001 AND asset_token_id = 9002
            """
        )
        assert treasury_account_id is not None
        async with setup.transaction():
            await setup.execute(
                """
                INSERT INTO transfer_quotes
                    (id, user_id, wallet_id, operation_type, network_id, asset_token_id,
                     recipient_address, amount, recipient_amount, amount_usd, fee_token_id,
                     platform_fee_amount, platform_fee_usd, network_fee_token_id,
                     estimated_network_fee, estimated_network_fee_usd, maximum_network_fee,
                     maximum_network_fee_usd, price_provenance, policy_version,
                     request_fingerprint, expires_at)
                SELECT $2, user_id, wallet_id, operation_type, network_id, asset_token_id,
                       recipient_address, amount, recipient_amount, amount_usd, fee_token_id,
                       platform_fee_amount, platform_fee_usd, network_fee_token_id,
                       estimated_network_fee, estimated_network_fee_usd, maximum_network_fee,
                       maximum_network_fee_usd, price_provenance, policy_version,
                       repeat('c', 64), now() + interval '1 hour'
                FROM transfer_quotes WHERE id = $1
                """,
                original_quote_id,
                quote_id,
            )
            await setup.execute(
                """
                UPDATE transfer_quotes
                SET status = 'confirmed', confirmed_at = statement_timestamp()
                WHERE id = $1
                """,
                quote_id,
            )
            await setup.execute(
                """
                INSERT INTO financial_operations
                    (id, quote_id, operation_type, idempotency_key, status)
                VALUES ($1, $2, 'withdrawal', $3, 'reserved')
                """,
                operation_id,
                quote_id,
                f"schema-test-accrual-race-operation-{uuid4().hex}",
            )
            await setup.execute(
                """
                INSERT INTO financial_journals (id, operation_id, journal_type, idempotency_key)
                VALUES ($1, $2, 'reservation', $3)
                """,
                reservation_journal_id,
                operation_id,
                f"schema-test-accrual-race-reservation-{uuid4().hex}",
            )
            await setup.execute(
                """
                INSERT INTO financial_postings (journal_id, account_id, side, amount)
                VALUES
                    ($1, $2, 'debit', 20),
                    ($1, $3, 'credit', 20)
                """,
                reservation_journal_id,
                accounts["customer_wallet"],
                accounts["customer_reserved"],
            )
            await setup.execute(
                """
                UPDATE financial_journals SET status = 'posted', posted_at = now()
                WHERE id = $1
                """,
                reservation_journal_id,
            )
            await setup.execute(
                """
                INSERT INTO fee_assessments
                    (id, operation_id, network_id, fee_token_id,
                     fee_amount, fee_usd_amount, status)
                VALUES ($1, $2, 9001, 9002, 20, 20, 'reserved')
                """,
                assessment_id,
                operation_id,
            )
    finally:
        await setup.close()

    first = await asyncpg.connect(dsn)
    second = await asyncpg.connect(dsn)
    first_journal_id = uuid4()
    first_transaction = first.transaction()
    await first_transaction.start()
    await first.execute(
        """
        INSERT INTO financial_journals
            (id, operation_id, journal_type, idempotency_key)
        VALUES ($1, $2, 'accrual', 'schema-test-accrual-race-first')
        """,
        first_journal_id,
        operation_id,
    )

    async def insert_duplicate_accrual() -> None:
        async with second.transaction():
            await second.execute(
                """
                INSERT INTO financial_journals
                    (id, operation_id, journal_type, idempotency_key)
                VALUES ($1, $2, 'accrual', 'schema-test-accrual-race-second')
                """,
                uuid4(),
                operation_id,
            )

    try:
        task = asyncio.create_task(insert_duplicate_accrual())
        await asyncio.sleep(0.1)
        assert not task.done(), "concurrent accrual insert must wait on the unique index"
        await first_transaction.commit()
        with pytest.raises(asyncpg.UniqueViolationError):
            await asyncio.wait_for(task, timeout=5)

        async with first.transaction():
            await first.execute(
                """
                INSERT INTO financial_postings (journal_id, account_id, side, amount)
                VALUES
                    ($1, $2, 'debit', 20),
                    ($1, $3, 'credit', 20)
                """,
                first_journal_id,
                accounts["customer_reserved"],
                accounts["platform_fee_payable"],
            )
            await first.execute(
                """
                UPDATE financial_journals SET status = 'posted', posted_at = now()
                WHERE id = $1
                """,
                first_journal_id,
            )
            await first.execute(
                "UPDATE fee_assessments SET status = 'accrued' WHERE id = $1",
                assessment_id,
            )
            await first.execute(
                "UPDATE financial_operations SET status = 'succeeded' WHERE id = $1",
                operation_id,
            )
    finally:
        await first.close()
        await second.close()

    retry = await asyncpg.connect(dsn)
    settlement_writer = await asyncpg.connect(dsn)
    try:
        assert await retry.fetchval(
            """
            SELECT count(*) FROM financial_journals
            WHERE operation_id = $1 AND journal_type = 'accrual'
            """,
            operation_id,
        ) == 1
        with pytest.raises(asyncpg.UniqueViolationError):
            await retry.execute(
                """
                INSERT INTO financial_journals
                    (id, operation_id, journal_type, idempotency_key)
                VALUES ($1, $2, 'accrual', 'schema-test-accrual-restart-retry')
                """,
                uuid4(),
                operation_id,
            )
        settlement_id = uuid4()
        await retry.execute(
            """
            INSERT INTO treasury_settlements
                (id, treasury_account_id, network_id, asset_token_id,
                 idempotency_key, expected_amount, expected_usd_amount)
            VALUES ($1, $2, 9001, 9002, $3, 20, 20)
            """,
            settlement_id,
            treasury_account_id,
            f"schema-test-reversed-fee-settlement-{uuid4().hex}",
        )

        reversal_id = uuid4()
        reversal_transaction = retry.transaction()
        await reversal_transaction.start()
        await retry.execute(
            """
            INSERT INTO financial_journals
                (id, operation_id, journal_type, idempotency_key, reversal_of_id)
            VALUES ($1, $2, 'reversal', $3, $4)
            """,
            reversal_id,
            operation_id,
            f"schema-test-accrual-reversal-race-{uuid4().hex}",
            first_journal_id,
        )
        await retry.execute(
            """
            INSERT INTO financial_postings (journal_id, account_id, side, amount)
            VALUES
                ($1, $2, 'debit', 20),
                ($1, $3, 'credit', 20)
            """,
            reversal_id,
            accounts["platform_fee_payable"],
            accounts["customer_reserved"],
        )
        await retry.execute(
            """
            UPDATE financial_journals SET status = 'posted', posted_at = now()
            WHERE id = $1
            """,
            reversal_id,
        )

        async def insert_settlement_item() -> None:
            async with settlement_writer.transaction():
                await settlement_writer.execute(
                    """
                    INSERT INTO treasury_settlement_items
                        (settlement_id, fee_assessment_id, amount)
                    VALUES ($1, $2, 20)
                    """,
                    settlement_id,
                    assessment_id,
                )

        item_task = asyncio.create_task(insert_settlement_item())
        await asyncio.sleep(0.1)
        assert not item_task.done(), "settlement item insertion must wait on the fee lock"
        await reversal_transaction.commit()
        with pytest.raises(asyncpg.PostgresError):
            await asyncio.wait_for(item_task, timeout=5)
        assert await retry.fetchval(
            "SELECT count(*) FROM treasury_settlement_items WHERE settlement_id = $1",
            settlement_id,
        ) == 0
        assert await retry.fetchval(
            "SELECT status FROM fee_assessments WHERE id = $1",
            assessment_id,
        ) == "accrued"
    finally:
        await retry.close()
        await settlement_writer.close()


@pytest.mark.skipif(
    not DATABASE_URL,
    reason="Set STAGE_2_5_POSTGRES_URL to a blank, isolated local stage25_test database",
)
def test_fresh_legacy_and_downgrade_paths_on_postgresql() -> None:
    asyncio.run(_exercise_migrations(DATABASE_URL))


async def _exercise_migrations(url: str) -> None:
    connection = await _connect(url)
    try:
        existing_version_table = await connection.fetchval(
            "SELECT to_regclass('public.alembic_version')"
        )
        if existing_version_table is not None:
            existing_versions = await connection.fetchval("SELECT count(*) FROM alembic_version")
            if existing_versions:
                raise AssertionError("The stage22_test database must be at Alembic base")
        existing_tables = await connection.fetchval(
            "SELECT count(*) FROM pg_tables "
            "WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
        )
        if existing_tables:
            raise AssertionError("The stage22_test database must contain no application tables")

        _migration(url, "upgrade", "0040_treasury_outbox_recovery")
        version = await connection.fetchval("SELECT version_num FROM alembic_version")
        assert version == "0040_treasury_outbox_recovery"
        mainnet_network_before = await connection.fetchrow(
            "SELECT key, network_family, chain_id, is_testnet, is_active "
            "FROM supported_networks WHERE key = 'tron_mainnet'"
        )
        mainnet_tokens_before = await connection.fetch(
            "SELECT symbol, contract_address, decimals, is_active "
            "FROM supported_tokens WHERE network_id = "
            "(SELECT id FROM supported_networks WHERE key = 'tron_mainnet') "
            "ORDER BY symbol"
        )

        _migration(url, "upgrade", "head")
        version = await connection.fetchval("SELECT version_num FROM alembic_version")
        assert version == "0052_fee_payout_policy_alignment"
        assert len(version) <= 32
        assert dict(mainnet_network_before) == dict(
            await connection.fetchrow(
                "SELECT key, network_family, chain_id, is_testnet, is_active "
                "FROM supported_networks WHERE key = 'tron_mainnet'"
            )
        )
        assert [dict(row) for row in mainnet_tokens_before] == [
            dict(row)
            for row in await connection.fetch(
                "SELECT symbol, contract_address, decimals, is_active "
                "FROM supported_tokens WHERE network_id = "
                "(SELECT id FROM supported_networks WHERE key = 'tron_mainnet') "
                "ORDER BY symbol"
            )
        ]
        assert await connection.fetchval(
            "SELECT to_regclass('public.treasury_tron_payout_executions')"
        ) == "treasury_tron_payout_executions"
        assert await connection.fetchval(
            "SELECT to_regclass('public.treasury_cross_network_clearings')"
        ) == "treasury_cross_network_clearings"
        assert await connection.fetchval(
            "SELECT to_regclass('public.treasury_cross_network_clearing_events')"
        ) == "treasury_cross_network_clearing_events"
        assert await connection.fetchval(
            "SELECT to_regclass('public.treasury_tron_payout_audit_events')"
        ) == "treasury_tron_payout_audit_events"
        assert await connection.fetchval(
            "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'treasury_tron_payout_executions' "
            "AND column_name = 'infrastructure_config_fingerprint')"
        )
        await _exercise_financial_schema(connection, persist=False)

        _migration(url, "downgrade", "0041_treasury_clearing")
        assert await connection.fetchval("SELECT version_num FROM alembic_version") == (
            "0041_treasury_clearing"
        )
        assert not await connection.fetchval(
            "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'treasury_tron_payout_executions' "
            "AND column_name = 'infrastructure_config_fingerprint')"
        )
        _migration(url, "upgrade", "head")
        assert await connection.fetchval("SELECT version_num FROM alembic_version") == (
            "0052_fee_payout_policy_alignment"
        )

        _migration(url, "downgrade", "0040_treasury_outbox_recovery")
        assert await connection.fetchval("SELECT version_num FROM alembic_version") == (
            "0040_treasury_outbox_recovery"
        )
        assert await connection.fetchval(
            "SELECT to_regclass('public.treasury_cross_network_clearings')"
        ) is None
        _migration(url, "upgrade", "head")
        assert await connection.fetchval("SELECT version_num FROM alembic_version") == (
            "0052_fee_payout_policy_alignment"
        )

        _migration(url, "downgrade", "base")
        assert await connection.fetchval("SELECT count(*) FROM alembic_version") == 0

        _migration(url, "upgrade", "0008_miniapp_operation_identity")
        await connection.execute(
            """
            INSERT INTO supported_networks
                (id, key, name, chain_id, is_testnet, native_symbol, explorer_url,
                 is_active, confirmations)
            VALUES
                (10, 'ethereum', 'Ethereum Sepolia', 11155111, TRUE, 'ETH',
                 'https://sepolia.etherscan.io', TRUE, 12),
                (20, 'solana', 'Solana Devnet', 103, TRUE, 'SOL',
                 'https://solscan.io/?cluster=devnet', TRUE, 32)
            """
        )
        await connection.execute(
            """
            INSERT INTO supported_tokens
                (id, network_id, symbol, name, kind, contract_address, decimals,
                 coingecko_id, is_active)
            VALUES
                (100, 10, 'ETH', 'Ether', 'native', NULL, 18, 'ethereum', TRUE),
                (101, 10, 'TST', 'Legacy test token', 'erc20',
                 '0x1111111111111111111111111111111111111111', 6, NULL, TRUE),
                (200, 20, 'SOL', 'Solana', 'native', NULL, 9, 'solana', TRUE)
            """
        )
        await connection.execute(
            """
            INSERT INTO supported_tokens
                (id, network_id, symbol, name, kind, contract_address, decimals,
                 is_active)
            VALUES
                (102, 10, 'DUP', 'Duplicate legacy contract', 'erc20',
                 '0x1111111111111111111111111111111111111111', 6, TRUE)
            """
        )
        await connection.execute(
            """
            INSERT INTO users (id, telegram_id, language, status)
            VALUES (1, 123456789, 'en', 'active')
            """
        )
        await connection.execute(
            """
            INSERT INTO wallets
                (id, user_id, mode, encrypted_private_key, encrypted_solana_key,
                 label, is_active, status, wallet_type, is_selected)
            VALUES
                (1, 1, 'custodial', 'legacy-evm-ciphertext',
                 'legacy-solana-ciphertext', 'legacy wallet', TRUE, 'active',
                 'custodial', TRUE)
            """
        )

        rejected_upgrade = _migration(
            url,
            "upgrade",
            "head",
            expected_success=False,
        )
        assert "duplicate contracts exist" in rejected_upgrade.stderr
        assert await connection.fetchval("SELECT version_num FROM alembic_version") == (
            "0008_miniapp_operation_identity"
        )
        await connection.execute("DELETE FROM supported_tokens WHERE id = 102")

        _migration(url, "upgrade", "0009_tron_shasta_schema")
        await connection.execute(
            """
            INSERT INTO supported_networks
                (id, key, name, network_family, chain_id, is_testnet, native_symbol,
                 explorer_url, is_active, confirmations)
            VALUES (30, 'tron_shasta', 'TRON Shasta Testnet', 'tron', NULL, TRUE,
                    'TRX', 'https://shasta.tronscan.org', FALSE, 20)
            """
        )
        _migration(url, "upgrade", "head")
        assert await connection.fetchval(
            "SELECT is_active FROM supported_networks WHERE id = 30"
        )
        assert await connection.fetchval(
            """
            SELECT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'transactions'
                  AND column_name = 'tx_expiration_ms'
            )
            """
        )
        _migration(url, "downgrade", "0010_tron_wallet_key")
        assert not await connection.fetchval(
            "SELECT is_active FROM supported_networks WHERE id = 30"
        )
        _migration(url, "upgrade", "head")
        assert await connection.fetchval(
            "SELECT is_active FROM supported_networks WHERE id = 30"
        )
        legacy_keys = await connection.fetchrow(
            """
            SELECT encrypted_private_key, encrypted_solana_key, encrypted_tron_key
            FROM wallets WHERE id = 1
            """
        )
        assert dict(legacy_keys) == {
            "encrypted_private_key": "legacy-evm-ciphertext",
            "encrypted_solana_key": "legacy-solana-ciphertext",
            "encrypted_tron_key": None,
        }
        networks = await connection.fetch(
            "SELECT id, key, network_family, chain_id, is_testnet, is_active "
            "FROM supported_networks ORDER BY id"
        )
        networks_by_key = {row["key"]: row for row in networks}
        assert networks_by_key["ethereum"]["chain_id"] == 11155111
        assert networks_by_key["solana"]["chain_id"] == 103
        assert networks_by_key["tron_shasta"]["network_family"] == "tron"
        assert networks_by_key["tron_mainnet"]["network_family"] == "tron"
        assert networks_by_key["tron_mainnet"]["chain_id"] is None
        assert networks_by_key["tron_mainnet"]["is_testnet"] is False
        assert networks_by_key["tron_mainnet"]["is_active"] is False
        tokens = await connection.fetch(
            "SELECT id, network_id, symbol, contract_address, decimals, is_active "
            "FROM supported_tokens ORDER BY id"
        )
        mainnet_network_id = networks_by_key["tron_mainnet"]["id"]
        assert [
            (row["id"], row["network_id"])
            for row in tokens
            if row["network_id"] != mainnet_network_id
        ] == [(100, 10), (101, 10), (200, 20)]
        legacy_contract = next(row for row in tokens if row["id"] == 101)
        assert (
            legacy_contract["contract_address"]
            == "0x1111111111111111111111111111111111111111"
        )
        mainnet_token = next(
            row for row in tokens if row["network_id"] == mainnet_network_id
        )
        assert mainnet_token["symbol"] == "USDT"
        assert mainnet_token["contract_address"] == "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
        assert mainnet_token["decimals"] == 6
        assert mainnet_token["is_active"] is False

        index_exists = await connection.fetchval(
            "SELECT EXISTS (SELECT 1 FROM pg_indexes "
            "WHERE indexname = 'uq_token_network_contract_address')"
        )
        assert index_exists
        enum_values = await connection.fetch(
            """
            SELECT e.enumlabel
            FROM pg_enum e
            JOIN pg_type t ON t.oid = e.enumtypid
            WHERE t.typname = 'asset_kind'
            """
        )
        assert {row["enumlabel"] for row in enum_values} == {"native", "erc20", "trc20"}

        with pytest.raises(asyncpg.CheckViolationError) as family_error:
            async with connection.transaction():
                await connection.execute(
                    """
                    INSERT INTO supported_networks
                        (id, key, name, network_family, chain_id, is_testnet,
                         native_symbol, explorer_url, is_active, confirmations)
                    VALUES (90, 'unknown', 'Unknown', 'other', 99, TRUE, 'X',
                            'https://example.invalid', FALSE, 1)
                    """
                )
        assert family_error.value.constraint_name == "ck_supported_network_family"

        with pytest.raises(asyncpg.CheckViolationError) as identity_error:
            async with connection.transaction():
                await connection.execute(
                    """
                    INSERT INTO supported_networks
                        (id, key, name, network_family, chain_id, is_testnet,
                         native_symbol, explorer_url, is_active, confirmations)
                    VALUES (91, 'tron_shasta', 'TRON Shasta', 'tron', 1, TRUE, 'TRX',
                            'https://shasta.tronscan.org', FALSE, 1)
                    """
                )
        assert identity_error.value.constraint_name == "ck_supported_network_identity"

        with pytest.raises(asyncpg.CheckViolationError) as contract_error:
            async with connection.transaction():
                await connection.execute(
                    """
                    INSERT INTO supported_tokens
                        (id, network_id, symbol, name, kind, contract_address,
                         decimals, is_active)
                    VALUES (300, 10, 'BROKEN', 'Missing contract', 'trc20',
                            NULL, 6, TRUE)
                    """
                )
        assert contract_error.value.constraint_name == "ck_trc20_contract_required"

        with pytest.raises(asyncpg.UniqueViolationError) as duplicate_error:
            async with connection.transaction():
                await connection.execute(
                    """
                    INSERT INTO supported_tokens
                        (id, network_id, symbol, name, kind, contract_address,
                         decimals, is_active)
                    VALUES (301, 10, 'DUP', 'Duplicate contract', 'erc20',
                            '0x1111111111111111111111111111111111111111', 6, TRUE)
                    """
                )
        assert duplicate_error.value.constraint_name == "uq_token_network_contract_address"

        await connection.execute(
            """
            UPDATE wallets
            SET encrypted_tron_key = 'test-only-encrypted-tron-key'
            WHERE id = 1
            """
        )
        rejected_key_downgrade = _migration(
            url,
            "downgrade",
            "0009_tron_shasta_schema",
            expected_success=False,
        )
        assert "Cannot drop TRON key storage" in rejected_key_downgrade.stderr
        assert await connection.fetchval("SELECT version_num FROM alembic_version") == (
            "0052_fee_payout_policy_alignment"
        )
        await connection.execute("UPDATE wallets SET encrypted_tron_key = NULL WHERE id = 1")
        await connection.execute(
            """
            INSERT INTO wallet_addresses
                (id, wallet_id, network_id, address, last_scanned_block)
            VALUES (30, 1, 30, 'test-only-tron-address', 0)
            """
        )
        rejected_address_downgrade = _migration(
            url,
            "downgrade",
            "0009_tron_shasta_schema",
            expected_success=False,
        )
        assert "Cannot drop TRON key storage" in rejected_address_downgrade.stderr
        await connection.execute("DELETE FROM wallet_addresses WHERE id = 30")
        rejected_downgrade = _migration(
            url,
            "downgrade",
            "0008_miniapp_operation_identity",
            expected_success=False,
        )
        assert "Cannot downgrade TRON schema" in rejected_downgrade.stderr
        assert await connection.fetchval("SELECT version_num FROM alembic_version") == (
            "0052_fee_payout_policy_alignment"
        )
        await connection.execute(
            """
            INSERT INTO transactions
                (user_id, wallet_id, network_id, direction, status, amount,
                 asset_symbol, tx_hash, idempotency_key, tx_expiration_ms,
                 confirmations)
            VALUES
                (1, 1, 30, 'withdrawal', 'pending', 1,
                 'TRX', repeat('a', 64), 'pending-tron-expiration',
                 1800000000000, 0)
            """
        )
        rejected_expiration_downgrade = _migration(
            url,
            "downgrade",
            "0011_activate_tron_shasta",
            expected_success=False,
        )
        assert "Cannot drop TRON transaction expiration" in (
            rejected_expiration_downgrade.stderr
        )
        assert await connection.fetchval("SELECT version_num FROM alembic_version") == (
            "0052_fee_payout_policy_alignment"
        )
        await connection.execute(
            "DELETE FROM transactions WHERE idempotency_key = 'pending-tron-expiration'"
        )
        await connection.execute("DELETE FROM supported_networks WHERE id = 30")
        _migration(url, "downgrade", "0008_miniapp_operation_identity")
        legacy_network = await connection.fetchrow(
            "SELECT id, chain_id FROM supported_networks WHERE id = 10"
        )
        assert (legacy_network["id"], legacy_network["chain_id"]) == (10, 11155111)
        assert (
            await connection.fetchval(
                "SELECT contract_address FROM supported_tokens WHERE id = 101"
            )
            == "0x1111111111111111111111111111111111111111"
        )
        remaining_keys = await connection.fetchrow(
            """
            SELECT encrypted_private_key, encrypted_solana_key
            FROM wallets WHERE id = 1
            """
        )
        assert dict(remaining_keys) == {
            "encrypted_private_key": "legacy-evm-ciphertext",
            "encrypted_solana_key": "legacy-solana-ciphertext",
        }
        downgraded_enum = await connection.fetch(
            """
            SELECT e.enumlabel
            FROM pg_enum e
            JOIN pg_type t ON t.oid = e.enumtypid
            WHERE t.typname = 'asset_kind'
            """
        )
        assert {row["enumlabel"] for row in downgraded_enum} == {"native", "erc20"}
        assert (
            await connection.fetchval("SELECT to_regclass('public.supported_networks')")
            == "supported_networks"
        )
        family_column = await connection.fetchval(
            """
            SELECT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'supported_networks'
                  AND column_name = 'network_family'
            )
            """
        )
        assert not family_column

        await connection.execute("DELETE FROM supported_tokens WHERE id IN (100, 101, 200)")
        await connection.execute("DELETE FROM supported_networks WHERE id IN (10, 20)")
        await connection.execute(
            """
            UPDATE wallets
            SET encrypted_private_key = NULL, encrypted_solana_key = NULL
            WHERE id = 1
            """
        )
        _migration(url, "downgrade", "base")
        assert await connection.fetchval("SELECT count(*) FROM alembic_version") == 0

        _migration(url, "upgrade", "head")
        await _exercise_financial_schema(connection, persist=True)
        await _exercise_journal_posting_concurrency(url)
        await _exercise_treasury_reconciliation_concurrency(url)
        await _exercise_fee_accrual_concurrency(url)
        refused_journal_downgrade = _migration(
            url,
            "downgrade",
            "0017_treasury_settlement",
            expected_success=False,
        )
        assert "Cannot downgrade fee accrual integrity" in (
            refused_journal_downgrade.stderr
        )
        assert await connection.fetchval("SELECT version_num FROM alembic_version") == (
            "0052_fee_payout_policy_alignment"
        )
        quote_with_retry_key = uuid4()
        await connection.execute(
            """
            INSERT INTO transfer_quotes
                (id, user_id, wallet_id, operation_type, network_id, asset_token_id,
                 recipient_address, amount, recipient_amount, amount_usd, fee_token_id,
                 platform_fee_amount, platform_fee_usd, network_fee_token_id,
                 estimated_network_fee, estimated_network_fee_usd, maximum_network_fee,
                 maximum_network_fee_usd, price_provenance, policy_version,
                 request_fingerprint, idempotency_key, expires_at)
            SELECT $1, user_id, wallet_id, operation_type, network_id, asset_token_id,
                   recipient_address, amount, recipient_amount, amount_usd, fee_token_id,
                   platform_fee_amount, platform_fee_usd, network_fee_token_id,
                   estimated_network_fee, estimated_network_fee_usd, maximum_network_fee,
                   maximum_network_fee_usd, price_provenance, policy_version,
                   repeat('c', 64), 'schema-test-quote-retry',
                   now() + interval '1 hour'
            FROM transfer_quotes
            LIMIT 1
            """,
            quote_with_retry_key,
        )
        rejected_quote_key_downgrade = _migration(
            url,
            "downgrade",
            "0018_fee_accrual",
            expected_success=False,
        )
        assert (
            "Cannot downgrade transfer quote idempotency while retry keys exist"
            in rejected_quote_key_downgrade.stderr
        )
        assert await connection.fetchval("SELECT version_num FROM alembic_version") == (
            "0052_fee_payout_policy_alignment"
        )
    finally:
        await connection.close()
