from __future__ import annotations

import asyncio
import os
import time
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.routes import miniapp
from app.blockchain.adapters.base import BroadcastResult, FeeEstimate
from app.core.config import get_settings
from app.database.enums import AssetKind, UserStatus, WalletMode
from app.database.models import (
    LedgerEntry,
    MiniAppOperation,
    SupportedNetwork,
    SupportedToken,
    TelegramUserAccess,
    User,
    Wallet,
    WalletAddress,
)
from app.services.balance_service import BalanceService
from app.services.limits_service import LimitsService
from app.services.miniapp_operation_service import MiniAppOperationService
from app.services.wallet_service import WalletService

pytestmark = pytest.mark.usefixtures("allow_financial_execution")

TEST_NETWORK_KEY = "stage21-miniapp"
TEST_SYMBOL = "TST"


class DeterministicAdapter:
    def __init__(self) -> None:
        self.send_calls = 0
        self.outcome = "success"
        self.hash_namespace = time.time_ns()

    def validate_address(self, address: str) -> str:
        return address.lower()

    async def get_balance(self, _address: str) -> Decimal:
        assert _address
        return Decimal("100")

    async def estimate_fee(self, **_: Any) -> FeeEstimate:
        return FeeEstimate(
            gas_limit=21_000,
            max_fee_per_gas_wei=1,
            max_priority_fee_per_gas_wei=1,
            estimated_fee_native=Decimal("0.01"),
            native_symbol=TEST_SYMBOL,
        )

    async def send_transaction(self, *, on_signed=None, **_: Any) -> BroadcastResult:
        self.send_calls += 1
        tx_hash = f"0x{self.hash_namespace:016x}{self.send_calls:08x}"
        if on_signed is not None:
            await on_signed(tx_hash)
        await asyncio.sleep(0.02)
        if self.outcome == "uncertain":
            raise TimeoutError("deterministic broadcast timeout")
        return BroadcastResult(tx_hash=tx_hash)


@pytest.fixture
async def test_sessions(monkeypatch: pytest.MonkeyPatch):
    database_url = os.environ.get("STAGE21_TEST_DATABASE_URL")
    if not database_url:
        pytest.fail("STAGE21_TEST_DATABASE_URL must point to an isolated PostgreSQL test database")
    parsed = make_url(database_url)
    if (
        parsed.drivername != "postgresql+asyncpg"
        or parsed.host not in {"127.0.0.1", "localhost"}
        or not parsed.database
        or not parsed.database.startswith("stage21_test_")
    ):
        pytest.fail("Refusing to use a non-local or non-stage21_test PostgreSQL database")

    engine = create_async_engine(database_url, poolclass=NullPool)
    async with engine.connect() as connection:
        version = await connection.scalar(text("SELECT version_num FROM alembic_version"))
        if version not in {
            "0045_telegram_user_access",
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
                "Expected migration 0045_telegram_user_access, "
                "0046_saved_recipients, 0051_schema_drift_alignment, or "
                "0052_fee_payout_policy_alignment, or "
                "0053_scoped_wallet_creation, 0054_hash_check_passwords, or "
                "0055_bind_quote_wallet, 0056_testnet_deposit_ledger, or "
                "0059_wallet_scan_bootstrap, "
                f"found {version!r}"
            )

    sessions = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    monkeypatch.setattr(miniapp, "SessionLocal", sessions)
    yield sessions
    await engine.dispose()


@pytest.fixture
def api() -> FastAPI:
    app = FastAPI()
    app.include_router(miniapp.router)
    return app


@pytest.fixture
def adapter() -> DeterministicAdapter:
    return DeterministicAdapter()


