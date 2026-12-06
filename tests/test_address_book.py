from __future__ import annotations

import os
import time
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app.core.config import Settings
from app.database.enums import UserStatus
from app.database.models import SavedRecipient, SupportedNetwork, User
from app.database.seed import seed_networks
from app.services.address_book_service import AddressBookService

DATABASE_URL = os.environ.get("STAGE21_TEST_DATABASE_URL", "")


@pytest.fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:stage26-address-book-test",
        NETWORK_MODE="testnet",
        RPC_ETHEREUM="https://ethereum-sepolia-rpc.publicnode.com",
        RPC_BSC="https://bsc-testnet-rpc.publicnode.com",
        RPC_POLYGON="https://polygon-amoy-bor-rpc.publicnode.com",
        RPC_ARBITRUM="https://arbitrum-sepolia-rpc.publicnode.com",
        RPC_BASE="https://base-sepolia-rpc.publicnode.com",
    )


@pytest.fixture
async def test_sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    if not DATABASE_URL:
        pytest.skip("Set STAGE21_TEST_DATABASE_URL to the isolated Stage 21 PostgreSQL database")
    parsed = make_url(DATABASE_URL)
    if (
        parsed.drivername != "postgresql+asyncpg"
        or parsed.host not in {"127.0.0.1", "localhost"}
        or not parsed.database
        or not parsed.database.startswith("stage21_test_")
    ):
        pytest.fail("Refusing to use a non-local or non-Stage 21 test database")
    engine = create_async_engine(DATABASE_URL, poolclass=NullPool)
    async with engine.connect() as connection:
        revision = await connection.scalar(text("SELECT version_num FROM alembic_version"))
        if revision not in {
            "0046_saved_recipients",
            "0051_schema_drift_alignment",
            "0052_fee_payout_policy_alignment",
            "0053_scoped_wallet_creation",
            "0054_hash_check_passwords",
            "0055_bind_quote_wallet",
            "0056_testnet_deposit_ledger",
            "0057_testnet_deposit_guard",
            "0059_wallet_scan_bootstrap",
        }:
            pytest.fail(
                "Expected migration 0046_saved_recipients or "
                "0051_schema_drift_alignment or "
                "0052_fee_payout_policy_alignment or "
                "0053_scoped_wallet_creation or "
                "0054_hash_check_passwords or "
                "0055_bind_quote_wallet, 0056_testnet_deposit_ledger, or "
                f"0059_wallet_scan_bootstrap, found {revision!r}"
            )
    sessions = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    yield sessions
    await engine.dispose()


async def _ensure_networks(
    session: AsyncSession,
    settings: Settings,
) -> None:
    existing = await session.scalar(
        select(SupportedNetwork.id).where(SupportedNetwork.key == "ethereum")
    )
    if existing is None:
        await seed_networks(session, settings)


def _new_telegram_id() -> int:
    return (time.time_ns() % (2**62)) + 100_000


@pytest.mark.asyncio
async def test_address_book_persistence_crud_and_owner_isolation(
    test_sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    owner_id: int
    other_user_id: int
    recipient_id: int
    async with test_sessions() as session:
        await _ensure_networks(session, settings)
        owner = User(
            telegram_id=_new_telegram_id(),
            language="en",
            status=UserStatus.ACTIVE,
        )
        other = User(
            telegram_id=_new_telegram_id() + 1,
            language="en",
            status=UserStatus.ACTIVE,
        )
        session.add_all([owner, other])
        await session.commit()
        owner_id, other_user_id = owner.id, other.id

        service = AddressBookService(session, settings)
        recipient = await service.add(
            user_id=owner_id,
            network_key="ethereum",
            symbol="ETH",
            name="Treasury",
            address="0x0000000000000000000000000000000000000001",
        )
        recipient_id = recipient.id
        assert recipient.address == "0x0000000000000000000000000000000000000001"
        with pytest.raises(ValueError, match="already exists"):
            await service.add(
                user_id=owner_id,
                network_key="ethereum",
                symbol="ETH",
                name="treasury",
                address="0x0000000000000000000000000000000000000002",
            )
        assert await service.get_owned(other_user_id, recipient_id) is None
        assert await service.delete(user_id=other_user_id, recipient_id=recipient_id) is False
        assert len(
            await service.list_for_user(owner_id, search="treas", limit=10)
        ) == 1

        updated = await service.rename(
            user_id=owner_id,
            recipient_id=recipient_id,
            name="Cold Storage",
        )
        assert updated.id == recipient_id
        assert updated.address == recipient.address
        updated = await service.update_address(
            user_id=owner_id,
            recipient_id=recipient_id,
            address="0x0000000000000000000000000000000000000002",
        )
        assert updated.address == "0x0000000000000000000000000000000000000002"

    async with test_sessions() as session:
        persisted = await session.scalar(
            select(SavedRecipient).where(
                SavedRecipient.id == recipient_id,
                SavedRecipient.user_id == owner_id,
            )
        )
        assert persisted is not None
        assert persisted.name == "Cold Storage"
        assert persisted.address == "0x0000000000000000000000000000000000000002"
        assert await AddressBookService(session, settings).delete(
            user_id=owner_id,
            recipient_id=recipient_id,
        )


@pytest.mark.asyncio
async def test_address_book_rejects_invalid_or_mismatched_asset_addresses(
    test_sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    async with test_sessions() as session:
        await _ensure_networks(session, settings)
        user = User(
            telegram_id=_new_telegram_id(),
            language="en",
            status=UserStatus.ACTIVE,
        )
        session.add(user)
        await session.commit()
        service = AddressBookService(session, settings)
        with pytest.raises(ValueError, match="Invalid address"):
            await service.add(
                user_id=user.id,
                network_key="ethereum",
                symbol="ETH",
                name="Bad address",
                address="not-an-ethereum-address",
            )
        with pytest.raises(ValueError, match="unavailable"):
            await service.add(
                user_id=user.id,
                network_key="ethereum",
                symbol="SOL",
                name="Wrong network",
                address="11111111111111111111111111111111",
            )
        with pytest.raises(ValueError, match="TRON recipients"):
            await service.add(
                user_id=user.id,
                network_key="tron_shasta",
                symbol="TRX",
                name="Shasta",
                address="TMVQGm1qAQYVdetCeGRRkTWYYrLXuHK2HC",
            )
