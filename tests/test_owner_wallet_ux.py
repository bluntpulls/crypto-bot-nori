from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.bot.handlers import menu
from app.bot.keyboards.menus import (
    assets_pick_kb,
    check_assets_kb,
    collect_check_assets,
    networks_for_asset_kb,
    networks_with_symbol,
    sort_networks_for_symbol,
    transfer_networks_with_symbol,
)
from app.bot.ui.registry import network_display_name, network_emoji_key
from app.core.config import Settings
from app.database.enums import AssetKind, UserStatus
from app.database.models import User, Wallet
from app.services.wallet_service import WalletService


def _settings(**updates: object) -> Settings:
    values: dict[str, object] = {
        "TELEGRAM_BOT_TOKEN": "123456789:test",
        "NETWORK_MODE": "mainnet",
        "MAINNET_BROADCAST_ENABLED": True,
    }
    values.update(updates)
    return Settings(_env_file=None, **values)


def _token(symbol: str, *, contract: str | None, kind: AssetKind) -> SimpleNamespace:
    return SimpleNamespace(
        symbol=symbol,
        kind=kind,
        contract_address=contract,
        is_active=True,
        decimals=6,
    )


def _network(key: str, name: str, family: str, tokens: list) -> SimpleNamespace:
    return SimpleNamespace(
        key=key,
        name=name,
        network_family=family,
        is_testnet=False,
        tokens=tokens,
    )


def _mainnet_usdt_networks() -> list[SimpleNamespace]:
    usdt = AssetKind.ERC20
    return [
        _network(
            "tron_mainnet",
            "TRON",
            "tron",
            [_token("USDT", contract="TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t", kind=AssetKind.TRC20)],
        ),
        _network(
            "ethereum_mainnet",
            "Ethereum",
            "evm",
            [_token("USDT", contract="0xdac17f958d2ee523a2206206994597c13d831ec7", kind=usdt)],
        ),
        _network(
            "arbitrum_mainnet",
            "Arbitrum One",
            "evm",
            [_token("USDT", contract="0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9", kind=usdt)],
        ),
        _network(
            "bsc_mainnet",
            "BNB Smart Chain",
            "evm",
            [_token("USDT", contract="0x55d398326f99059fF775485246999027B3197955", kind=usdt)],
        ),
        _network(
            "polygon_mainnet",
            "Polygon PoS",
            "evm",
            [_token("USDT", contract="0xc2132D05D31c914a87C6611C10748AEb04B58e8F", kind=usdt)],
        ),
        _network(
            "solana_mainnet",
            "Solana",
            "solana",
            [
                _token(
                    "USDT",
                    contract="Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",
                    kind=AssetKind.SPL,
                )
            ],
        ),
        _network(
            "ethereum",
            "Ethereum Sepolia",
            "evm",
            [_token("USDT", contract="0x" + "1" * 40, kind=usdt)],
        ),
    ]


def test_usdt_network_pickers_include_all_supported_mainnet_routes() -> None:
    networks = _mainnet_usdt_networks()[:6]
    matched = networks_with_symbol(networks, "USDT")
    keys = [network.key for network in matched]

    assert keys[:6] == [
        "tron_mainnet",
        "ethereum_mainnet",
        "arbitrum_mainnet",
        "bsc_mainnet",
        "polygon_mainnet",
        "solana_mainnet",
    ]
    transfer_keys = [
        network.key for network in transfer_networks_with_symbol(networks, "USDT")
    ]
    assert "tron_mainnet" in transfer_keys
    assert "ethereum_mainnet" in transfer_keys
    assert "solana_mainnet" in transfer_keys

    settings = _settings()
    receive = networks_for_asset_kb(settings, matched[:6], "receive", "USDT")
    send = networks_for_asset_kb(settings, matched[:6], "send", "USDT")
    checks = networks_for_asset_kb(settings, matched[:6], "check", "USDT")
    for keyboard, prefix in ((receive, "receive"), (send, "send"), (checks, "check")):
        callbacks = [
            button.callback_data
            for row in keyboard.inline_keyboard
            for button in row
            if button.callback_data
        ]
        labels = " ".join(
            button.text for row in keyboard.inline_keyboard for button in row
        )
        for key in keys[:6]:
            assert f"{prefix}:asset:{key}:USDT" in callbacks
        assert "тестовая среда" not in labels.casefold()
        assert "Sepolia" not in labels
        assert "Shasta" not in labels