@pytest.fixture(autouse=True)
def route_dependencies(
    monkeypatch: pytest.MonkeyPatch,
    adapter: DeterministicAdapter,
) -> None:
    settings = get_settings().model_copy(
        update={
            "custodial_enabled": True,
            "network_mode": "testnet",
            "transfer_fee_usd": 0,
            "fee_collector_telegram_id": 0,
            "admin_ids": "",
        }
    )
    monkeypatch.setattr(miniapp, "get_settings", lambda: settings)
    monkeypatch.setattr(
        miniapp,
        "_validate_init_data",
        lambda value, _: {"id": int(value)},
    )

    class Registry:
        def __init__(self, _: Any) -> None:
            pass

        def get(self, *_: Any) -> DeterministicAdapter:
            return adapter

    class Prices:
        def __init__(self, *_: Any) -> None:
            pass

        async def get_usd_prices(self, _: list[str]) -> dict[str, Decimal]:
            return {}

        async def get_verified_usd_price(self, _: str) -> Decimal:
            return Decimal("1")

    monkeypatch.setattr(miniapp, "AdapterRegistry", Registry)
    monkeypatch.setattr(miniapp, "PriceService", Prices)

    async def get_redis() -> object:
        return object()

    async def get_balances(_: BalanceService, wallet: Wallet) -> list[SimpleNamespace]:
        assert wallet.id > 0
        return [
            SimpleNamespace(
                network_key=TEST_NETWORK_KEY,
                symbol=TEST_SYMBOL,
                network_name="Isolated test network",
                amount=Decimal("100"),
                usd=Decimal("100"),
            )
        ]

    async def get_accounting_balances(
        _: BalanceService,
        wallet_id: int,
        *,
        catalog: object = None,
    ) -> tuple[list[tuple[str, str, Decimal]], Decimal]:
        assert wallet_id > 0
        assert catalog is not None
        return [], Decimal("0")

    async def no_withdrawal_limit(
        _: LimitsService,
        **kwargs: Any,
    ) -> None:
        assert kwargs["user_id"] > 0
        return None

    monkeypatch.setattr(miniapp, "get_redis", get_redis)
    monkeypatch.setattr(BalanceService, "get_wallet_balances", get_balances)
    monkeypatch.setattr(
        BalanceService,
        "get_wallet_accounting_balances",
        get_accounting_balances,
    )
    monkeypatch.setattr(LimitsService, "assert_can_withdraw", no_withdrawal_limit)
    monkeypatch.setattr(WalletService, "unlock_private_key", lambda *_: "test-only-key")


async def seed_user(
    sessions: async_sessionmaker[AsyncSession],
    *,
    modes: tuple[WalletMode, ...] = (WalletMode.CUSTODIAL,),
    archived_indices: frozenset[int] = frozenset(),
    scoped: bool = False,
) -> dict[str, Any]:
    async with sessions() as session:
        network = await session.scalar(
            select(SupportedNetwork).where(SupportedNetwork.key == TEST_NETWORK_KEY)
        )
        if network is None:
            network = SupportedNetwork(
                key=TEST_NETWORK_KEY,
                name="Stage 2.1 isolated test network",
                network_family="evm",
                chain_id=982_101,
                is_testnet=True,
                native_symbol=TEST_SYMBOL,
                explorer_url="https://invalid.test",
                is_active=True,
                confirmations=1,
            )
            session.add(network)
            await session.flush()
        token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == TEST_SYMBOL,
            )
        )
        if token is None:
            token = SupportedToken(
                network_id=network.id,
                symbol=TEST_SYMBOL,
                name="Test Asset",
                kind=AssetKind.NATIVE,
                decimals=18,
                coingecko_id="test-asset",
                is_active=True,
            )
            session.add(token)

        telegram_id = int(time.time() * 1_000_000)
        user = User(
            telegram_id=telegram_id,
            username=f"stage21_{telegram_id}",
            status=UserStatus.ACTIVE,
        )
        session.add(user)
        await session.flush()
        session.add(
            TelegramUserAccess(
                telegram_id=telegram_id,
                username=user.username,
                language="en",
                status="approved",
            )
        )

        wallet_ids: list[int] = []
        for index, mode in enumerate(modes):
            archived = index in archived_indices
            wallet = Wallet(
                user_id=user.id,
                network_id=network.id if scoped else None,
                asset_token_id=token.id if scoped else None,
                mode=mode,
                encrypted_private_key="test-ciphertext" if mode == WalletMode.CUSTODIAL else None,
                label=f"test-wallet-{index}",
                status="archived" if archived else "active",
                wallet_type="watch_only" if mode == WalletMode.WATCH_ONLY else "custodial",
                is_selected=index == 0 and not archived,
                is_active=not archived,
            )
            session.add(wallet)
            await session.flush()
            wallet_ids.append(wallet.id)
            session.add(
                WalletAddress(
                    wallet_id=wallet.id,
                    network_id=network.id,
                    address=f"0x{wallet.id:040x}",
                    last_scanned_block=0,
                )
            )
        await session.commit()
        return {
            "id": user.id,
            "telegram_id": user.telegram_id,
            "username": user.username,
            "wallet_ids": wallet_ids,
            "network_id": network.id,
        }


