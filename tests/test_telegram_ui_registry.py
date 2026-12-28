from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

from app.bot.emoji_pack import patch_settings_from_ids
from app.bot.handlers.checks import _check_detail_text
from app.bot.handlers.menu import _wallets_keyboard
from app.bot.keyboards.menus import (
    address_book_entry_kb,
    assets_pick_kb,
    check_assets_kb,
    main_menu_kb,
    more_kb,
    networks_for_asset_kb,
    receive_actions_kb,
    receive_wallet_picker_kb,
    settings_kb,
    transfer_quote_review_kb,
    wallet_addresses_kb,
)
from app.bot.ui.registry import (
    emoji_markup,
    emoji_unicode,
    network_display_name,
    status_emoji_key,
    status_label,
)
from app.bot.ui.texts import format_code_lines, receive_card, wallet_home
from app.core.config import Settings
from app.database.enums import CheckStatus


def _settings(**updates: str) -> Settings:
    return Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        **updates,
    )


def _buttons(markup):
    return [
        button
        for row in markup.inline_keyboard
        for button in row
    ]


def test_emoji_registry_uses_unicode_fallback_and_escapes_real_custom_ids() -> None:
    fallback_settings = _settings()
    custom_settings = _settings(CE_USDT='real-id"><tag>')

    assert emoji_unicode("usdt") == "💵"
    assert emoji_markup(fallback_settings, "usdt") == "💵"
    assert emoji_markup(custom_settings, "usdt") == (
        '<tg-emoji emoji-id="real-id&quot;&gt;&lt;tag&gt;">💵</tg-emoji>'
    )


