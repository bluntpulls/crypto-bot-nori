from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.database.enums import AssetKind, UserStatus, WalletMode
from app.database.models import (
    AuditLog,
    SupportedNetwork,
    SupportedToken,
    User,
    Wallet,
    WalletAddress,
)
from app.services.wallet_service import WalletService
from scripts.provision_isolated_test_databases import parse_runner_database_url


class _NoNetworkAdapter:
    def get_balance(self, *_args: object, **_kwargs: object) -> None:
        raise AssertionError("Wallet creation must not call an RPC")

    def get_token_balance(self, *_args: object, **_kwargs: object) -> None:
        raise AssertionError("Wallet creation must not call an RPC")

    def estimate_fee(self, *_args: object, **_kwargs: object) -> None:
        raise AssertionError("Wallet creation must not call an RPC")

    def send_transaction(self, *_args: object, **_kwargs: object) -> None:
        raise AssertionError("Wallet creation must not broadcast a transaction")

    def validate_address(self, address: str) -> str:
        return address


class _AdapterRegistry:
    def get(self, *_args: object, **_kwargs: object) -> _NoNetworkAdapter:
        return _NoNetworkAdapter()


class _TestSettings:
    custodial_enabled = True
    is_testnet = True
    max_wallets_per_user = 20
    wallet_create_cooldown_seconds = 0
    wallet_create_rate_limit = 20
    max_wallet_creations_per_day = 20
    encryption_key = Fernet.generate_key().decode()

    def rpc_for(self, _network_key: str) -> str:
        return "test-only://no-network-access"


@pytest_asyncio.fixture
async def postgres_sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    database_url = os.environ.get("STAGE22_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Set STAGE22_TEST_DATABASE_URL to an isolated PostgreSQL test database")

    try:
        parse_runner_database_url(
            database_url,
            "stage22_test",
            expected_port=int(os.environ.get("NORIX_TEST_DATABASE_PORT", "55433")),
        )
    except ValueError as exc:
        raise AssertionError(str(exc)) from exc

    engine = create_async_engine(database_url, pool_pre_ping=True)
    try:
        async with engine.connect() as connection:
            revision = await connection.scalar(text("SELECT version_num FROM alembic_version"))
            owner = await connection.scalar(
                text(
                    "SELECT pg_get_userbyid(datdba) FROM pg_database "
                    "WHERE datname = current_database()"
                )
            )
            if owner != "norix_test_runner":
                raise AssertionError("Stage22 test database owner is not norix_test_runner")
            if revision != "0073_ethereum_mainnet_usdt_identity":
                raise AssertionError(
                    "Expected PostgreSQL at revision "
                    f"0073_ethereum_mainnet_usdt_identity, got {revision!r}"
                )
        yield async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    finally:
        await engine.dispose()


async def _add_test_routes(
    session: AsyncSession,
) -> tuple[User, SupportedNetwork, SupportedToken, SupportedNetwork, SupportedToken]:
    suffix = uuid.uuid4().hex[:10]
    user = User(
        telegram_id=2_000_000_000 + int(suffix, 16),
        username=f"pgtest_{suffix}",
        language="en",
        status=UserStatus.ACTIVE,
    )
    ethereum = SupportedNetwork(
        key=f"pg_eth_{suffix}",
        name="PostgreSQL test EVM A",
        network_family="evm",
        chain_id=300_000 + int(suffix[:4], 16),
        is_testnet=True,
        native_symbol="ETH",
        explorer_url="http://127.0.0.1/",
        is_active=True,
    )
    bsc = SupportedNetwork(
        key=f"pg_bsc_{suffix}",
        name="PostgreSQL test EVM B",
        network_family="evm",
        chain_id=400_000 + int(suffix[:4], 16),
        is_testnet=True,
        native_symbol="BNB",
        explorer_url="http://127.0.0.1/",
        is_active=True,
    )
    eth_token = SupportedToken(
        network=ethereum,
        symbol="ETH",
        name="Test Ether",
        kind=AssetKind.NATIVE,
        decimals=18,
        is_active=True,
    )
    bnb_token = SupportedToken(
        network=bsc,
        symbol="BNB",
        name="Test BNB",
        kind=AssetKind.NATIVE,
        decimals=18,
        is_active=True,
    )
    session.add_all([user, ethereum, bsc, eth_token, bnb_token])
    await session.commit()
    return user, ethereum, eth_token, bsc, bnb_token


def _service(session: AsyncSession) -> WalletService:
    return WalletService(session, _TestSettings(), _AdapterRegistry())