def headers(user: dict[str, Any]) -> dict[str, str]:
    return {"X-Telegram-Init-Data": str(user["telegram_id"])}


def transfer_body(
    user: dict[str, Any],
    *,
    key: str,
    amount: str = "1",
    username: str | None = None,
    wallet_id: int | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "wallet_id": wallet_id or user["wallet_ids"][0],
        "amount": amount,
        "symbol": TEST_SYMBOL,
        "network_key": TEST_NETWORK_KEY,
        "idempotency_key": key,
    }
    if username is None:
        body["to_address"] = "0x" + "2" * 40
    else:
        body["username"] = username
    return body


@pytest.mark.asyncio
async def test_route_requires_wallet_id_and_nonempty_idempotency_key(
    api: FastAPI,
    test_sessions: async_sessionmaker[AsyncSession],
) -> None:
    user = await seed_user(test_sessions)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://test",
    ) as client:
        missing_wallet = transfer_body(user, key="missing-wallet")
        missing_wallet.pop("wallet_id")
        response = await client.post(
            "/miniapp/api/transfer",
            headers=headers(user),
            json=missing_wallet,
        )
        assert response.status_code == 422

        missing_key = transfer_body(user, key="missing-key")
        missing_key.pop("idempotency_key")
        response = await client.post(
            "/miniapp/api/transfer",
            headers=headers(user),
            json=missing_key,
        )
        assert response.status_code == 422

        empty_key = transfer_body(user, key=" ")
        response = await client.post(
            "/miniapp/api/transfer",
            headers=headers(user),
            json=empty_key,
        )
        assert response.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "archived", "expected_status"),
    [
        (WalletMode.CUSTODIAL, True, 403),
        (WalletMode.WATCH_ONLY, False, 403),
    ],
)
async def test_route_rejects_archived_and_watch_only_wallets(
    mode: WalletMode,
    archived: bool,
    expected_status: int,
    api: FastAPI,
    test_sessions: async_sessionmaker[AsyncSession],
) -> None:
    user = await seed_user(
        test_sessions,
        modes=(mode,),
        archived_indices=frozenset({0}) if archived else frozenset(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://test",
    ) as client:
        response = await client.post(
            "/miniapp/api/transfer",
            headers=headers(user),
            json=transfer_body(user, key=f"ineligible-{user['id']}"),
        )
    assert response.status_code == expected_status


@pytest.mark.asyncio
async def test_route_rejects_wallet_owned_by_another_user(
    api: FastAPI,
    test_sessions: async_sessionmaker[AsyncSession],
) -> None:
    sender = await seed_user(test_sessions)
    other = await seed_user(test_sessions)
    body = transfer_body(
        sender,
        key=f"unauthorized-{sender['id']}",
        wallet_id=other["wallet_ids"][0],
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://test",
    ) as client:
        response = await client.post(
            "/miniapp/api/transfer",
            headers=headers(sender),
            json=body,
        )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_legacy_internal_transfer_route_requires_quote_confirmation(
    api: FastAPI,
    test_sessions: async_sessionmaker[AsyncSession],
) -> None:
    sender = await seed_user(test_sessions)
    recipient = await seed_user(test_sessions)
    key = f"same-request-{sender['id']}"
    body = transfer_body(sender, key=key, username=recipient["username"])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://test",
    ) as client:
        first = await client.post(
            "/miniapp/api/transfer",
            headers=headers(sender),
            json=body,
        )
        replay = await client.post(
            "/miniapp/api/transfer",
            headers=headers(sender),
            json=body,
        )
        modified = await client.post(
            "/miniapp/api/transfer",
            headers=headers(sender),
            json={**body, "amount": "2"},
        )

    assert first.status_code == replay.status_code == modified.status_code == 409
    async with test_sessions() as session:
        operation = await session.scalar(
            select(MiniAppOperation).where(MiniAppOperation.idempotency_key == key)
        )
        entries = await session.scalar(
            select(func.count())
            .select_from(LedgerEntry)
            .where(LedgerEntry.user_id == sender["id"])
        )
    assert operation is None
    assert entries == 0


