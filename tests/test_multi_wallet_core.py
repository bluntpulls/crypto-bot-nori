from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.database.enums import UserStatus, WalletMode
from app.database.models import User, Wallet
from app.services.financial_ledger_service import FinancialLedgerService
from app.services.wallet_service import WalletService

ROOT = Path(__file__).resolve().parents[1]


def test_multi_wallet_migration_is_additive() -> None:
    migration = (
        ROOT / "alembic" / "versions" / "0005_multi_wallet_core.py"
    ).read_text(encoding="utf-8")
    upgrade = migration.split("def downgrade()", 1)[0]
    assert "add_column" in upgrade
    assert '"status"' in upgrade
    assert '"wallet_type"' in upgrade
    assert '"is_selected"' in upgrade
    assert '"creation_idempotency_key"' in upgrade
    assert "UPDATE wallets" in upgrade
    assert "uq_one_selected_wallet_per_user" in upgrade


def test_wallet_response_fields_do_not_include_key_material() -> None:
    source = (
        ROOT / "app" / "api" / "routes" / "wallets.py"
    ).read_text(encoding="utf-8")
    assert "encrypted_private_key" not in source
    assert "encrypted_solana_key" not in source
    assert "private_key" not in source


@pytest.mark.asyncio
async def test_duplicate_wallet_creation_returns_existing() -> None:
    session = MagicMock()
    session.execute = AsyncMock(return_value=None)
    session.scalar = AsyncMock()
    session.commit = AsyncMock()
    settings = MagicMock(
        custodial_enabled=True,
        max_wallets_per_user=20,
        wallet_create_cooldown_seconds=60,
        wallet_create_rate_limit=5,
        max_wallet_creations_per_day=20,
        is_testnet=True,
    )
    adapters = MagicMock()
    service = WalletService(session, settings, adapters)
    existing = Wallet(
        id=7,
        user_id=42,
        mode=WalletMode.CUSTODIAL,
        label="Existing",
        status="active",
        wallet_type="custodial",
        is_selected=True,
        is_active=True,
    )
    service.wallets.get_by_idempotency = AsyncMock(return_value=existing)
    user = User(
        id=42,
        telegram_id=123,
        username="alice",
        language="ru",
        status=UserStatus.ACTIVE,
    )
    session.scalar.return_value = user

    result = await service.create_wallet(
        user,
        name="Existing",
        idempotency_key="same-request",
    )
    assert result is existing


@pytest.mark.asyncio
async def test_wallet_creation_idempotency_rejects_a_different_name() -> None:
    session = MagicMock()
    session.scalar = AsyncMock()
    settings = MagicMock(custodial_enabled=True, is_testnet=True)
    service = WalletService(session, settings, MagicMock())
    existing = Wallet(
        id=7,
        user_id=42,
        mode=WalletMode.CUSTODIAL,
        label="Existing",
        status="active",
        wallet_type="custodial",
        is_selected=True,
        is_active=True,
    )
    service.wallets.get_by_idempotency = AsyncMock(return_value=existing)
    user = User(
        id=42,
        telegram_id=123,
        username="alice",
        language="ru",
        status=UserStatus.ACTIVE,
    )
    session.scalar.return_value = user

    with pytest.raises(ValueError, match="already used for another wallet"):
        await service.create_wallet(
            user,
            name="Different",
            idempotency_key="same-request",
        )


@pytest.mark.asyncio
async def test_wallet_creation_limit_is_enforced_before_generation() -> None:
    session = MagicMock()
    session.execute = AsyncMock(return_value=None)
    session.scalar = AsyncMock()
    session.commit = AsyncMock()
    settings = MagicMock(
        custodial_enabled=True,
        max_wallets_per_user=1,
        wallet_create_cooldown_seconds=60,
        wallet_create_rate_limit=5,
        max_wallet_creations_per_day=20,
    )
    service = WalletService(session, settings, MagicMock())
    service.wallets.get_by_idempotency = AsyncMock(return_value=None)
    service.wallets.count_active_for_user = AsyncMock(return_value=1)
    user = User(
        id=42,
        telegram_id=123,
        username="alice",
        language="ru",
        status=UserStatus.ACTIVE,
    )
    session.scalar.return_value = user

    with pytest.raises(ValueError, match="Maximum wallet count"):
        await service.create_wallet(user)


