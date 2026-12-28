from __future__ import annotations

import asyncio
import itertools
import os
import time
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import base58
import httpx
import pytest
from eth_account import Account
from fastapi import FastAPI
from solders.keypair import Keypair as SolanaKeypair
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app.api.dependencies.auth import require_telegram_user, settings_dep
from app.api.routes import wallets as wallet_routes
from app.blockchain.services.registry import AdapterRegistry
from app.core.config import Settings
from app.core.security import KeyVault, generate_encryption_key
from app.database.enums import UserStatus, WalletMode
from app.database.models import User, Wallet, WalletAddress
from app.database.repositories import NetworkRepository, WalletRepository
from app.database.seed import seed_networks
from app.database.session import get_session
from app.services import wallet_service as wallet_service_module
from app.services.financial_ledger_service import FinancialLedgerService
from app.services.tron_wallet import (
    generate_tron_keypair,
    tron_address_from_private_key,
    validate_tron_address,
)
from app.services.wallet_service import WalletService
from scripts.provision_isolated_test_databases import parse_runner_database_url

ROOT_DATABASE_URL = os.environ.get("STAGE23_TEST_DATABASE_URL", "")
TEST_PRIVATE_KEY = "0x" + "0" * 63 + "1"
TEST_TRON_ADDRESS = "TMVQGm1qAQYVdetCeGRRkTWYYrLXuHK2HC"
_telegram_ids = itertools.count(time.time_ns())
_test_private_keys = itertools.count(time.time_ns())


def _new_test_keypair() -> tuple[str, str]:
    private_key = f"0x{next(_test_private_keys):064x}"
    return private_key, tron_address_from_private_key(private_key)


@pytest.fixture
def settings() -> Settings:
    return Settings(
        TELEGRAM_BOT_TOKEN="123456789:stage23-test-only",
        NETWORK_MODE="testnet",
        CUSTODIAL_ENABLED=True,
        ENCRYPTION_KEY=generate_encryption_key(),
        TRON_SHASTA_RPC_URL="https://api.shasta.trongrid.io",
        WALLET_CREATE_COOLDOWN_SECONDS=0,
    )


@pytest.fixture
async def test_sessions(settings: Settings) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    if not ROOT_DATABASE_URL:
        pytest.skip("Set STAGE23_TEST_DATABASE_URL to an isolated local PostgreSQL database")
    try:
        parse_runner_database_url(ROOT_DATABASE_URL, "stage23_test_nori_r2")
    except ValueError as exc:
        pytest.fail(str(exc))

    engine = create_async_engine(ROOT_DATABASE_URL, poolclass=NullPool)
    async with engine.connect() as connection:
        version = await connection.scalar(text("SELECT version_num FROM alembic_version"))
        owner = await connection.scalar(
            text(
                "SELECT pg_get_userbyid(datdba) FROM pg_database "
                "WHERE datname = current_database()"
            )
        )
        if owner != "norix_test_runner":
            pytest.fail("Stage23 test database owner is not norix_test_runner")
        if version != "0080_ledger_status_nonce_lock":
            pytest.fail(
                "Expected migration 0080_ledger_status_nonce_lock, "
                f"found {version!r}"
            )

    sessions = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with sessions() as session:
        await seed_networks(session, settings)
    yield sessions
    await engine.dispose()


def _api(
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    user_id: int,
    telegram_id: int,
) -> FastAPI:
    app = FastAPI()
    app.include_router(wallet_routes.router)

    async def get_test_session() -> AsyncIterator[AsyncSession]:
        async with sessions() as session:
            yield session

    async def get_test_user() -> User:
        return User(
            id=user_id,
            telegram_id=telegram_id,
            language="en",
            status=UserStatus.ACTIVE,
        )

    app.dependency_overrides[get_session] = get_test_session
    app.dependency_overrides[settings_dep] = lambda: settings
    app.dependency_overrides[require_telegram_user] = get_test_user
    return app