@pytest.mark.asyncio
async def test_idempotency_key_cannot_be_reused_by_another_user(
    api: FastAPI,
    test_sessions: async_sessionmaker[AsyncSession],
) -> None:
    first_user = await seed_user(test_sessions)
    second_user = await seed_user(test_sessions)
    recipient = await seed_user(test_sessions)
    key = f"cross-user-{first_user['id']}"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://test",
    ) as client:
        first = await client.post(
            "/miniapp/api/transfer",
            headers=headers(first_user),
            json=transfer_body(first_user, key=key, username=recipient["username"]),
        )
        second = await client.post(
            "/miniapp/api/transfer",
            headers=headers(second_user),
            json=transfer_body(second_user, key=key, username=recipient["username"]),
        )
    assert first.status_code == 409
    assert second.status_code == 409
    async with test_sessions() as session:
        operations = await session.scalar(
            select(func.count())
            .select_from(MiniAppOperation)
            .where(MiniAppOperation.idempotency_key == key)
        )
    assert operations == 0


@pytest.mark.asyncio
async def test_retry_uses_explicit_wallet_after_selection_changes(
    api: FastAPI,
    test_sessions: async_sessionmaker[AsyncSession],
) -> None:
    sender = await seed_user(
        test_sessions,
        modes=(WalletMode.CUSTODIAL, WalletMode.CUSTODIAL),
    )
    recipient = await seed_user(test_sessions)
    wallet_a, wallet_b = sender["wallet_ids"]
    key = f"wallet-selection-{sender['id']}"
    body = transfer_body(
        sender,
        key=key,
        username=recipient["username"],
        wallet_id=wallet_a,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://test",
    ) as client:
        first = await client.post(
            "/miniapp/api/transfer",
            headers=headers(sender),
            json=body,
        )

    async with test_sessions() as session:
        await session.execute(
            text(
                "UPDATE wallets SET is_selected = CASE WHEN id = :wallet_b "
                "THEN true ELSE false END WHERE user_id = :user_id"
            ),
            {"wallet_b": wallet_b, "user_id": sender["id"]},
        )
        await session.commit()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://test",
    ) as restarted_client:
        retry = await restarted_client.post(
            "/miniapp/api/transfer",
            headers=headers(sender),
            json=body,
        )

    assert first.status_code == retry.status_code == 409
    async with test_sessions() as session:
        operation = await session.scalar(
            select(MiniAppOperation).where(MiniAppOperation.idempotency_key == key)
        )
        assert operation is None


@pytest.mark.asyncio
async def test_unreviewed_miniapp_withdrawal_is_rejected_without_broadcast(
    api: FastAPI,
    adapter: DeterministicAdapter,
    test_sessions: async_sessionmaker[AsyncSession],
) -> None:
    sender = await seed_user(test_sessions)
    key = f"uncertain-{sender['id']}"
    body = transfer_body(sender, key=key)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://test",
    ) as client:
        first = await client.post(
            "/miniapp/api/transfer",
            headers=headers(sender),
            json=body,
        )
    assert first.status_code == 400
    assert first.json()["detail"] == "This non-USDT withdrawal requires a reviewed quote"
    assert adapter.send_calls == 0
    async with test_sessions() as session:
        operation_count = await session.scalar(
            select(func.count())
            .select_from(MiniAppOperation)
            .where(MiniAppOperation.idempotency_key == key)
        )
    assert operation_count == 0


@pytest.mark.asyncio
async def test_archived_wallet_cannot_retry_unreviewed_miniapp_withdrawal(
    api: FastAPI,
    adapter: DeterministicAdapter,
    test_sessions: async_sessionmaker[AsyncSession],
) -> None:
    sender = await seed_user(
        test_sessions,
        modes=(WalletMode.CUSTODIAL, WalletMode.CUSTODIAL),
    )
    wallet_a, wallet_b = sender["wallet_ids"]
    body = transfer_body(
        sender,
        key=f"archive-after-quote-{sender['id']}",
        wallet_id=wallet_a,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://test",
    ) as client:
        first = await client.post(
            "/miniapp/api/transfer",
            headers=headers(sender),
            json=body,
        )
    assert first.status_code == 400
    assert first.json()["detail"] == "This non-USDT withdrawal requires a reviewed quote"

    async with test_sessions() as session:
        await session.execute(
            text(
                "UPDATE wallets SET is_selected = CASE WHEN id = :wallet_b "
                "THEN true ELSE false END, status = CASE WHEN id = :wallet_a "
                "THEN 'archived' ELSE status END, is_active = CASE WHEN id = :wallet_a "
                "THEN false ELSE is_active END WHERE user_id = :user_id"
            ),
            {
                "wallet_a": wallet_a,
                "wallet_b": wallet_b,
                "user_id": sender["id"],
            },
        )
        await session.commit()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://test",
    ) as restarted_client:
        retry = await restarted_client.post(
            "/miniapp/api/transfer",
            headers=headers(sender),
            json=body,
        )
    assert retry.status_code == 403
    assert adapter.send_calls == 0
    async with test_sessions() as session:
        operation = await session.scalar(
            select(MiniAppOperation).where(
                MiniAppOperation.idempotency_key == body["idempotency_key"]
            )
        )
    assert operation is None


