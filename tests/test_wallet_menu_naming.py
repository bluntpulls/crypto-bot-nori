from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.bot.handlers import menu, send
from app.bot.keyboards.menus import (
    assets_pick_kb,
    receive_actions_kb,
    receive_wallet_picker_kb,
    send_wallet_picker_kb,
)
from app.bot.ui.texts import addresses_text, format_code_lines, receive_card
from app.core.config import Settings
from app.database.enums import AssetKind


def test_wallet_labels_are_visible_and_html_escaped_in_wallet_screens() -> None:
    settings = Settings(TELEGRAM_BOT_TOKEN="123456789:test")

    receive = receive_card(
        settings,
        network_key="tron_shasta",
        network_name="TRON Shasta",
        symbol="USDT",
        address="TExampleAddress",
        wallet_name="<b>Main</b>",
        balance_text="0.000000 USDT",
        deposit_history_text="Пока нет зачислений.",
    )
    addresses = addresses_text(
        settings,
        [("tron_shasta", "TRON Shasta", "TExampleAddress")],
        wallet_name="<b>Main</b>",
    )

    assert "Кошелёк · <b>&lt;b&gt;Main&lt;/b&gt;</b>" in receive
    assert "&lt;b&gt;Main&lt;/b&gt;" in addresses
    assert "TRON · тестовая среда" in receive
    assert "Shasta" not in receive
    assert "Доступный баланс · <b>0.000000 USDT</b>" in receive
    assert "История депозитов" in receive


