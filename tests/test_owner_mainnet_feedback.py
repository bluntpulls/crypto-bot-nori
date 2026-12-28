from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.bot import telegram_client
from app.bot.handlers import menu, send
from app.bot.keyboards.menus import customer_picker_symbols, wallet_create_assets_kb
from app.bot.ui import texts
from app.bot.ui.registry import network_display_name
from app.core.config import Settings

ROOT = Path(__file__).resolve().parents[1]
BOT_ROOT = ROOT / "app" / "bot"
HTML_SEND_METHODS = {"answer", "edit_text", "edit_caption", "answer_photo"}


def _settings(**updates: object) -> Settings:
    values: dict[str, object] = {
        "TELEGRAM_BOT_TOKEN": "123456789:test",
        "NETWORK_MODE": "mainnet",
    }
    values.update(updates)
    return Settings(_env_file=None, **values)


def test_customer_asset_pickers_keep_only_usdt_and_usdc() -> None:
    assert customer_picker_symbols(["BNB", "ETH", "POL", "TRX", "USDC", "USDT"]) == [
        "USDT",
        "USDC",
    ]
    keyboard = wallet_create_assets_kb(
        _settings(),
        customer_picker_symbols(["BNB", "ETH", "POL", "TRX", "USDC", "USDT"]),
        back_callback="menu:wallets",
    )
    callbacks = [
        button.callback_data
        for row in keyboard.inline_keyboard
        for button in row
        if button.callback_data
    ]
    labels = " ".join(
        button.text for row in keyboard.inline_keyboard for button in row
    )
    assert "wallet:create:asset:usdt" in callbacks
    assert "wallet:create:asset:usdc" in callbacks
    assert "wallet:create:asset:eth" not in callbacks
    assert "wallet:create:asset:bnb" not in callbacks
    assert "ETH" not in labels
    assert "BNB" not in labels
    assert "TRX" not in labels


@pytest.mark.asyncio
async def test_wallet_create_prompt_sends_html_parse_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    callback = MagicMock()
    callback.message.answer = AsyncMock()
    callback.answer = AsyncMock()
    callback.data = "wallet:create"
    state = MagicMock()
    state.clear = AsyncMock()
    state.set_state = AsyncMock()
    state.update_data = AsyncMock()
    state.get_data = AsyncMock(return_value={"return_to_receive": False})
    monkeypatch.setattr(menu.NetworkRepository, "list_active", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        menu,
        "available_wallet_routes",
        lambda *_: [
            (SimpleNamespace(key="ethereum_mainnet"), SimpleNamespace(symbol="ETH")),
            (SimpleNamespace(key="tron_mainnet"), SimpleNamespace(symbol="USDT")),
            (SimpleNamespace(key="ethereum_mainnet"), SimpleNamespace(symbol="USDC")),
        ],
    )

    await menu.wallet_create(
        callback,
        MagicMock(),
        _settings(),
        MagicMock(),
        state,
    )

    text = callback.message.answer.await_args.args[0]
    kwargs = callback.message.answer.await_args.kwargs
    assert kwargs["parse_mode"] == "HTML"
    assert "Новый кошелёк" in text
    callbacks = [
        button.callback_data
        for row in kwargs["reply_markup"].inline_keyboard
        for button in row
        if button.callback_data
    ]
    assert callbacks[:2] == [
        "wallet:create:asset:usdt",
        "wallet:create:asset:usdc",
    ] or set(callbacks) >= {
        "wallet:create:asset:usdt",
        "wallet:create:asset:usdc",
    }
    assert "wallet:create:asset:eth" not in callbacks


def test_bot_defaults_to_html_parse_mode() -> None:
    bot = telegram_client.create_bot(_settings())
    assert bot.default.parse_mode == "HTML"


def test_html_sends_with_custom_emoji_markup_set_parse_mode() -> None:
    missing: list[str] = []
    for path in sorted(BOT_ROOT.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr not in HTML_SEND_METHODS:
                continue
            segment = ast.get_source_segment(source, node) or ""
            if "<tg-emoji" not in segment and "marks(" not in segment and "<b>" not in segment:
                continue
            if not any(keyword.arg == "parse_mode" for keyword in node.keywords):
                missing.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert missing == []


def test_mainnet_ui_never_shows_testnet_wording() -> None:
    settings = _settings()
    home = texts.wallet_home(
        settings,
        total_usd=__import__("decimal").Decimal("0"),
        lines=[],
        evm_address="0x1234567890abcdef1234567890abcdef12345678",
        sol_address="So11111111111111111111111111111111111111112",
        wallet_name="Main",
    )
    screens = [
        home,
        texts.onboarding_welcome(settings),
        texts.help_text(settings),
        texts.settings_text(settings, hide_balance=False, hide_zero=True),
        texts.receive_card(
            settings,
            network_key="solana_mainnet",
            network_name="Solana",
            symbol="USDT",
            address="So11111111111111111111111111111111111111112",
        ),
        network_display_name("solana_mainnet", "Solana", is_testnet=False),
        network_display_name("solana", "Solana Devnet", is_testnet=False),
    ]
    for text in screens:
        folded = text.casefold()
        assert "тестовая среда" not in folded
        assert "testnet" not in folded
        assert "sepolia" not in folded
        assert "devnet" not in folded
        assert "shasta" not in folded


@pytest.mark.asyncio
async def test_send_symbol_rejects_native_assets() -> None:
    callback = MagicMock(data="send:sym:ETH", from_user=SimpleNamespace(id=1))
    callback.answer = AsyncMock()
    await send.send_symbol(
        callback,
        MagicMock(),
        MagicMock(),
        _settings(),
        SimpleNamespace(adapters=MagicMock()),
    )
    callback.answer.assert_awaited_once()
    assert "USDT" in callback.answer.await_args.args[0]