@pytest.mark.asyncio
async def test_new_idempotency_key_cannot_bypass_miniapp_review_gate(
    api: FastAPI,
    adapter: DeterministicAdapter,
    test_sessions: async_sessionmaker[AsyncSession],
) -> None:
    sender = await seed_user(test_sessions)
    adapter.outcome = "uncertain"
    original = transfer_body(
        sender,
        key=f"original-uncertain-{sender['id']}",
    )
    retry_with_new_key = {
        **original,
        "idempotency_key": f"new-key-{sender['id']}",
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://test",
    ) as client:
        first = await client.post(
            "/miniapp/api/transfer",
            headers=headers(sender),
            json=original,
        )
        retry = await client.post(
            "/miniapp/api/transfer",
            headers=headers(sender),
            json=retry_with_new_key,
        )
    assert first.status_code == retry.status_code == 400
    assert first.json()["detail"] == retry.json()["detail"]
    assert first.json()["detail"] == "This non-USDT withdrawal requires a reviewed quote"
    assert adapter.send_calls == 0


@pytest.mark.asyncio
async def test_concurrent_unreviewed_miniapp_withdrawals_do_not_broadcast(
    api: FastAPI,
    adapter: DeterministicAdapter,
    test_sessions: async_sessionmaker[AsyncSession],
) -> None:
    sender = await seed_user(test_sessions)
    key = f"concurrent-{sender['id']}"
    body = transfer_body(sender, key=key)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://test",
    ) as client:
        first, second = await asyncio.gather(
            client.post(
                "/miniapp/api/transfer",
                headers=headers(sender),
                json=body,
            ),
            client.post(
                "/miniapp/api/transfer",
                headers=headers(sender),
                json=body,
            ),
        )
    assert first.status_code == second.status_code == 400
    assert first.json()["detail"] == second.json()["detail"]
    assert first.json()["detail"] == "This non-USDT withdrawal requires a reviewed quote"
    assert adapter.send_calls == 0
    async with test_sessions() as session:
        operations = list(
            await session.scalars(
                select(MiniAppOperation).where(
                    MiniAppOperation.idempotency_key == key
                )
            )
        )
    assert len(operations) == 0


@pytest.mark.asyncio
async def test_get_wallet_route_returns_wallet_id_without_undefined_body(
    api: FastAPI,
    test_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await seed_user(test_sessions)
    async with test_sessions() as session:
        wallet = await session.get(Wallet, user["wallet_ids"][0])
    assert wallet is not None
    monkeypatch.setattr(
        WalletService,
        "get_selected_wallet",
        lambda *_: asyncio.sleep(0, result=wallet),
    )
    from app.services.prefs_service import PrefsService

    monkeypatch.setattr(PrefsService, "set_flag", lambda *_: asyncio.sleep(0))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://test",
    ) as client:
        response = await client.get(
            "/miniapp/api/wallet",
            headers=headers(user),
        )
    assert response.status_code == 200
    assert response.json()["wallet_id"] == user["wallet_ids"][0]


@pytest.mark.asyncio
async def test_get_wallet_without_existing_wallet_does_not_create_one(
    api: FastAPI,
    test_sessions: async_sessionmaker[AsyncSession],
) -> None:
    user = await seed_user(test_sessions, modes=())
    async with test_sessions() as session:
        before = await session.scalar(
            select(func.count()).select_from(Wallet).where(Wallet.user_id == user["id"])
        )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://test",
    ) as client:
        response = await client.get(
            "/miniapp/api/wallet",
            headers=headers(user),
        )

    async with test_sessions() as session:
        after = await session.scalar(
            select(func.count()).select_from(Wallet).where(Wallet.user_id == user["id"])
        )

    assert response.status_code == 200
    assert response.json()["wallet_id"] is None
    assert response.json()["asset_networks"] == {}
    assert before == after == 0


