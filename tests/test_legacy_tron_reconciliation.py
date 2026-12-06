from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.dependencies.auth import require_operator_auth
from app.api.routes.admin import (
    list_legacy_tron_withdrawals,
    mark_legacy_tron_withdrawal_failed,
    router,
)
from app.database.enums import TxDirection, TxStatus, UserStatus, WalletMode
from app.database.models import (
    AuditLog,
    SupportedNetwork,
    Transaction,
    User,
    Wallet,
)

POSTGRES_URL = os.environ.get("STAGE243_TEST_DATABASE_URL", "")


def _transaction(**overrides: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "id": 77,
        "network_id": 4,
        "direction": TxDirection.WITHDRAWAL,
        "status": TxStatus.PENDING,
        "tx_hash": "a" * 64,
        "tx_expiration_ms": None,
        "amount": "1.25",
        "asset_symbol": "TRX",
        "from_address": "T" + "a" * 33,
        "to_address": "T" + "b" * 33,
        "created_at": None,
        "error_message": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_legacy_reconciliation_requires_operator_authentication() -> None:
    assert any(
        dependency.dependency is require_operator_auth
        for dependency in router.dependencies
    )


@pytest.mark.asyncio
async def test_list_legacy_tron_withdrawals_returns_only_safe_fields() -> None:
    tx = _transaction(encrypted_private_key="must not be included")
    session = MagicMock()
    session.scalars = AsyncMock(return_value=[tx])

    result = await list_legacy_tron_withdrawals(session)

    assert result["transactions"] == [
        {
            "id": 77,
            "tx_hash": "a" * 64,
            "status": "pending",
            "amount": "1.25",
            "asset": "TRX",
            "from_address": "T" + "a" * 33,
            "to_address": "T" + "b" * 33,
            "created_at": None,
        }
    ]


@pytest.mark.asyncio
async def test_manual_legacy_reconciliation_is_disabled_until_dual_approval() -> None:
    session = MagicMock()
    with pytest.raises(HTTPException) as exc:
        await mark_legacy_tron_withdrawal_failed(77)

    assert exc.value.status_code == 503
    session.scalar.assert_not_called()
    session.get.assert_not_called()
    session.add.assert_not_called()
    session.commit.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.skipif(
    not POSTGRES_URL,
    reason="Set STAGE243_TEST_DATABASE_URL to isolated PostgreSQL",
)
async def test_disabled_legacy_reconciliation_leaves_postgresql_unchanged() -> None:
    parsed = make_url(POSTGRES_URL)
    if (
        parsed.drivername != "postgresql+asyncpg"
        or parsed.host not in {"127.0.0.1", "localhost"}
        or not parsed.database
        or not parsed.database.startswith("stage243_test")
    ):
        pytest.fail("Refusing to use a non-local or non-stage243_test PostgreSQL database")

    engine = create_async_engine(POSTGRES_URL, poolclass=NullPool)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    network_id: int | None = None
    network_created = False
    user_id: int | None = None
    wallet_id: int | None = None
    transaction_id: int | None = None
    tx_hash = uuid4().hex * 2
    marker = uuid4().hex

    try:
        async with session_factory() as session:
            revision = await session.scalar(text("SELECT version_num FROM alembic_version"))
            assert revision == "0051_schema_drift_alignment"

            network = await session.scalar(
                select(SupportedNetwork).where(SupportedNetwork.key == "tron_shasta")
            )
            if network is None:
                network = SupportedNetwork(
                    key="tron_shasta",
                    name="TRON Shasta Testnet",
                    network_family="tron",
                    chain_id=None,
                    is_testnet=True,
                    native_symbol="TRX",
                    explorer_url="https://shasta.tronscan.org",
                    is_active=True,
                    confirmations=20,
                )
                session.add(network)
                await session.flush()
                network_created = True
            assert network.network_family == "tron"
            network_id = network.id

            user = User(
                telegram_id=int(uuid4().int % (2**62)),
                language="en",
                status=UserStatus.ACTIVE,
            )
            session.add(user)
            await session.flush()
            user_id = user.id

            wallet = Wallet(
                user_id=user.id,
                mode=WalletMode.CUSTODIAL,
                label="reconciliation-test",
                status="active",
                wallet_type="custodial",
                is_selected=False,
                is_active=True,
            )
            session.add(wallet)
            await session.flush()
            wallet_id = wallet.id

            tx = Transaction(
                user_id=user.id,
                wallet_id=wallet.id,
                network_id=network.id,
                direction=TxDirection.WITHDRAWAL,
                status=TxStatus.PENDING,
                amount="1",
                asset_symbol="TRX",
                tx_hash=tx_hash,
                tx_expiration_ms=None,
                confirmations=0,
                idempotency_key=f"legacy-reconcile-{marker}",
            )
            session.add(tx)
            await session.flush()
            transaction_id = tx.id
            await session.commit()

            with pytest.raises(HTTPException) as exc:
                await mark_legacy_tron_withdrawal_failed(transaction_id)
            assert exc.value.status_code == 503

            await session.refresh(tx)
            audit = await session.scalar(
                select(AuditLog).where(
                    AuditLog.action == "legacy_tron_manual_failure",
                    AuditLog.details.contains(f"tx_id={transaction_id};"),
                )
            )
            assert tx.status == TxStatus.PENDING
            assert audit is None
    finally:
        async with session_factory() as cleanup:
            if transaction_id is not None:
                await cleanup.execute(
                    delete(AuditLog).where(
                        AuditLog.action == "legacy_tron_manual_failure",
                        AuditLog.details.contains(f"tx_id={transaction_id};"),
                    )
                )
                await cleanup.execute(
                    delete(Transaction).where(Transaction.id == transaction_id)
                )
            if wallet_id is not None:
                await cleanup.execute(delete(Wallet).where(Wallet.id == wallet_id))
            if user_id is not None:
                await cleanup.execute(delete(User).where(User.id == user_id))
            if network_created and network_id is not None:
                await cleanup.execute(
                    delete(SupportedNetwork).where(SupportedNetwork.id == network_id)
                )
            await cleanup.commit()
        await engine.dispose()