def test_check_asset_picker_opens_network_selection_for_usdt() -> None:
    settings = _settings()
    pairs = collect_check_assets(_mainnet_usdt_networks()[:6])
    keyboard = check_assets_kb(settings, pairs)
    callbacks = [
        button.callback_data
        for row in keyboard.inline_keyboard
        for button in row
        if button.callback_data
    ]
    assert "check:sym:USDT" in callbacks
    assert not any(item and item.startswith("check:pick:") for item in callbacks)


def test_mainnet_network_labels_and_emojis_cover_customer_keys() -> None:
    assert network_display_name("tron_mainnet", "TRON", is_testnet=False) == "TRON"
    assert network_display_name("ethereum_mainnet", "Ethereum", is_testnet=False) == "Ethereum"
    assert network_emoji_key("ethereum_mainnet") == "net_ethereum"
    assert network_emoji_key("bsc_mainnet") == "net_bsc"
    assert network_emoji_key("solana_mainnet") == "net_solana"
    assert network_emoji_key("tron_mainnet") == "tron"
    ordered = sort_networks_for_symbol(_mainnet_usdt_networks()[:6], "USDT")
    assert [network.key for network in ordered][0] == "tron_mainnet"


def test_receive_and_send_asset_menus_have_no_dead_tron_preview() -> None:
    settings = _settings()
    for prefix in ("receive", "send"):
        keyboard = assets_pick_kb(settings, ["USDT", "TRX"], prefix)
        callbacks = [
            button.callback_data
            for row in keyboard.inline_keyboard
            for button in row
            if button.callback_data
        ]
        labels = " ".join(
            button.text for row in keyboard.inline_keyboard for button in row
        )
        assert f"{prefix}:sym:USDT" in callbacks
        assert f"{prefix}:tron:preview" not in callbacks
        assert "пока недоступен" not in labels.casefold()


def test_wallet_menu_keeps_import_and_hides_archive() -> None:
    settings = _settings()
    wallets = [
        SimpleNamespace(id=1, label="TRON A", is_selected=True, status="active"),
        SimpleNamespace(id=2, label="TRON B", is_selected=False, status="active"),
        SimpleNamespace(id=3, label="TRON C", is_selected=False, status="active"),
    ]
    keyboard = menu._wallets_keyboard(wallets, settings)
    callbacks = [
        button.callback_data
        for row in keyboard.inline_keyboard
        for button in row
        if button.callback_data
    ]
    labels = " ".join(
        button.text for row in keyboard.inline_keyboard for button in row
    )
    assert "wallet:select:1" in callbacks
    assert "wallet:select:2" in callbacks
    assert "wallet:select:3" in callbacks
    assert "wallet:import" in callbacks
    assert "wallet:create" in callbacks
    assert not any(item and "archive" in item for item in callbacks)
    assert "Архив" not in labels
    assert "Импорт" in labels