@pytest.mark.asyncio
async def test_miniapp_keeps_scoped_wallet_addresses_on_their_network(
    api: FastAPI,
    test_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await seed_user(test_sessions, scoped=True)
    from app.services.prefs_service import PrefsService

    monkeypatch.setattr(PrefsService, "set_flag", lambda *_: asyncio.sleep(0))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://test",
    ) as client:
        response = await client.get(
            "/miniapp/api/wallet",
            headers=headers(user),
        )

    assert response.status_code == 200
    data = response.json()
    assert data["wallet_id"] == user["wallet_ids"][0]
    assert list(data["addresses"]) == [TEST_NETWORK_KEY]
    assert list(data["asset_networks"]) == [TEST_SYMBOL]
    assert data["asset_networks"][TEST_SYMBOL] == [
        {"network_key": TEST_NETWORK_KEY, "network": "Stage 2.1 isolated test network"}
    ]


@pytest.mark.asyncio
async def test_miniapp_check_requires_explicit_wallet_id(
    api: FastAPI,
    test_sessions: async_sessionmaker[AsyncSession],
) -> None:
    user = await seed_user(test_sessions, modes=())
    async with test_sessions() as client_session:
        before = await client_session.scalar(
            select(func.count()).select_from(Wallet).where(Wallet.user_id == user["id"])
        )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://test",
    ) as client:
        response = await client.post(
            "/miniapp/api/checks",
            headers=headers(user),
            json={"amount": "1", "symbol": TEST_SYMBOL, "network_key": TEST_NETWORK_KEY},
        )

    async with test_sessions() as client_session:
        after = await client_session.scalar(
            select(func.count()).select_from(Wallet).where(Wallet.user_id == user["id"])
        )

    assert response.status_code == 422
    assert response.json()["detail"] == "wallet_id is required"
    assert before == after == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", ["not-a-number", "NaN", "Infinity"])
async def test_miniapp_check_rejects_malformed_or_non_finite_amounts(
    api: FastAPI,
    test_sessions: async_sessionmaker[AsyncSession],
    amount: str,
) -> None:
    user = await seed_user(test_sessions, modes=())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://test",
    ) as client:
        response = await client.post(
            "/miniapp/api/checks",
            headers=headers(user),
            json={"amount": amount},
        )

    assert response.status_code == 422
    assert response.json()["detail"] == "amount must be a positive decimal"


@pytest.mark.asyncio
async def test_operation_service_serializes_same_key_on_postgresql(
    test_sessions: async_sessionmaker[AsyncSession],
) -> None:
    user = await seed_user(test_sessions)
    key = f"parallel-reserve-{user['id']}"
    fingerprint = MiniAppOperationService.fingerprint(
        user_id=user["id"],
        wallet_id=user["wallet_ids"][0],
        operation_type="withdrawal",
        network_id=user["network_id"],
        token_id=1,
        symbol=TEST_SYMBOL,
        recipient="address:0x2222222222222222222222222222222222222222",
        amount="1",
    )

    async def reserve() -> int:
        async with test_sessions() as session:
            operation, _ = await MiniAppOperationService(session).reserve(
                idempotency_key=key,
                user_id=user["id"],
                wallet_id=user["wallet_ids"][0],
                operation_type="withdrawal",
                request_fingerprint=fingerprint,
            )
            return operation.id

    operation_ids = await asyncio.gather(*(reserve() for _ in range(10)))
    assert len(set(operation_ids)) == 1
    async with test_sessions() as session:
        count = await session.scalar(
            select(MiniAppOperation.id).where(
                MiniAppOperation.idempotency_key == key
            )
        )
    assert count == operation_ids[0]


@pytest.mark.asyncio
async def test_postgresql_unique_constraint_rejects_duplicate_idempotency_key(
    test_sessions: async_sessionmaker[AsyncSession],
) -> None:
    user = await seed_user(test_sessions)
    key = f"unique-constraint-{user['id']}"
    fingerprint = "a" * 64
    async with test_sessions() as session:
        session.add(
            MiniAppOperation(
                idempotency_key=key,
                request_fingerprint=fingerprint,
                operation_type="withdrawal",
                status="pending",
                user_id=user["id"],
                wallet_id=user["wallet_ids"][0],
            )
        )
        await session.commit()

        session.add(
            MiniAppOperation(
                idempotency_key=key,
                request_fingerprint=fingerprint,
                operation_type="withdrawal",
                status="pending",
                user_id=user["id"],
                wallet_id=user["wallet_ids"][0],
            )
        )
        with pytest.raises(IntegrityError) as error:
            await session.flush()
        await session.rollback()
    assert "uq_miniapp_operation_idempotency_key" in str(error.value)