async def _create_wallet(
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    mode: WalletMode = WalletMode.CUSTODIAL,
    status: str = "active",
    is_active: bool = True,
    is_selected: bool = True,
    user_id: int | None = None,
) -> tuple[int, int, int]:
    async with sessions() as session:
        if user_id is None:
            user = User(
                telegram_id=next(_telegram_ids),
                language="en",
                status=UserStatus.ACTIVE,
            )
            session.add(user)
            await session.flush()
        else:
            user = await session.get(User, user_id)
            assert user is not None

        custodial = mode == WalletMode.CUSTODIAL
        vault = KeyVault(settings)
        wallet = Wallet(
            user_id=user.id,
            mode=mode,
            encrypted_private_key=vault.encrypt("test-only-evm-key") if custodial else None,
            encrypted_solana_key=vault.encrypt("test-only-solana-key") if custodial else None,
            label="Test wallet",
            status=status,
            wallet_type="custodial" if custodial else "watch_only",
            is_selected=is_selected,
            is_active=is_active,
        )
        session.add(wallet)
        await session.commit()
        return user.id, user.telegram_id, wallet.id


@pytest.mark.asyncio
async def test_custom_wallet_label_persists_and_rename_preserves_wallet_identity(
    test_sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    async with test_sessions() as session:
        owner = User(
            telegram_id=next(_telegram_ids),
            language="en",
            status=UserStatus.ACTIVE,
        )
        other_owner = User(
            telegram_id=next(_telegram_ids),
            language="en",
            status=UserStatus.ACTIVE,
        )
        session.add_all([owner, other_owner])
        await session.flush()
        owner_id = owner.id
        other_owner_id = other_owner.id

        service = WalletService(session, settings, AdapterRegistry(settings))
        wallet = await service.create_wallet(
            owner,
            name="Personal",
            idempotency_key=f"stage24-label:{owner.telegram_id}:personal",
        )
        second_wallet = await service.create_wallet(owner, name="Reserve")
        other_wallet = await service.create_wallet(other_owner, name="Personal")
        wallet_id = wallet.id
        second_wallet_id = second_wallet.id
        other_wallet_id = other_wallet.id
        original_private_key = wallet.encrypted_private_key
        original_solana_key = wallet.encrypted_solana_key
        original_addresses = list(
            (
                await session.scalars(
                    select(WalletAddress.address)
                    .where(WalletAddress.wallet_id == wallet_id)
                    .order_by(WalletAddress.network_id)
                )
            ).all()
        )
        original_balances = await FinancialLedgerService(
            session
        ).wallet_account_balances(wallet_id)

        replay = await service.create_wallet(
            owner,
            name="Personal",
            idempotency_key=f"stage24-label:{owner.telegram_id}:personal",
        )
        assert replay.id == wallet_id
        with pytest.raises(
            ValueError,
            match="Idempotency key was already used for another wallet",
        ):
            await service.create_wallet(
                owner,
                name="Ignored replay name",
                idempotency_key=f"stage24-label:{owner.telegram_id}:personal",
            )

        with pytest.raises(ValueError, match="already exists"):
            await service.rename_wallet(wallet_id, owner_id, " reserve ")
        with pytest.raises(LookupError, match="Wallet not found"):
            await service.rename_wallet(other_wallet_id, owner_id, "Hijacked")

        renamed = await service.rename_wallet(wallet_id, owner_id, "  Treasury  ")
        assert renamed.label == "Treasury"
        await service.select_wallet(wallet_id, owner_id)

    async with test_sessions() as session:
        persisted = await session.get(Wallet, wallet_id)
        second = await session.get(Wallet, second_wallet_id)
        other = await session.get(Wallet, other_wallet_id)
        assert persisted is not None
        assert second is not None
        assert other is not None

        persisted_addresses = list(
            (
                await session.scalars(
                    select(WalletAddress.address)
                    .where(WalletAddress.wallet_id == wallet_id)
                    .order_by(WalletAddress.network_id)
                )
            ).all()
        )
        persisted_balances = await FinancialLedgerService(
            session
        ).wallet_account_balances(wallet_id)

        assert persisted.user_id == owner_id
        assert persisted.label == "Treasury"
        assert persisted.is_selected is True
        assert second.is_selected is False
        assert other.user_id == other_owner_id
        assert other.label == "Personal"
        assert persisted.encrypted_private_key == original_private_key
        assert persisted.encrypted_solana_key == original_solana_key
        assert persisted_addresses == original_addresses
        assert persisted_balances == original_balances == []


@pytest.mark.asyncio
async def test_selected_shasta_wallet_is_atomically_provisioned_with_zero_balance(
    test_sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id, telegram_id, existing_wallet_id = await _create_wallet(
        test_sessions,
        settings,
    )
    private_key, expected_address = _new_test_keypair()
    monkeypatch.setattr(
        wallet_service_module,
        "generate_tron_keypair",
        lambda: (private_key, expected_address),
    )

    async with test_sessions() as session:
        user = await session.get(User, user_id)
        assert user is not None
        service = WalletService(session, settings, AdapterRegistry(settings))
        created = await service.create_wallet(
            user,
            name="Shasta Savings",
            idempotency_key=f"stage25-create:{telegram_id}",
            network_key="tron_shasta",
            select_new=True,
        )
        wallet_id = created.id
        wallet = await service.get_wallet(wallet_id, user_id)
        previous_wallet = await service.get_wallet(existing_wallet_id, user_id)
        assert wallet is not None
        assert previous_wallet is not None
        assert wallet.status == "active"
        assert wallet.is_active is True
        assert wallet.is_selected is True
        assert previous_wallet.is_selected is False
        assert wallet.label == "Shasta Savings"
        assert wallet.network_id is not None
        assert wallet.asset_token_id is not None
        assert wallet.encrypted_tron_key is not None
        decrypted_tron_key = KeyVault(settings).decrypt(wallet.encrypted_tron_key)
        assert tron_address_from_private_key(decrypted_tron_key) == expected_address

        tron_network = await service.networks.get_by_key("tron_shasta")
        assert tron_network is not None
        assert wallet.network_id == tron_network.id
        assert service.address_for_network(wallet, tron_network.id) == expected_address
        assert wallet.encrypted_private_key is None
        assert wallet.encrypted_solana_key is None
        assert all(
            item.network_id == tron_network.id
            for item in wallet.addresses
        )
        assert await FinancialLedgerService(session).wallet_account_balances(wallet_id) == []

    async with test_sessions() as session:
        persisted = await session.get(Wallet, wallet_id)
        assert persisted is not None
        assert persisted.status == "active"
        assert persisted.is_active is True
        assert persisted.is_selected is True


@pytest.mark.asyncio
async def test_failed_network_provisioning_rolls_back_wallet_creation(
    test_sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id, _, existing_wallet_id = await _create_wallet(test_sessions, settings)

    def fail_generation() -> tuple[str, str]:
        raise RuntimeError("local test key generation failure")

    monkeypatch.setattr(
        wallet_service_module,
        "generate_tron_keypair",
        fail_generation,
    )
    async with test_sessions() as session:
        user = await session.get(User, user_id)
        assert user is not None
        service = WalletService(session, settings, AdapterRegistry(settings))
        with pytest.raises(RuntimeError, match="local test key generation failure"):
            await service.create_wallet(
                user,
                name="Incomplete wallet",
                network_key="tron_shasta",
                select_new=True,
            )

    async with test_sessions() as session:
        count = await session.scalar(
            select(func.count()).select_from(Wallet).where(Wallet.user_id == user_id)
        )
        existing = await session.get(Wallet, existing_wallet_id)
        assert count == 1
        assert existing is not None
        assert existing.is_active is True
        assert existing.is_selected is True


@pytest.mark.asyncio
async def test_failed_tron_address_insert_rolls_back_wallet_and_all_addresses(
    test_sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id, _, existing_wallet_id = await _create_wallet(test_sessions, settings)
    private_key, address = _new_test_keypair()
    monkeypatch.setattr(
        wallet_service_module,
        "generate_tron_keypair",
        lambda: (private_key, address),
    )
    async with test_sessions() as session:
        tron_network = await NetworkRepository(session).get_by_key("tron_shasta")
        assert tron_network is not None
        tron_network_id = tron_network.id

    original_add_address = WalletRepository.add_address

    async def fail_after_tron_address_insert(
        repository: WalletRepository,
        wallet_address: WalletAddress,
    ) -> WalletAddress:
        result = await original_add_address(repository, wallet_address)
        if wallet_address.network_id == tron_network_id:
            raise RuntimeError("test failure after TRON address insert")
        return result

    monkeypatch.setattr(WalletRepository, "add_address", fail_after_tron_address_insert)

    async with test_sessions() as session:
        user = await session.get(User, user_id)
        assert user is not None
        service = WalletService(session, settings, AdapterRegistry(settings))
        with pytest.raises(RuntimeError, match="test failure after TRON address insert"):
            await service.create_wallet(
                user,
                name="Rollback wallet",
                network_key="tron_shasta",
                select_new=True,
            )

    async with test_sessions() as session:
        wallet_count = await session.scalar(
            select(func.count()).select_from(Wallet).where(Wallet.user_id == user_id)
        )
        address_count = await session.scalar(
            select(func.count())
            .select_from(WalletAddress)
            .join(Wallet, Wallet.id == WalletAddress.wallet_id)
            .where(Wallet.user_id == user_id)
        )
        assert wallet_count == 1
        assert address_count == 0
        existing = await session.get(Wallet, existing_wallet_id)
        assert existing is not None
        assert existing.is_active is True
        assert existing.is_selected is True


def test_tron_key_generation_and_base58check_vector() -> None:
    first_key, first_address = generate_tron_keypair()
    second_key, second_address = generate_tron_keypair()
    evm_key = Account.create().key.hex()

    assert first_key != second_key
    assert first_key != evm_key
    assert first_address != second_address
    assert tron_address_from_private_key(TEST_PRIVATE_KEY) == TEST_TRON_ADDRESS
    assert validate_tron_address(TEST_TRON_ADDRESS) == TEST_TRON_ADDRESS


@pytest.mark.parametrize(
    "address",
    [
        "0x7e5f4552091a69125d5dfcb7b8c2659029395bdf",
        "not-an-address",
        "",
    ],
)
def test_tron_address_validation_rejects_noncanonical_addresses(address: str) -> None:
    with pytest.raises(ValueError, match="Invalid TRON address"):
        validate_tron_address(address)


def test_tron_address_validation_rejects_bad_checksum() -> None:
    replacement = "1" if TEST_TRON_ADDRESS[-1] != "1" else "2"
    corrupted = TEST_TRON_ADDRESS[:-1] + replacement
    with pytest.raises(ValueError, match="Invalid TRON address"):
        validate_tron_address(corrupted)


@pytest.mark.asyncio
async def test_explicit_provisioning_is_encrypted_and_api_returns_only_address(
    test_sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    user_id, telegram_id, wallet_id = await _create_wallet(test_sessions, settings)
    test_private_key, test_address = _new_test_keypair()
    existing_evm_key = Account.create().key.hex()
    existing_solana_key = base58.b58encode(bytes(SolanaKeypair())).decode()
    async with test_sessions() as session:
        wallet = await session.get(Wallet, wallet_id)
        assert wallet is not None
        vault = KeyVault(settings)
        wallet.encrypted_private_key = vault.encrypt(existing_evm_key)
        wallet.encrypted_solana_key = vault.encrypt(existing_solana_key)
        await session.commit()
        evm_ciphertext = wallet.encrypted_private_key
        solana_ciphertext = wallet.encrypted_solana_key

    monkeypatch.setattr(
        wallet_service_module,
        "generate_tron_keypair",
        lambda: (test_private_key, test_address),
    )
    api = _api(test_sessions, settings, user_id, telegram_id)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://test",
    ) as client:
        response = await client.post(f"/wallets/{wallet_id}/provision/tron")

    assert response.status_code == 200
    assert response.json() == {"address": test_address}
    assert test_private_key not in response.text

    async with test_sessions() as session:
        wallet = await session.get(Wallet, wallet_id)
        assert wallet is not None
        encrypted = wallet.encrypted_tron_key
        assert encrypted is not None
        assert test_private_key not in encrypted
        assert KeyVault(settings).decrypt(encrypted) == test_private_key
        assert wallet.encrypted_private_key is not None
        assert wallet.encrypted_solana_key is not None
        assert wallet.encrypted_private_key == evm_ciphertext
        assert wallet.encrypted_solana_key == solana_ciphertext
        assert KeyVault(settings).decrypt(wallet.encrypted_private_key) == existing_evm_key
        assert KeyVault(settings).decrypt(wallet.encrypted_solana_key) == existing_solana_key
        assert test_private_key != existing_evm_key
        assert test_private_key != existing_solana_key
        address_count = await session.scalar(
            select(func.count())
            .select_from(WalletAddress)
            .where(WalletAddress.wallet_id == wallet_id)
        )
        tron_network = await NetworkRepository(session).get_by_key("tron_shasta")
        assert tron_network is not None
        tron_address = await session.scalar(
            select(WalletAddress).where(
                WalletAddress.wallet_id == wallet_id,
                WalletAddress.network_id == tron_network.id,
            )
        )
        assert address_count == 1
        assert tron_address is not None
        assert tron_address.address == test_address
    captured = capsys.readouterr()
    log_output = captured.out + captured.err
    assert test_private_key not in log_output
    assert encrypted not in log_output
    assert settings.encryption_key not in log_output


@pytest.mark.asyncio
async def test_duplicate_provisioning_returns_same_identity_without_new_key(
    test_sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id, telegram_id, wallet_id = await _create_wallet(test_sessions, settings)
    test_private_key, test_address = _new_test_keypair()
    calls = 0

    def generate() -> tuple[str, str]:
        nonlocal calls
        calls += 1
        return test_private_key, test_address

    monkeypatch.setattr(wallet_service_module, "generate_tron_keypair", generate)
    api = _api(test_sessions, settings, user_id, telegram_id)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://test",
    ) as client:
        first = await client.post(f"/wallets/{wallet_id}/provision/tron")
        second = await client.post(f"/wallets/{wallet_id}/provision/tron")

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() == {"address": test_address}
    assert calls == 1


@pytest.mark.asyncio
async def test_provisioning_rejects_unauthorized_archived_and_watch_only_wallets(
    test_sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_id, owner_telegram_id, active_wallet_id = await _create_wallet(
        test_sessions,
        settings,
    )
    _, _, archived_wallet_id = await _create_wallet(
        test_sessions,
        settings,
        status="archived",
        is_active=False,
        is_selected=False,
        user_id=owner_id,
    )
    _, _, watch_only_wallet_id = await _create_wallet(
        test_sessions,
        settings,
        mode=WalletMode.WATCH_ONLY,
        is_selected=False,
        user_id=owner_id,
    )
    other_user_id, other_telegram_id, _ = await _create_wallet(test_sessions, settings)
    monkeypatch.setattr(
        wallet_service_module,
        "generate_tron_keypair",
        lambda: (TEST_PRIVATE_KEY, TEST_TRON_ADDRESS),
    )

    cases = [
        (active_wallet_id, other_user_id, other_telegram_id, 404),
        (archived_wallet_id, owner_id, owner_telegram_id, 403),
        (watch_only_wallet_id, owner_id, owner_telegram_id, 403),
    ]
    for wallet_id, user_id, telegram_id, expected_status in cases:
        api = _api(test_sessions, settings, user_id, telegram_id)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api),
            base_url="http://test",
        ) as client:
            response = await client.post(f"/wallets/{wallet_id}/provision/tron")
        assert response.status_code == expected_status

    async with test_sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(WalletAddress)
                .where(
                    WalletAddress.wallet_id.in_(
                        [active_wallet_id, archived_wallet_id, watch_only_wallet_id]
                    )
                )
            )
            == 0
        )


@pytest.mark.asyncio
async def test_provisioning_rejects_blocked_account(
    test_sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id, _, wallet_id = await _create_wallet(test_sessions, settings)
    async with test_sessions() as session:
        user = await session.get(User, user_id)
        assert user is not None
        user.status = UserStatus.BLOCKED
        await session.commit()

    monkeypatch.setattr(
        wallet_service_module,
        "generate_tron_keypair",
        _new_test_keypair,
    )
    async with test_sessions() as session:
        service = WalletService(session, settings, AdapterRegistry(settings))
        with pytest.raises(PermissionError, match="Account is blocked"):
            await service.provision_tron_address(wallet_id, user_id)

    async with test_sessions() as session:
        wallet = await session.get(Wallet, wallet_id)
        assert wallet is not None
        assert wallet.encrypted_tron_key is None


@pytest.mark.asyncio
async def test_concurrent_provisioning_is_serialized_by_postgresql(
    test_sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id, _, wallet_id = await _create_wallet(test_sessions, settings)
    test_private_key, test_address = _new_test_keypair()
    calls = 0

    def generate() -> tuple[str, str]:
        nonlocal calls
        calls += 1
        return test_private_key, test_address

    monkeypatch.setattr(wallet_service_module, "generate_tron_keypair", generate)

    async def provision() -> str:
        async with test_sessions() as session:
            service = WalletService(session, settings, AdapterRegistry(settings))
            return await service.provision_tron_address(wallet_id, user_id)

    results = await asyncio.wait_for(
        asyncio.gather(provision(), provision()),
        timeout=10,
    )
    assert results == [test_address, test_address]
    assert calls == 1
    async with test_sessions() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(WalletAddress)
            .where(WalletAddress.wallet_id == wallet_id)
        )
        assert count == 1


@pytest.mark.asyncio
async def test_failed_address_insert_rolls_back_encrypted_key(
    test_sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first_user_id, _, first_wallet_id = await _create_wallet(test_sessions, settings)
    second_user_id, _, second_wallet_id = await _create_wallet(test_sessions, settings)
    test_private_key, test_address = _new_test_keypair()
    ciphertext_marker = "test-only-tron-ciphertext-marker"
    monkeypatch.setattr(
        KeyVault,
        "encrypt",
        lambda _vault, _plaintext: ciphertext_marker,
    )
    monkeypatch.setattr(
        wallet_service_module,
        "generate_tron_keypair",
        lambda: (test_private_key, test_address),
    )

    async with test_sessions() as session:
        service = WalletService(session, settings, AdapterRegistry(settings))
        assert await service.provision_tron_address(first_wallet_id, first_user_id) == test_address

    async with test_sessions() as session:
        service = WalletService(session, settings, AdapterRegistry(settings))
        with pytest.raises(
            RuntimeError,
            match="TRON address provisioning failed",
        ) as error:
            await service.provision_tron_address(second_wallet_id, second_user_id)
        assert ciphertext_marker not in str(error.value)

    async with test_sessions() as session:
        second_wallet = await session.get(Wallet, second_wallet_id)
        assert second_wallet is not None
        assert second_wallet.encrypted_tron_key is None
        assert (
            await session.scalar(
                select(func.count())
                .select_from(WalletAddress)
                .where(WalletAddress.wallet_id == second_wallet_id)
            )
            == 0
        )
    captured = capsys.readouterr()
    log_output = captured.out + captured.err
    assert test_private_key not in log_output
    assert ciphertext_marker not in log_output
    assert settings.encryption_key not in log_output


@pytest.mark.asyncio
async def test_generic_wallet_creation_never_provisions_tron(
    test_sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    user_id, _, _ = await _create_wallet(test_sessions, settings, mode=WalletMode.WATCH_ONLY)
    async with test_sessions() as session:
        user = await session.get(User, user_id)
        assert user is not None

        tron_network = await NetworkRepository(session).get_by_key("tron_shasta")
        assert tron_network is not None
        active = await NetworkRepository(session).list_active(testnet=True)
        service = WalletService(session, settings, AdapterRegistry(settings))
        service.networks.list_active = AsyncMock(return_value=[*active, tron_network])
        created = await service.create_wallet(
            user,
            idempotency_key=f"stage23-generic-wallet-{user_id}",
        )
        assert created.encrypted_tron_key is None
        addresses = list(
            await session.scalars(
                select(WalletAddress).where(WalletAddress.wallet_id == created.id)
            )
        )
        assert all(address.network_id != tron_network.id for address in addresses)


@pytest.mark.asyncio
async def test_provisioning_fails_closed_without_shasta_or_on_mainnet(
    test_sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id, _, wallet_id = await _create_wallet(test_sessions, settings)
    generated = False

    def generate() -> tuple[str, str]:
        nonlocal generated
        generated = True
        return TEST_PRIVATE_KEY, TEST_TRON_ADDRESS

    monkeypatch.setattr(wallet_service_module, "generate_tron_keypair", generate)

    for invalid_settings in (
        settings.model_copy(update={"tron_shasta_rpc_url": ""}),
        settings.model_copy(update={"network_mode": "mainnet"}),
    ):
        async with test_sessions() as session:
            service = WalletService(
                session,
                invalid_settings,
                AdapterRegistry(invalid_settings),
            )
            with pytest.raises((PermissionError, ValueError)):
                await service.provision_tron_address(wallet_id, user_id)
    assert not generated


@pytest.mark.asyncio
async def test_provisioning_uses_existing_rate_limits_without_creating_wallets(
    test_sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id, _, first_wallet_id = await _create_wallet(test_sessions, settings)
    _, _, second_wallet_id = await _create_wallet(
        test_sessions,
        settings,
        is_selected=False,
        user_id=user_id,
    )
    limited_settings = settings.model_copy(
        update={
            "max_wallets_per_user": 1,
            "wallet_create_rate_limit": 1,
            "max_wallet_creations_per_day": 10,
        }
    )
    monkeypatch.setattr(
        wallet_service_module,
        "generate_tron_keypair",
        _new_test_keypair,
    )
    async with test_sessions() as session:
        service = WalletService(
            session,
            limited_settings,
            AdapterRegistry(limited_settings),
        )
        await service.provision_tron_address(first_wallet_id, user_id)
    async with test_sessions() as session:
        service = WalletService(
            session,
            limited_settings,
            AdapterRegistry(limited_settings),
        )
        with pytest.raises(ValueError, match="rate limit"):
            await service.provision_tron_address(second_wallet_id, user_id)

    async with test_sessions() as session:
        count = await session.scalar(
            select(func.count()).select_from(Wallet).where(Wallet.user_id == user_id)
        )
        assert count == 2


@pytest.mark.asyncio
async def test_unauthed_route_does_not_provision(
    test_sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, wallet_id = await _create_wallet(test_sessions, settings)
    api = FastAPI()
    api.include_router(wallet_routes.router)

    async def get_test_session() -> AsyncIterator[AsyncSession]:
        async with test_sessions() as session:
            yield session

    api.dependency_overrides[get_session] = get_test_session
    api.dependency_overrides[settings_dep] = lambda: settings
    monkeypatch.setattr(
        wallet_service_module,
        "generate_tron_keypair",
        lambda: (TEST_PRIVATE_KEY, TEST_TRON_ADDRESS),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://test",
    ) as client:
        response = await client.post(f"/wallets/{wallet_id}/provision/tron")
    assert response.status_code == 401
    async with test_sessions() as session:
        wallet = await session.get(Wallet, wallet_id)
        assert wallet is not None
        assert wallet.encrypted_tron_key is None


@pytest.mark.asyncio
async def test_watch_only_wallet_database_constraint_rejects_tron_key(
    test_sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    _, _, wallet_id = await _create_wallet(
        test_sessions,
        settings,
        mode=WalletMode.WATCH_ONLY,
    )
    async with test_sessions() as session:
        wallet = await session.get(Wallet, wallet_id)
        assert wallet is not None
        wallet.encrypted_tron_key = "test-only-ciphertext"
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()