@pytest.mark.asyncio
async def test_postgres_creation_is_single_route_idempotent_and_preserves_legacy_wallet(
    postgres_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with postgres_sessions() as session:
        user, ethereum, _eth, bsc, bnb = await _add_test_routes(session)
        legacy = Wallet(
            user_id=user.id,
            mode=WalletMode.CUSTODIAL,
            encrypted_private_key=None,
            encrypted_solana_key=None,
            encrypted_tron_key=None,
            label=f"Legacy {uuid.uuid4().hex[:8]}",
            status="active",
            wallet_type="custodial",
            is_selected=True,
            is_active=True,
        )
        session.add(legacy)
        await session.flush()
        original_address = WalletAddress(
            wallet_id=legacy.id,
            network_id=ethereum.id,
            address=f"legacy-{uuid.uuid4().hex}",
            last_scanned_block=7,
        )
        session.add(original_address)
        await session.commit()
        legacy_id = legacy.id
        legacy_address_id = original_address.id
        legacy_label = legacy.label

        service = _service(session)
        created = await service.create_wallet(
            user,
            name=f"Selected {uuid.uuid4().hex[:8]}",
            idempotency_key=f"pg-wallet:{uuid.uuid4()}",
            network_key=bsc.key,
            asset_token_id=bnb.id,
        )
        replay = await service.create_wallet(
            user,
            name=created.label,
            idempotency_key=created.creation_idempotency_key,
            network_key=bsc.key,
            asset_token_id=bnb.id,
        )

        assert replay.id == created.id
        rows = list(
            await session.scalars(
                select(Wallet)
                .where(Wallet.user_id == user.id)
                .order_by(Wallet.id)
            )
        )
        assert len(rows) == 2
        addresses = list(
            await session.scalars(
                select(WalletAddress).where(WalletAddress.wallet_id == created.id)
            )
        )
        assert created.network_id == bsc.id
        assert created.asset_token_id == bnb.id
        assert len(addresses) == 1
        assert addresses[0].network_id == bsc.id
        assert addresses[0].deposit_scan_state == "pending_bootstrap"
        assert created.encrypted_private_key
        assert created.encrypted_solana_key is None

        saved_legacy = await session.get(Wallet, legacy_id)
        saved_address = await session.get(WalletAddress, legacy_address_id)
        assert saved_legacy is not None
        assert saved_legacy.network_id is None
        assert saved_legacy.asset_token_id is None
        assert saved_legacy.label == legacy_label
        assert saved_address is not None
        assert saved_address.address == original_address.address
        assert saved_address.network_id == ethereum.id

        with pytest.raises(ValueError, match="another wallet"):
            await service.create_wallet(
                user,
                name=created.label,
                idempotency_key=created.creation_idempotency_key,
                network_key=ethereum.key,
                asset_token_id=_eth.id,
            )
        assert await session.scalar(
            select(func.count()).select_from(Wallet).where(Wallet.user_id == user.id)
        ) == 2


@pytest.mark.asyncio
async def test_postgres_wallet_selection_persists_across_refresh_and_is_owner_scoped(
    postgres_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with postgres_sessions() as session:
        user, ethereum, eth, bsc, bnb = await _add_test_routes(session)
        other_user = User(
            telegram_id=3_000_000_000_000 + int(uuid.uuid4().hex[:10], 16),
            username=f"other_{uuid.uuid4().hex[:8]}",
            language="en",
            status=UserStatus.ACTIVE,
        )
        session.add(other_user)
        await session.commit()

        service = _service(session)
        first_name = f"Primary {uuid.uuid4().hex[:8]}"
        first_key = f"pg-wallet-flow:{uuid.uuid4()}"
        first = await service.create_wallet(
            user,
            name=first_name,
            idempotency_key=first_key,
            network_key=bsc.key,
            asset_token_id=bnb.id,
            select_new=True,
        )
        first_address = service.address_for_network(first, bsc.id)
        assert first_address
        assert first.is_selected is True
        assert first.user_id == user.id
        assert first.network_id == bsc.id
        assert first.asset_token_id == bnb.id

        replay = await service.create_wallet(
            user,
            name=first_name,
            idempotency_key=first_key,
            network_key=bsc.key,
            asset_token_id=bnb.id,
            select_new=True,
        )
        assert replay.id == first.id
        assert service.address_for_network(replay, bsc.id) == first_address
        with pytest.raises(ValueError, match="another wallet"):
            await service.create_wallet(
                user,
                name=f"{first_name} renamed",
                idempotency_key=first_key,
                network_key=bsc.key,
                asset_token_id=bnb.id,
                select_new=True,
            )

        selected_after_create = await service.get_selected_wallet(user.id)
        assert selected_after_create is not None
        assert selected_after_create.id == first.id
        assert selected_after_create.label == first_name
        assert service.address_for_network(selected_after_create, bsc.id) == first_address
        assert len(await service.list_wallets(user.id)) == 1

        second_name = f"Secondary {uuid.uuid4().hex[:8]}"
        second = await service.create_wallet(
            user,
            name=second_name,
            idempotency_key=f"pg-wallet-flow:{uuid.uuid4()}",
            network_key=ethereum.key,
            asset_token_id=eth.id,
            select_new=True,
        )
        second_address = service.address_for_network(second, ethereum.id)
        assert second_address
        assert second_address != first_address
        assert second.is_selected is True
        assert second.label == second_name

        await service.select_wallet(first.id, user.id)
        selected_first = await service.get_selected_wallet(user.id)
        assert selected_first is not None
        assert selected_first.id == first.id
        assert selected_first.label == first_name
        assert service.address_for_network(selected_first, bsc.id) == first_address

        await service.select_wallet(second.id, user.id)
        assert await service.get_wallet(first.id, other_user.id) is None
        user_id = user.id
        other_user_id = other_user.id
        first_id = first.id
        second_id = second.id

    async with postgres_sessions() as refreshed_session:
        refreshed_service = _service(refreshed_session)
        selected_after_refresh = await refreshed_service.get_selected_wallet(user_id)
        assert selected_after_refresh is not None
        assert selected_after_refresh.id == second_id
        assert selected_after_refresh.label == second_name
        assert (
            refreshed_service.address_for_network(selected_after_refresh, ethereum.id)
            == second_address
        )
        assert await refreshed_service.get_wallet(first_id, user_id) is not None
        assert await refreshed_service.get_wallet(second_id, other_user_id) is None


@pytest.mark.asyncio
async def test_postgres_enforces_wallet_asset_network_pair_and_composite_foreign_key(
    postgres_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with postgres_sessions() as session:
        user, ethereum, eth_token, bsc, bnb = await _add_test_routes(session)

    async with postgres_sessions() as session:
        partial = Wallet(
            user_id=user.id,
            network_id=ethereum.id,
            asset_token_id=None,
            mode=WalletMode.CUSTODIAL,
            label=f"partial-{uuid.uuid4().hex[:8]}",
            status="active",
            wallet_type="custodial",
            is_active=True,
        )
        session.add(partial)
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()

    async with postgres_sessions() as session:
        mismatched = Wallet(
            user_id=user.id,
            network_id=ethereum.id,
            asset_token_id=bnb.id,
            mode=WalletMode.CUSTODIAL,
            label=f"mismatch-{uuid.uuid4().hex[:8]}",
            status="active",
            wallet_type="custodial",
            is_active=True,
        )
        session.add(mismatched)
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()

    async with postgres_sessions() as session:
        legacy = Wallet(
            user_id=user.id,
            network_id=None,
            asset_token_id=None,
            mode=WalletMode.CUSTODIAL,
            label=f"legacy-{uuid.uuid4().hex[:8]}",
            status="active",
            wallet_type="custodial",
            is_active=True,
        )
        session.add(legacy)
        await session.commit()
        assert legacy.network_id is None
        assert legacy.asset_token_id is None

    assert eth_token.network_id == ethereum.id
    assert bnb.network_id == bsc.id


@pytest.mark.asyncio
async def test_postgres_wallet_and_address_roll_back_on_database_error(
    postgres_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with postgres_sessions() as seed_session:
        user, _ethereum, _eth, bsc, bnb = await _add_test_routes(seed_session)

    async with postgres_sessions() as session:
        service = _service(session)

        async def add_invalid_audit(
            user_id: int,
            _action: str,
            _details: str | None = None,
        ) -> None:
            session.add(AuditLog(user_id=user_id, action="x" * 65, details="rollback-test"))

        service.audit.add = add_invalid_audit
        with pytest.raises(RuntimeError, match="database operation failed"):
            await service.create_wallet(
                user,
                name=f"Rollback {uuid.uuid4().hex[:8]}",
                idempotency_key=f"pg-rollback:{uuid.uuid4()}",
                network_key=bsc.key,
                asset_token_id=bnb.id,
            )

    async with postgres_sessions() as verify_session:
        assert await verify_session.scalar(
            select(func.count())
            .select_from(Wallet)
            .where(Wallet.user_id == user.id)
        ) == 0
        assert await verify_session.scalar(
            select(func.count())
            .select_from(WalletAddress)
            .join(Wallet, Wallet.id == WalletAddress.wallet_id)
            .where(Wallet.user_id == user.id)
        ) == 0
        assert await verify_session.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.user_id == user.id, AuditLog.details == "rollback-test")
        ) == 0


@pytest.mark.asyncio
async def test_postgres_concurrent_idempotent_creations_produce_one_wallet(
    postgres_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with postgres_sessions() as seed_session:
        user, _ethereum, _eth, bsc, bnb = await _add_test_routes(seed_session)

    key = f"pg-concurrent:{uuid.uuid4()}"
    label = f"Concurrent {uuid.uuid4().hex[:8]}"

    async def create_once() -> int:
        async with postgres_sessions() as session:
            wallet = await _service(session).create_wallet(
                user,
                name=label,
                idempotency_key=key,
                network_key=bsc.key,
                asset_token_id=bnb.id,
            )
            return wallet.id

    wallet_ids = await asyncio.gather(create_once(), create_once())
    assert wallet_ids[0] == wallet_ids[1]

    async with postgres_sessions() as verify_session:
        assert await verify_session.scalar(
            select(func.count())
            .select_from(Wallet)
            .where(Wallet.user_id == user.id)
        ) == 1
        assert await verify_session.scalar(
            select(func.count())
            .select_from(WalletAddress)
            .where(WalletAddress.wallet_id == wallet_ids[0])
        ) == 1