@pytest.mark.asyncio
async def test_wallet_create_starts_with_supported_assets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    callback = MagicMock()
    callback.message.answer = AsyncMock()
    callback.answer = AsyncMock()
    callback.data = "receive:create"
    session = MagicMock()
    settings = Settings(TELEGRAM_BOT_TOKEN="123456789:test", NETWORK_MODE="testnet")
    state = MagicMock()
    state.clear = AsyncMock()
    state.set_state = AsyncMock()
    state.update_data = AsyncMock()
    state.get_data = AsyncMock(return_value={"return_to_receive": True})
    solana = SimpleNamespace(key="solana", name="Solana Devnet")
    eth = SimpleNamespace(key="ethereum", name="Ethereum Sepolia")
    monkeypatch.setattr(menu.NetworkRepository, "list_active", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        menu,
        "available_wallet_routes",
        lambda *_: [
            (solana, SimpleNamespace(symbol="USDC")),
            (eth, SimpleNamespace(symbol="USDT")),
        ],
    )

    await menu.wallet_create(callback, session, settings, MagicMock(), state)

    state.clear.assert_awaited_once()
    state.set_state.assert_awaited_once_with(menu.WalletCreateStates.choosing_asset)
    callback.message.answer.assert_awaited_once()
    assert "выберите актив" in callback.message.answer.await_args.args[0].lower()
    keyboard = callback.message.answer.await_args.kwargs["reply_markup"]
    callbacks = [
        button.callback_data
        for row in keyboard.inline_keyboard
        for button in row
        if button.callback_data
    ]
    assert "wallet:create:asset:usdc" in callbacks
    assert "wallet:create:asset:usdt" in callbacks
    assert "wallet:create:asset:sol" not in callbacks
    assert "wallet:create:asset:eth" not in callbacks
    assert callback.message.answer.await_args.kwargs["parse_mode"] == "HTML"
    assert not any(item.startswith("wallet:create:network:") for item in callbacks)
    assert "receive:start" in callbacks
    assert "wallet:create:cancel" in callbacks
    callback.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_wallet_asset_selection_shows_only_supported_networks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    callback = MagicMock(
        data="wallet:create:asset:usdt",
        message=MagicMock(),
    )
    callback.message.answer = AsyncMock()
    callback.answer = AsyncMock()
    session = MagicMock()
    settings = Settings(TELEGRAM_BOT_TOKEN="123456789:test")
    state = MagicMock()
    state.update_data = AsyncMock()
    state.set_state = AsyncMock()
    state.get_state = AsyncMock(return_value=menu.WalletCreateStates.choosing_asset.state)
    state.get_data = AsyncMock(return_value={"return_to_receive": False})
    ethereum = SimpleNamespace(key="ethereum", name="Ethereum Sepolia")
    monkeypatch.setattr(menu.NetworkRepository, "list_active", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        menu,
        "available_wallet_routes",
        lambda *_: [
            (ethereum, SimpleNamespace(symbol="ETH")),
            (ethereum, SimpleNamespace(symbol="USDT")),
        ],
    )

    await menu.wallet_create_asset(callback, session, settings, MagicMock(), state)

    state.update_data.assert_awaited_once_with(asset_symbol="USDT", network_key=None)
    state.set_state.assert_awaited_once_with(menu.WalletCreateStates.choosing_network)
    assert "Выберите сеть" in callback.message.answer.await_args.args[0]
    callbacks = [
        button.callback_data
        for row in callback.message.answer.await_args.kwargs[
            "reply_markup"
        ].inline_keyboard
        for button in row
        if button.callback_data
    ]
    assert "wallet:create:network:ethereum" in callbacks
    assert "wallet:create:network:solana" not in callbacks
    callback.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_wallet_create_back_returns_to_asset_picker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    callback = MagicMock(
        data="wallet:create:back:assets",
        message=MagicMock(),
    )
    callback.message.answer = AsyncMock()
    callback.answer = AsyncMock()
    session = MagicMock()
    settings = Settings(TELEGRAM_BOT_TOKEN="123456789:test")
    state = MagicMock()
    state.get_data = AsyncMock(return_value={"return_to_receive": True})
    state.get_state = AsyncMock(return_value=menu.WalletCreateStates.choosing_network.state)
    state.set_state = AsyncMock()
    state.update_data = AsyncMock()
    monkeypatch.setattr(menu.NetworkRepository, "list_active", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        menu,
        "available_wallet_routes",
        lambda *_: [(SimpleNamespace(key="solana"), SimpleNamespace(symbol="USDC"))],
    )

    await menu.wallet_create_back_to_assets(
        callback, session, settings, MagicMock(), state
    )

    state.set_state.assert_awaited_once_with(menu.WalletCreateStates.choosing_asset)
    state.update_data.assert_awaited_once_with(
        asset_symbol=None,
        network_key=None,
        asset_token_id=None,
    )
    callbacks = [
        button.callback_data
        for row in callback.message.answer.await_args.kwargs[
            "reply_markup"
        ].inline_keyboard
        for button in row
        if button.callback_data
    ]
    assert "wallet:create:asset:usdc" in callbacks
    callback.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_wallet_name_requires_explicit_creation_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = MagicMock()
    state = MagicMock()
    state.get_data = AsyncMock(
        return_value={
            "network_key": "ethereum",
            "asset_symbol": "ETH",
            "return_to_receive": False,
        }
    )
    state.update_data = AsyncMock()
    state.set_state = AsyncMock()
    token = SimpleNamespace(id=21, symbol="ETH", is_active=True)
    network = SimpleNamespace(
        id=10,
        key="ethereum",
        name="Ethereum Sepolia",
        tokens=[token],
    )
    message = MagicMock(
        text="  Personal ETH  ",
    )
    message.answer = AsyncMock()
    monkeypatch.setattr(
        menu.NetworkRepository,
        "list_active",
        AsyncMock(return_value=[network]),
    )

    await menu.wallet_create_name(
        message,
        state,
        session,
        Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
    )

    state.update_data.assert_awaited_once_with(wallet_name="Personal ETH", asset_token_id=21)
    state.set_state.assert_awaited_once_with(menu.WalletCreateStates.confirming)
    assert "Создание кошелька" in message.answer.await_args.args[0]
    assert "Personal ETH" in message.answer.await_args.args[0]
    assert message.answer.await_args.kwargs["parse_mode"] == "HTML"
    callbacks = [
        button.callback_data
        for row in message.answer.await_args.kwargs["reply_markup"].inline_keyboard
        for button in row
        if button.callback_data
    ]
    assert "wallet:create:confirm" in callbacks
    assert "wallet:create:cancel" in callbacks


