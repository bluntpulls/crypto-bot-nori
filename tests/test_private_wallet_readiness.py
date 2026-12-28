from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.api.routes.wallets import webhook_placeholder
from app.bot.keyboards.menus import main_menu_kb, settings_kb
from app.core.config import Settings
from app.core.logging import _scrub
from app.core.security import KeyVault, generate_encryption_key
from app.services.check_password import hash_check_password, verify_check_password
from app.services.wallet_service import WalletService
from app.services.withdrawal_pin_service import WithdrawalPinError, WithdrawalPinService


def _settings(**updates) -> Settings:
    values = {
        "_env_file": None,
        "TELEGRAM_BOT_TOKEN": "123456789:readiness-test",
        "NETWORK_MODE": "testnet",
        "CUSTODIAL_ENABLED": "true",
        "ENCRYPTION_KEY": generate_encryption_key(),
    }
    values.update(updates)
    return Settings(**values)


def test_main_menu_matches_private_wallet_sections() -> None:
    callbacks = {
        button.callback_data
        for row in main_menu_kb(_settings()).inline_keyboard
        for button in row
        if button.callback_data
    }
    assert callbacks == {
        "menu:wallets",
        "menu:balances",
        "menu:receive",
        "menu:send",
        "menu:history",
        "menu:checks",
        "menu:cabinet",
        "menu:settings",
        "menu:help",
    }
    settings_callbacks = {
        button.callback_data
        for row in settings_kb(_settings()).inline_keyboard
        for button in row
        if button.callback_data
    }
    assert "menu:security" in settings_callbacks


def test_pin_is_exactly_four_digits() -> None:
    assert WithdrawalPinService.validate_pin("0421") == "0421"
    with pytest.raises(WithdrawalPinError):
        WithdrawalPinService.validate_pin("04210")
    with pytest.raises(WithdrawalPinError):
        WithdrawalPinService.validate_pin("12a4")


def test_plaintext_secrets_are_rejected_and_redacted() -> None:
    hashed = hash_check_password("1234")
    assert verify_check_password("1234", hashed)
    assert not verify_check_password("1234", "1234")
    scrubbed = _scrub(None, "info", {"pin": "1234", "event": "pin=1234"})
    assert scrubbed["pin"] == "***REDACTED***"
    assert "1234" not in scrubbed["event"]


def test_key_vault_supports_previous_encryption_key() -> None:
    previous = generate_encryption_key()
    current = generate_encryption_key()
    old_vault = KeyVault(SimpleNamespace(encryption_key=previous, encryption_key_previous=""))
    token = old_vault.encrypt("wallet-secret")
    rotated = KeyVault(
        SimpleNamespace(encryption_key=current, encryption_key_previous=previous)
    )
    assert rotated.decrypt(token) == "wallet-secret"
    assert rotated.encrypt("wallet-secret") != token


@pytest.mark.asyncio
async def test_webhook_ingress_is_disabled() -> None:
    with pytest.raises(HTTPException) as exc:
        await webhook_placeholder("ethereum")
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_unarchive_restores_wallet_without_dropping_keys() -> None:
    wallet = SimpleNamespace(
        id=7,
        status="archived",
        is_active=False,
        is_selected=False,
        encrypted_private_key="cipher",
    )
    session = MagicMock()
    session.execute = AsyncMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    service = WalletService.__new__(WalletService)
    service.session = session
    service.settings = SimpleNamespace(max_wallets_per_user=20)
    service.wallets = SimpleNamespace(
        get_owned=AsyncMock(return_value=wallet),
        count_active_for_user=AsyncMock(return_value=1),
    )
    service.audit = SimpleNamespace(add=AsyncMock())

    restored = await WalletService.unarchive_wallet(service, 7, 11)

    assert restored.status == "active"
    assert restored.is_active is True
    assert restored.encrypted_private_key == "cipher"
    service.audit.add.assert_awaited()