def test_loading_custom_emoji_ids_does_not_write_environment_files(tmp_path, monkeypatch) -> None:
    env_file = tmp_path / ".env"
    original = "CE_USDT=before\n"
    env_file.write_text(original, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    settings = _settings()

    patch_settings_from_ids(settings, {"usdt": "actual-telegram-id"})

    assert settings.ce_usdt == "actual-telegram-id"
    assert env_file.read_text(encoding="utf-8") == original


def test_network_registry_hides_technical_test_network_names() -> None:
    test_networks = [
        ("ethereum", "Ethereum Sepolia", "Ethereum"),
        ("arbitrum", "Arbitrum Sepolia", "Arbitrum"),
        ("base", "Base Sepolia", "Base"),
        ("bsc", "BNB Smart Chain Testnet", "BNB Smart Chain"),
        ("polygon", "Polygon Amoy", "Polygon"),
        ("solana", "Solana Devnet", "Solana"),
        ("tron_shasta", "TRON Shasta", "TRON"),
    ]
    for key, raw_name, display_name in test_networks:
        assert network_display_name(key, raw_name) == (
            f"{display_name} · тестовая среда"
        )
    assert network_display_name(
        "ethereum",
        "Ethereum Sepolia",
        is_testnet=False,
    ) == "Ethereum · тестовая среда"
    assert network_display_name("ethereum", "Ethereum", is_testnet=False) == "Ethereum"


def test_status_labels_and_icons_are_centralized() -> None:
    assert status_label(SimpleNamespace(value="confirmed")) == "Завершено"
    assert status_emoji_key(SimpleNamespace(value="confirmed")) == "success"
    assert status_label(SimpleNamespace(value="pending")) == "В обработке"
    assert status_emoji_key(SimpleNamespace(value="pending")) == "pending"
    assert status_label(SimpleNamespace(value="signing")) == "Подписывается"
    assert status_label(SimpleNamespace(value="broadcast")) == "Отправлено в сеть"
    assert status_label(SimpleNamespace(value="uncertain")) == "Проверяется · не повторяйте"
    assert status_emoji_key(SimpleNamespace(value="uncertain")) == "warning"


def test_network_and_asset_buttons_use_registry_labels_without_changing_callbacks() -> None:
    settings = _settings()
    network = SimpleNamespace(
        key="ethereum",
        name="Ethereum Sepolia",
        is_testnet=True,
    )
    network_buttons = _buttons(
        networks_for_asset_kb(settings, [network], "receive", "USDT")
    )
    check_buttons = _buttons(
        check_assets_kb(settings, [("USDT", "solana", "Solana Devnet")])
    )

    assert network_buttons[0].text == "🟣 Ethereum · тестовая среда"
    assert network_buttons[0].callback_data == "receive:asset:ethereum:USDT"
    assert "Sepolia" not in network_buttons[0].text
    assert check_buttons[0].text == "💵 USDT"
    assert check_buttons[0].callback_data == "check:sym:USDT"


def test_main_menu_callbacks_and_wallet_labels_are_clean() -> None:
    settings = _settings()
    main_keyboard = main_menu_kb(settings)
    callbacks = {button.callback_data for button in _buttons(main_keyboard)}
    additional_callbacks = {button.callback_data for button in _buttons(more_kb(settings))}
    settings_callbacks = {button.callback_data for button in _buttons(settings_kb(settings))}
    menu_buttons = {
        button.callback_data: button.text
        for button in _buttons(main_keyboard)
    }
    wallet = SimpleNamespace(id=42, label="Personal", is_selected=True)
    wallet_button = _buttons(receive_wallet_picker_kb(settings, [wallet]))[0]

    assert {
        "menu:balances",
        "menu:wallets",
        "menu:receive",
        "menu:send",
        "menu:history",
        "menu:cabinet",
        "menu:checks",
        "menu:settings",
        "menu:help",
    } <= callbacks
    help_button = next(
        button
        for row in main_keyboard.inline_keyboard
        for button in row
        if button.callback_data == "menu:help"
    )
    assert "Помощь" in help_button.text
    assert callbacks == {
        "menu:balances",
        "menu:wallets",
        "menu:receive",
        "menu:send",
        "menu:history",
        "menu:checks",
        "menu:cabinet",
        "menu:settings",
        "menu:help",
    }
    assert {
        "menu:addressbook",
        "menu:security",
        "menu:addresses",
        "menu:settings",
        "menu:help",
        "menu:invite",
    } <= additional_callbacks
    assert {"prefs:zeros", "prefs:privacy", "menu:security"} <= settings_callbacks
    assert [len(row) for row in main_keyboard.inline_keyboard] == [2, 2, 2, 2, 1]
    assert "Мой кабинет" in menu_buttons["menu:cabinet"]
    assert wallet_button.callback_data == "receive:wallet:42"
    assert "42" not in wallet_button.text
    assert wallet_button.text == "✅ Personal"
    wallet = SimpleNamespace(
        id=42,
        label="Personal",
        is_selected=True,
        status="active",
    )
    manage_buttons = _buttons(_wallets_keyboard([wallet]))
    manage_callbacks = {button.callback_data for button in manage_buttons}
    manage_labels = " ".join(button.text for button in manage_buttons)
    assert manage_buttons[0].text == "✅ Personal"
    assert "42" not in manage_buttons[0].text
    assert "wallet:import" in manage_callbacks
    assert "wallet:create" in manage_callbacks
    assert "wallet:archive:42" not in manage_callbacks
    assert "menu:wallet_archive" not in manage_callbacks
    assert "Архив" not in manage_labels
    assert "Архивировать" not in manage_labels


def test_tron_preview_label_is_clear_and_never_says_mainnet() -> None:
    buttons = _buttons(
        assets_pick_kb(
            _settings(),
            [],
            "send",
            include_tron_preview=True,
        )
    )

    assert buttons[0].callback_data == "send:tron:preview"
    assert buttons[0].text == "🔴 TRON · пока недоступен"
    assert "Mainnet" not in buttons[0].text


def test_receive_card_uses_registry_label_and_safe_html() -> None:
    text = receive_card(
        _settings(),
        network_key="solana",
        network_name="Solana Devnet",
        symbol="USDT",
        address="So11111111111111111111111111111111111111112",
        wallet_name="<b>Personal</b>",
        balance_text="1.25 USDT",
    )

    assert "Solana · тестовая среда" in text
    assert "Devnet" not in text
    assert "&lt;b&gt;Personal&lt;/b&gt;" in text
    assert f"Адрес\n{format_code_lines('So11111111111111111111111111111111111111112')}" in text
    assert "<pre>" not in text


def test_long_addresses_are_copyable_without_changing_callback_contracts() -> None:
    settings = _settings()
    address = "0x1234567890abcdef1234567890abcdef12345678"

    receive_buttons = _buttons(
        receive_actions_kb(
            settings,
            network_key="ethereum",
            symbol="USDT",
            address=address,
            wallet_id=7,
        )
    )
    review_buttons = _buttons(
        transfer_quote_review_kb(
            settings,
            "quote-id",
            recipient_address=address,
            can_confirm=True,
        )
    )
    address_book_buttons = _buttons(
        address_book_entry_kb(settings, 9, address=address)
    )
    wallet_address_buttons = _buttons(
        wallet_addresses_kb(settings, [("ethereum", "Ethereum Sepolia", address)])
    )

    for buttons in (
        receive_buttons,
        review_buttons,
        address_book_buttons,
        wallet_address_buttons,
    ):
        copy_buttons = [button for button in buttons if button.copy_text is not None]
        assert copy_buttons
        assert copy_buttons[0].copy_text.text == address

    assert "receive:wallet:7:qr:ethereum:USDT" in {
        button.callback_data for button in receive_buttons
    }
    assert "quote:confirm:quote-id" in {
        button.callback_data for button in review_buttons
    }


def test_wallet_home_marks_the_test_environment_and_uses_nori_branding() -> None:
    text = wallet_home(
        _settings(NETWORK_MODE="testnet"),
        total_usd=Decimal("0"),
        lines=[],
        evm_address="0x1234567890abcdef1234567890abcdef12345678",
        sol_address="So11111111111111111111111111111111111111112",
        wallet_name="<b>Personal</b>",
        hide_balance=False,
        hide_zero=True,
    )

    assert "Кошелёк NØRI" in text
    assert "Тестовая среда · активы не имеют реальной стоимости" in text
    assert "Solana · тестовая среда" in text
    assert "&lt;b&gt;Personal&lt;/b&gt;" in text


def test_check_details_escape_user_note_and_hide_internal_channel_id() -> None:
    check = SimpleNamespace(
        asset_symbol="USDT",
        amount="12.5",
        max_activations=1,
        activations_used=0,
        status=CheckStatus.ACTIVE,
        code="ABCD1234",
        password=None,
        allowed_username="<script>",
        required_chat_id=-100123456,
        expires_at=None,
        note="<b>untrusted</b>",
    )

    text = _check_detail_text(_settings(), check, "Ethereum · тестовая среда")

    assert "Ethereum · тестовая среда" in text
    assert "&lt;script&gt;" in text
    assert "&lt;b&gt;untrusted&lt;/b&gt;" in text
    assert "-100123456" not in text