@pytest.mark.asyncio
async def test_scoped_wallet_cannot_receive_on_another_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = SimpleNamespace(id=17, telegram_id=123)
    wallet = SimpleNamespace(
        id=3,
        user_id=17,
        label="Personal",
        status="active",
        is_active=True,
        network_id=10,
        asset_token_id=1,
    )
    session = MagicMock()
    wallet_service = MagicMock()
    wallet_service.get_wallet = AsyncMock(return_value=wallet)
    wallet_service.provision_tron_address = AsyncMock()
    callback = MagicMock(from_user=SimpleNamespace(id=123))
    callback.answer = AsyncMock()
    tron = SimpleNamespace(
        id=20,
        key="tron_shasta",
        name="TRON Shasta Testnet",
        network_family="tron",
        is_testnet=True,
        tokens=[SimpleNamespace(id=2, symbol="TRX")],
    )
    monkeypatch.setattr(
        menu.UserRepository,
        "get_by_telegram_id",
        AsyncMock(return_value=user),
    )
    monkeypatch.setattr(
        menu.NetworkRepository,
        "get_by_key",
        AsyncMock(return_value=tron),
    )

    await menu._present_receive(
        callback,
        session,
        Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
        wallet_service,
        "tron_shasta",
        "TRX",
        wallet_id=3,
    )

    wallet_service.provision_tron_address.assert_not_awaited()
    callback.answer.assert_awaited_once()
    assert "другого актива или сети" in callback.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_wallet_create_rejects_names_longer_than_64_characters() -> None:
    message = MagicMock(
        text="x" * 65,
        from_user=SimpleNamespace(id=123),
    )
    message.answer = AsyncMock()
    state = MagicMock()
    state.clear = AsyncMock()
    wallet_service = MagicMock()
    wallet_service.create_wallet = AsyncMock()

    await menu.wallet_create_name(
        message,
        state,
        MagicMock(),
        Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
    )

    wallet_service.create_wallet.assert_not_awaited()
    state.clear.assert_not_awaited()
    message.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_wallet_rename_recovers_when_fsm_data_is_missing() -> None:
    message = MagicMock(from_user=SimpleNamespace(id=123))
    message.answer = AsyncMock()
    state = MagicMock()
    state.get_data = AsyncMock(return_value={})
    state.clear = AsyncMock()

    await menu.wallet_rename_name(
        message,
        state,
        MagicMock(),
        MagicMock(),
    )

    state.clear.assert_awaited_once()
    message.answer.assert_awaited_once()
    assert "сессия" in message.answer.await_args.args[0].lower()


def test_receive_wallet_picker_offers_selection_and_creation() -> None:
    settings = Settings(TELEGRAM_BOT_TOKEN="123456789:test")
    wallets = [
        SimpleNamespace(id=7, label="Main", is_selected=True),
        SimpleNamespace(id=8, label="Savings", is_selected=False),
    ]

    keyboard = receive_wallet_picker_kb(settings, wallets)
    callbacks = [
        button.callback_data
        for row in keyboard.inline_keyboard
        for button in row
        if button.callback_data
    ]

    assert "receive:wallet:7" in callbacks
    assert "receive:wallet:8" in callbacks
    assert "receive:create" in callbacks
    assert "menu:home" in callbacks


def test_renamed_wallet_appears_in_receive_and_withdrawal_pickers() -> None:
    settings = Settings(TELEGRAM_BOT_TOKEN="123456789:test")
    wallet = SimpleNamespace(id=41, label="Treasury", is_selected=True)

    receive = receive_wallet_picker_kb(settings, [wallet]).inline_keyboard[0][0]
    withdrawal = send_wallet_picker_kb(settings, [wallet]).inline_keyboard[0][0]

    assert receive.text == "✅ Treasury"
    assert receive.callback_data == "receive:wallet:41"
    assert withdrawal.text == "✅ Treasury"
    assert withdrawal.callback_data == "send:wallet:41"