@pytest.mark.asyncio
async def test_wallet_creation_rejects_case_insensitive_duplicate_labels() -> None:
    session = MagicMock()
    session.execute = AsyncMock(return_value=None)
    session.scalar = AsyncMock()
    session.commit = AsyncMock()
    settings = MagicMock(
        custodial_enabled=True,
        max_wallets_per_user=20,
        wallet_create_cooldown_seconds=60,
        wallet_create_rate_limit=5,
        max_wallet_creations_per_day=20,
    )
    service = WalletService(session, settings, MagicMock())
    service.wallets.count_active_for_user = AsyncMock(return_value=1)
    service.wallets.latest_created_at = AsyncMock(return_value=None)
    service.wallets.count_created_since = AsyncMock(return_value=0)
    service.wallets.list_for_user = AsyncMock(
        return_value=[
            Wallet(
                id=7,
                user_id=42,
                mode=WalletMode.CUSTODIAL,
                label="Main",
                status="active",
                wallet_type="custodial",
                is_selected=True,
                is_active=True,
            )
        ]
    )
    user = User(
        id=42,
        telegram_id=123,
        username="alice",
        language="ru",
        status=UserStatus.ACTIVE,
    )
    session.scalar.return_value = user

    with pytest.raises(ValueError, match="already exists"):
        await service.create_wallet(user, name=" main ")

    service.wallets.list_for_user.assert_awaited_once_with(42)
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_wallet_rename_rejects_duplicate_label() -> None:
    session = MagicMock()
    session.execute = AsyncMock(return_value=None)
    session.commit = AsyncMock()
    service = WalletService(session, MagicMock(), MagicMock())
    target = MagicMock(id=7, label="Main")
    other = MagicMock(id=8, label="Savings")
    service.wallets.get_owned = AsyncMock(return_value=target)
    service.wallets.list_for_user = AsyncMock(return_value=[target, other])

    with pytest.raises(ValueError, match="already exists"):
        await service.rename_wallet(7, 42, "SAVINGS")

    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_wallet_creation_cooldown_is_enforced() -> None:
    session = MagicMock()
    session.execute = AsyncMock(return_value=None)
    session.scalar = AsyncMock()
    settings = MagicMock(
        custodial_enabled=True,
        max_wallets_per_user=20,
        wallet_create_cooldown_seconds=60,
        wallet_create_rate_limit=5,
        max_wallet_creations_per_day=20,
    )
    service = WalletService(session, settings, MagicMock())
    service.wallets.get_by_idempotency = AsyncMock(return_value=None)
    service.wallets.count_active_for_user = AsyncMock(return_value=1)
    service.wallets.latest_created_at = AsyncMock(
        return_value=datetime.now(timezone.utc) - timedelta(seconds=10)
    )
    user = User(
        id=42,
        telegram_id=123,
        username="alice",
        language="ru",
        status=UserStatus.ACTIVE,
    )
    session.scalar.return_value = user

    with pytest.raises(ValueError, match="cooldown"):
        await service.create_wallet(user)


@pytest.mark.asyncio
async def test_selecting_lower_id_wallet_clears_previous_selection_before_flush() -> None:
    session = MagicMock()
    session.execute = AsyncMock(return_value=None)
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    service = WalletService(session, MagicMock(), MagicMock())
    target = MagicMock(
        id=2,
        user_id=42,
        status="active",
        is_active=True,
        is_selected=False,
    )
    previous = MagicMock(id=9, is_selected=True)
    rows = [target, previous]
    service.wallets.get_owned = AsyncMock(return_value=target)
    service.wallets.list_for_user = AsyncMock(return_value=rows)

    async def verify_deselected_before_flush() -> None:
        assert not any(row.is_selected for row in rows)

    session.flush.side_effect = verify_deselected_before_flush

    result = await service.select_wallet(2, 42)

    assert result is target
    session.flush.assert_awaited_once()
    assert target.is_selected is True
    assert previous.is_selected is False


@pytest.mark.asyncio
async def test_archiving_selected_wallet_flushes_before_selecting_replacement() -> None:
    session = MagicMock()
    session.execute = AsyncMock(return_value=None)
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    service = WalletService(session, MagicMock(), MagicMock())
    archived = MagicMock(
        id=9,
        user_id=42,
        status="active",
        is_active=True,
        is_selected=True,
    )
    replacement = MagicMock(id=2, is_selected=False)
    service.wallets.get_owned = AsyncMock(return_value=archived)
    service.wallets.list_for_user = AsyncMock(return_value=[replacement])

    async def verify_archived_before_flush() -> None:
        assert archived.status == "archived"
        assert archived.is_active is False
        assert archived.is_selected is False
        assert replacement.is_selected is False

    session.flush.side_effect = verify_archived_before_flush

    result = await service.archive_wallet(9, 42)

    assert result is archived
    session.flush.assert_awaited_once()
    assert replacement.is_selected is True


@pytest.mark.asyncio
async def test_wallet_balances_can_be_loaded_for_multiple_wallets() -> None:
    session = MagicMock()
    session.execute = AsyncMock(
        return_value=[
            (7, "tron_mainnet", "USDT", "12.5"),
            (7, "tron_mainnet", "TRX", "3"),
            (9, "tron_mainnet", "USDT", "8"),
        ]
    )
    service = FinancialLedgerService(session)

    balances = await service.wallet_account_balances_for_wallets({7, 9})

    assert balances == {
        7: [
            ("tron_mainnet", "USDT", Decimal("12.5")),
            ("tron_mainnet", "TRX", Decimal("3")),
        ],
        9: [("tron_mainnet", "USDT", Decimal("8"))],
    }
    session.execute.assert_awaited_once()