@pytest.mark.asyncio
async def test_three_tron_wallets_keep_unique_addresses_and_can_be_selected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import wallet_service as wallet_service_module

    network = SimpleNamespace(
        id=20,
        key="tron_mainnet",
        name="TRON",
        network_family="tron",
        chain_id=None,
        native_symbol="TRX",
        is_testnet=False,
        is_active=True,
        tokens=[
            SimpleNamespace(
                id=22,
                symbol="USDT",
                kind=AssetKind.TRC20,
                contract_address="TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t",
                decimals=6,
                is_active=True,
            )
        ],
    )
    adapter = MagicMock()
    adapter.get_balance = AsyncMock()
    adapter.get_token_balance = AsyncMock()
    adapters = MagicMock()
    adapters.get.return_value = adapter
    settings = SimpleNamespace(
        custodial_enabled=True,
        is_testnet=False,
        max_wallets_per_user=20,
        wallet_create_cooldown_seconds=0,
        wallet_create_rate_limit=5,
        max_wallet_creations_per_day=20,
        tron_mainnet_rpc_url="https://api.trongrid.io",
        tron_mainnet_secondary_rpc_url="https://tron-secondary.example",
        mainnet_broadcast_enabled=True,
        mainnet_rpc_urls_for=MagicMock(return_value=()),
    )
    keypairs = iter(
        [
            ("key-a", "T" + "A" * 33),
            ("key-b", "T" + "B" * 33),
            ("key-c", "T" + "C" * 33),
        ]
    )
    address_by_key = {
        "key-a": "T" + "A" * 33,
        "key-b": "T" + "B" * 33,
        "key-c": "T" + "C" * 33,
    }
    monkeypatch.setattr(
        wallet_service_module,
        "available_wallet_routes",
        lambda *_args, **_kwargs: [(network, network.tokens[0])],
    )
    monkeypatch.setattr(
        wallet_service_module,
        "generate_tron_keypair",
        lambda: next(keypairs),
    )
    monkeypatch.setattr(
        wallet_service_module,
        "tron_address_from_private_key",
        lambda private_key: address_by_key[private_key],
    )
    monkeypatch.setattr(
        wallet_service_module,
        "validate_tron_address",
        lambda address: address,
    )
    monkeypatch.setattr(
        wallet_service_module,
        "KeyVault",
        lambda _settings: SimpleNamespace(encrypt=lambda key: f"encrypted:{key}"),
    )

    user = User(
        id=7,
        telegram_id=1234,
        username="owner",
        language="ru",
        status=UserStatus.ACTIVE,
    )
    session = MagicMock()
    session.scalar = AsyncMock(return_value=user)
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    service = WalletService(session, settings, adapters)
    service.networks.list_active = AsyncMock(return_value=[network])
    wallets: list[Wallet] = []
    addresses = []
    idempotency: dict[str, Wallet] = {}
    service.wallets.get_by_idempotency = AsyncMock(
        side_effect=lambda key: idempotency.get(key)
    )
    service.wallets.count_active_for_user = AsyncMock(
        side_effect=lambda _user_id: len(wallets)
    )
    service.wallets.latest_created_at = AsyncMock(return_value=None)
    service.wallets.count_created_since = AsyncMock(return_value=0)
    service.wallets.list_for_user = AsyncMock(side_effect=lambda _user_id: wallets[:])

    async def create_wallet_record(wallet: Wallet) -> Wallet:
        wallet.id = len(wallets) + 1
        wallet.addresses = []
        wallets.append(wallet)
        if wallet.creation_idempotency_key:
            idempotency[wallet.creation_idempotency_key] = wallet
        return wallet

    async def add_address(address) -> None:
        addresses.append(address)
        wallets[address.wallet_id - 1].addresses.append(address)

    service.wallets.create = AsyncMock(side_effect=create_wallet_record)
    service.wallets.add_address = AsyncMock(side_effect=add_address)
    service.wallets.get_owned = AsyncMock(
        side_effect=lambda wallet_id, user_id: (
            wallets[wallet_id - 1]
            if 1 <= wallet_id <= len(wallets)
            and wallets[wallet_id - 1].user_id == user_id
            else None
        )
    )
    service.audit.add = AsyncMock()

    created = []
    for index, name in enumerate(("Касса", "Резерв", "Выплаты"), start=1):
        created.append(
            await service.create_wallet(
                user,
                name=name,
                idempotency_key=f"tron-wallet-{index}",
                network_key="tron_mainnet",
                asset_token_id=22,
                select_new=True,
            )
        )

    assert len(wallets) == 3
    assert len({wallet.addresses[0].address for wallet in created}) == 3
    assert len({wallet.encrypted_tron_key for wallet in created}) == 3
    assert all(wallet.network_id == 20 for wallet in created)
    assert all(wallet.asset_token_id == 22 for wallet in created)
    assert created[0].is_selected is False
    assert created[2].is_selected is True

    await service.select_wallet(created[0].id, user.id)
    assert created[0].is_selected is True
    assert created[1].is_selected is False
    assert created[2].is_selected is False
    await service.select_wallet(created[1].id, user.id)
    assert created[1].is_selected is True
    assert created[0].addresses[0].address != created[1].addresses[0].address