@pytest.mark.asyncio
async def test_receive_wallet_selection_rejects_wallet_not_owned_by_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    callback = MagicMock(
        data="receive:wallet:999",
        from_user=SimpleNamespace(id=123),
    )
    callback.answer = AsyncMock()
    wallet_service = MagicMock()
    wallet_service.get_wallet = AsyncMock(return_value=None)
    wallet_service.select_wallet = AsyncMock()
    monkeypatch.setattr(
        menu.UserRepository,
        "get_by_telegram_id",
        AsyncMock(return_value=SimpleNamespace(id=17)),
    )

    await menu.receive_wallet_action(
        callback,
        MagicMock(),
        MagicMock(),
        Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
        wallet_service,
    )

    wallet_service.get_wallet.assert_awaited_once_with(999, 17)
    wallet_service.select_wallet.assert_not_awaited()
    callback.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_receive_selection_uses_renamed_wallet_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wallet = SimpleNamespace(
        id=41,
        user_id=17,
        label="Treasury",
        status="active",
        is_active=True,
    )
    callback = MagicMock(
        data="receive:wallet:41",
        from_user=SimpleNamespace(id=123),
    )
    callback.answer = AsyncMock()
    session = MagicMock()
    settings = Settings(TELEGRAM_BOT_TOKEN="123456789:test")
    state = MagicMock()
    state.get_data = AsyncMock(return_value={})
    state.get_state = AsyncMock(return_value=None)
    wallet_service = MagicMock()
    wallet_service.get_wallet = AsyncMock(return_value=wallet)
    wallet_service.select_wallet = AsyncMock(return_value=wallet)
    show_assets = AsyncMock()
    monkeypatch.setattr(
        menu.UserRepository,
        "get_by_telegram_id",
        AsyncMock(return_value=SimpleNamespace(id=17)),
    )
    monkeypatch.setattr(menu, "_show_receive_assets", show_assets)

    await menu.receive_wallet_action(
        callback, state, session, settings, wallet_service
    )

    wallet_service.get_wallet.assert_awaited_once_with(41, 17)
    wallet_service.select_wallet.assert_awaited_once_with(41, 17)
    show_assets.assert_awaited_once_with(
        callback, session, settings, wallet_service, wallet
    )


@pytest.mark.asyncio
async def test_created_wallet_receive_card_qr_matches_provisioned_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    address = "So11111111111111111111111111111111111111112"
    wallet = SimpleNamespace(id=41, user_id=17, label="Solana Main")
    network = SimpleNamespace(
        id=8,
        key="solana",
        name="Solana Devnet",
        native_symbol="SOL",
        tokens=[SimpleNamespace(symbol="SOL", contract_address=None)],
    )
    message = MagicMock()
    message.answer_photo = AsyncMock()
    session = MagicMock()
    settings = Settings(TELEGRAM_BOT_TOKEN="123456789:test", NETWORK_MODE="testnet")
    wallet_service = MagicMock()
    wallet_service.address_for_network = MagicMock(return_value=address)
    render_qr = MagicMock(return_value=b"qr-image")
    monkeypatch.setattr(
        menu.NetworkRepository,
        "get_by_key",
        AsyncMock(return_value=network),
    )
    monkeypatch.setattr(
        menu.FinancialLedgerService,
        "wallet_account_balances",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        menu.TransactionRepository,
        "list_deposits_for_wallet",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr("app.bot.receive_card.render_receive_qr", render_qr)

    await menu._send_created_wallet_receive_card(
        message,
        session,
        settings,
        wallet_service,
        wallet,
        "solana",
    )

    render_qr.assert_called_once_with(
        address=address,
        symbol="SOL",
        network_name="Solana Devnet",
    )
    photo_kwargs = message.answer_photo.await_args.kwargs
    assert "Solana · тестовая среда" in photo_kwargs["caption"]
    assert format_code_lines(address) in photo_kwargs["caption"]
    callbacks = [
        button.callback_data
        for row in photo_kwargs["reply_markup"].inline_keyboard
        for button in row
        if button.callback_data
    ]
    assert "receive:wallets" in callbacks
    assert "receive:wallet:41:qr:solana:SOL" in callbacks
    copy_button = next(
        button
        for row in photo_kwargs["reply_markup"].inline_keyboard
        for button in row
        if button.copy_text is not None
    )
    assert copy_button.copy_text.text == address


def test_receive_actions_keep_wallet_context_and_return_to_wallet_manager() -> None:
    settings = Settings(TELEGRAM_BOT_TOKEN="123456789:test")
    keyboard = receive_actions_kb(
        settings,
        network_key="solana",
        symbol="USDT",
        address="So11111111111111111111111111111111111111112",
        wallet_id=7,
    )
    callbacks = [
        button.callback_data
        for row in keyboard.inline_keyboard
        for button in row
        if button.callback_data
    ]

    assert "receive:wallet:7:qr:solana:USDT" in callbacks
    assert "receive:wallets" in callbacks
    assert "menu:wallets" in callbacks


@pytest.mark.asyncio
async def test_receive_details_back_returns_to_wallet_picker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    callback = MagicMock(
        data="receive:wallets",
        from_user=SimpleNamespace(id=123),
    )
    callback.answer = AsyncMock()
    session = MagicMock()
    settings = Settings(TELEGRAM_BOT_TOKEN="123456789:test")
    state = MagicMock()
    state.get_data = AsyncMock(return_value={})
    wallet_service = MagicMock()
    show_wallets = AsyncMock()
    monkeypatch.setattr(menu, "_show_receive_wallets", show_wallets)

    await menu.receive_wallet_selection(
        callback, state, session, settings, wallet_service
    )

    show_wallets.assert_awaited_once_with(callback, session, settings, wallet_service)
    callback.answer.assert_awaited_once()


def test_receive_asset_picker_labels_shasta_as_testnet_only() -> None:
    settings = Settings(TELEGRAM_BOT_TOKEN="123456789:test")
    keyboard = assets_pick_kb(
        settings,
        ["USDT"],
        "receive",
        include_tron_preview=True,
        include_tron_shasta=True,
        wallet_id=7,
    )
    callbacks = [
        (button.text, button.callback_data)
        for row in keyboard.inline_keyboard
        for button in row
        if button.callback_data
    ]

    assert any(data == "receive:wallet:7:tron:preview" for _, data in callbacks)
    assert any(
        "тестовая среда" in title.lower() and data == "receive:wallet:7:tron:shasta"
        for title, data in callbacks
    )


@pytest.mark.asyncio
async def test_receive_card_uses_selected_wallet_balance_and_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    callback = MagicMock(
        from_user=SimpleNamespace(id=123),
    )
    callback.answer = AsyncMock()
    user = SimpleNamespace(id=17)
    wallet = SimpleNamespace(
        id=7,
        user_id=17,
        status="active",
        is_active=True,
        label="<b>Main</b>",
    )
    network = SimpleNamespace(
        id=3,
        key="ethereum",
        name="Ethereum Sepolia",
        network_family="evm",
        chain_id=11155111,
        native_symbol="ETH",
        is_testnet=True,
        is_active=True,
        tokens=[
            SimpleNamespace(
                id=1,
                symbol="ETH",
                kind=AssetKind.NATIVE,
                decimals=18,
                is_active=True,
                contract_address=None,
            )
        ],
    )
    wallet_service = MagicMock()
    wallet_service.get_wallet = AsyncMock(return_value=wallet)
    wallet_service.address_for_network = MagicMock(
        return_value="So11111111111111111111111111111111111111112"
    )
    replace_photo = AsyncMock()
    monkeypatch.setattr(
        menu.NetworkRepository,
        "get_by_key",
        AsyncMock(return_value=network),
    )
    monkeypatch.setattr(
        menu.NetworkRepository,
        "list_active",
        AsyncMock(return_value=[network]),
    )
    adapter = MagicMock()
    adapter.get_balance = AsyncMock()
    adapter.estimate_fee = AsyncMock()
    adapter.send_transaction = AsyncMock()
    wallet_service.adapters.get.return_value = adapter
    monkeypatch.setattr(
        menu.UserRepository,
        "get_by_telegram_id",
        AsyncMock(return_value=user),
    )
    monkeypatch.setattr(
        menu.FinancialLedgerService,
        "wallet_account_balances",
        AsyncMock(return_value=[("ethereum", "ETH", Decimal("12.5"))]),
    )
    monkeypatch.setattr(
        menu.TransactionRepository,
        "list_deposits_for_wallet",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr("app.bot.ui.photos.replace_photo", replace_photo)
    monkeypatch.setattr(
        "app.bot.receive_card.render_receive_qr",
        lambda **_: b"qr",
    )
    monkeypatch.setattr(
        menu,
        "available_wallet_routes",
        lambda *_args: [(network, network.tokens[0])],
    )

    await menu._present_receive(
        callback,
        MagicMock(),
        Settings(
            TELEGRAM_BOT_TOKEN="123456789:test",
            NETWORK_MODE="testnet",
            RPC_ETHEREUM="https://test.invalid",
        ),
        wallet_service,
        "ethereum",
        "ETH",
        wallet_id=7,
    )

    wallet_service.get_wallet.assert_awaited_once_with(7, 17)
    caption = replace_photo.await_args.kwargs["caption"]
    assert "&lt;b&gt;Main&lt;/b&gt;" in caption
    assert "12.5 ETH" in caption
    assert "Пока нет зачислений." in caption


def test_send_wallet_picker_uses_explicit_wallet_callbacks() -> None:
    settings = Settings(TELEGRAM_BOT_TOKEN="123456789:test")
    keyboard = send_wallet_picker_kb(
        settings,
        [SimpleNamespace(id=7, label="Main", is_selected=True)],
    )
    callbacks = [
        button.callback_data
        for row in keyboard.inline_keyboard
        for button in row
        if button.callback_data
    ]

    assert "send:wallet:7" in callbacks
    assert "menu:wallets" in callbacks


@pytest.mark.asyncio
async def test_receive_asset_selection_routes_to_wallet_picker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    callback = MagicMock(
        data="receive:asset:ethereum:ETH",
        from_user=SimpleNamespace(id=123),
    )
    callback.answer = AsyncMock()
    session = MagicMock()
    state = MagicMock()
    state.update_data = AsyncMock()
    wallet_service = MagicMock()
    network = SimpleNamespace(
        id=1,
        key="ethereum",
        name="Ethereum Sepolia",
        network_family="evm",
        is_active=True,
        is_testnet=True,
        tokens=[SimpleNamespace(symbol="ETH", is_active=True)],
    )
    monkeypatch.setattr(
        menu.NetworkRepository,
        "get_by_key",
        AsyncMock(return_value=network),
    )
    show_wallet_selection = AsyncMock()
    monkeypatch.setattr(
        menu,
        "_show_receive_wallet_selection",
        show_wallet_selection,
    )

    await menu.receive_asset(
        callback,
        state,
        session,
        Settings(TELEGRAM_BOT_TOKEN="123456789:test", NETWORK_MODE="testnet"),
        wallet_service,
    )

    state.update_data.assert_awaited_once_with(
        network_key="ethereum",
        network_name="Ethereum Sepolia",
        symbol="ETH",
    )
    show_wallet_selection.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_wallet_selection_rejects_wallet_not_owned_by_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = SimpleNamespace(id=17)
    callback = MagicMock(
        data="send:wallet:999",
        from_user=SimpleNamespace(id=123),
    )
    callback.answer = AsyncMock()
    state = MagicMock()
    wallet_service = MagicMock()
    wallet_service.get_wallet = AsyncMock(return_value=None)
    wallet_service.select_wallet = AsyncMock()
    monkeypatch.setattr(
        send.UserRepository,
        "get_by_telegram_id",
        AsyncMock(return_value=user),
    )

    await send.send_wallet_select(
        callback,
        state,
        MagicMock(),
        Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
        wallet_service,
    )

    wallet_service.get_wallet.assert_awaited_once_with(999, 17)
    wallet_service.select_wallet.assert_not_awaited()
    callback.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_scoped_receive_picker_keeps_the_wallet_network_and_asset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    eth_token = SimpleNamespace(id=1, symbol="USDT")
    bsc_token = SimpleNamespace(id=2, symbol="USDT")
    ethereum = SimpleNamespace(
        id=10,
        key="ethereum",
        tokens=[eth_token],
    )
    bsc = SimpleNamespace(
        id=11,
        key="bsc",
        tokens=[bsc_token],
    )
    wallet = SimpleNamespace(
        id=41,
        network_id=10,
        asset_token_id=1,
        addresses=[],
    )
    callback = MagicMock()
    callback.answer = AsyncMock()
    show_receive = AsyncMock()
    monkeypatch.setattr(
        menu.NetworkRepository,
        "list_active",
        AsyncMock(return_value=[ethereum, bsc]),
    )
    monkeypatch.setattr(
        menu,
        "networks_with_symbol",
        lambda _networks, _symbol: [ethereum, bsc],
    )
    monkeypatch.setattr(menu, "_present_receive", show_receive)

    await menu._receive_symbol_for_wallet(
        callback,
        MagicMock(),
        Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
        MagicMock(),
        wallet,
        "USDT",
    )

    show_receive.assert_awaited_once()
    assert show_receive.await_args.args[4:6] == ("ethereum", "USDT")
    assert show_receive.await_args.kwargs["wallet_id"] == 41


@pytest.mark.asyncio
async def test_withdrawal_selection_keeps_renamed_wallet_id_in_fsm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wallet = SimpleNamespace(
        id=41,
        user_id=17,
        label="Treasury",
        status="active",
        is_active=True,
    )
    callback = MagicMock(
        data="send:wallet:41",
        from_user=SimpleNamespace(id=123),
    )
    callback.answer = AsyncMock()
    state = MagicMock()
    state.clear = AsyncMock()
    state.set_state = AsyncMock()
    state.update_data = AsyncMock()
    state.get_data = AsyncMock(return_value={"network_key": "ethereum", "symbol": "ETH"})
    session = MagicMock()
    settings = Settings(TELEGRAM_BOT_TOKEN="123456789:test")
    wallet_service = MagicMock()
    wallet_service.get_wallet = AsyncMock(return_value=wallet)
    wallet_service.select_wallet = AsyncMock(return_value=wallet)
    show_recipients = AsyncMock()
    monkeypatch.setattr(
        send.UserRepository,
        "get_by_telegram_id",
        AsyncMock(return_value=SimpleNamespace(id=17)),
    )
    monkeypatch.setattr(send, "_show_send_recipients", show_recipients)

    await send.send_wallet_select(
        callback,
        state,
        session,
        settings,
        wallet_service,
    )

    wallet_service.get_wallet.assert_awaited_once_with(41, 17)
    wallet_service.select_wallet.assert_awaited_once_with(41, 17)
    state.update_data.assert_awaited_once_with(wallet_id=41)
    show_recipients.assert_awaited_once_with(
        callback, state, session, settings, 17
    )


@pytest.mark.asyncio
async def test_send_start_opens_asset_selection_before_wallet_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    callback = MagicMock(
        data="menu:send",
        from_user=SimpleNamespace(id=123),
    )
    callback.answer = AsyncMock()
    state = MagicMock()
    state.clear = AsyncMock()
    state.set_state = AsyncMock()
    monkeypatch.setattr(
        send.UserRepository,
        "get_by_telegram_id",
        AsyncMock(return_value=SimpleNamespace(id=17)),
    )
    monkeypatch.setattr("app.bot.ui.photos.ack", AsyncMock())
    show_assets = AsyncMock()
    monkeypatch.setattr(send, "_show_send_assets", show_assets)

    await send.send_start(
        callback,
        state,
        MagicMock(),
        Settings(TELEGRAM_BOT_TOKEN="123456789:test", CUSTODIAL_ENABLED=True),
        MagicMock(),
    )

    state.set_state.assert_awaited_once_with(send.SendStates.choosing_asset)
    show_assets.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_asset_selection_requires_an_explicit_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    callback = MagicMock(
        data="send:sym:USDT",
        from_user=SimpleNamespace(id=123),
    )
    callback.answer = AsyncMock()
    state = MagicMock()
    state.update_data = AsyncMock()
    state.set_state = AsyncMock()
    network = SimpleNamespace(
        key="ethereum",
        name="Ethereum Sepolia",
        network_family="evm",
        tokens=[
            SimpleNamespace(
                symbol="USDT",
                kind=AssetKind.ERC20,
                is_active=True,
                contract_address="0x" + "1" * 40,
            )
        ],
    )
    monkeypatch.setattr(
        send.NetworkRepository,
        "list_active",
        AsyncMock(return_value=[network]),
    )
    monkeypatch.setattr(
        send,
        "available_wallet_routes",
        lambda *_args: [(network, network.tokens[0])],
    )
    render = AsyncMock()
    monkeypatch.setattr(send, "_safe_edit", render)

    await send.send_symbol(
        callback,
        state,
        MagicMock(),
        Settings(TELEGRAM_BOT_TOKEN="123456789:test", NETWORK_MODE="testnet"),
        SimpleNamespace(adapters=MagicMock()),
    )

    state.set_state.assert_awaited_once_with(send.SendStates.choosing_network)
    callbacks = [
        button.callback_data
        for row in render.await_args.args[2].inline_keyboard
        for button in row
        if button.callback_data
    ]
    assert "send:asset:ethereum:USDT" in callbacks
