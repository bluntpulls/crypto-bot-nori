from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import (
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.methods import GetMe
from aiogram.types import Chat, Message, User
from pydantic import ValidationError

from app.bot import main as bot_main
from app.bot import telegram_client
from app.bot.handlers import admin_panel, start
from app.bot.keyboards.menus import (
    assets_pick_kb,
    collect_transfer_symbols,
    main_menu_kb,
    more_kb,
    send_recipient_kb,
    transfer_networks_with_symbol,
)
from app.core.config import Settings
from app.database.enums import AssetKind, TxDirection, TxStatus


def _settings(**updates: object) -> Settings:
    values: dict[str, object] = {
        "TELEGRAM_BOT_TOKEN": "123456789:test-token-for-tests",
        "REDIS_URL": "redis://127.0.0.1:6379/0",
    }
    values.update(updates)
    return Settings(_env_file=None, **values)


def test_main_menu_exposes_primary_wallet_sections() -> None:
    keyboard = main_menu_kb(_settings())
    callbacks = {
        button.callback_data
        for row in keyboard.inline_keyboard
        for button in row
        if button.callback_data
    }

    assert {
        "menu:receive",
        "menu:send",
        "menu:wallets",
        "menu:history",
        "menu:balances",
        "menu:cabinet",
        "menu:checks",
        "menu:settings",
        "menu:help",
    } == callbacks

    more_callbacks = {
        button.callback_data
        for row in more_kb(_settings()).inline_keyboard
        for button in row
        if button.callback_data
    }
    assert {
        "menu:addressbook",
        "menu:security",
        "menu:settings",
        "menu:help",
    } <= more_callbacks


def test_receive_asset_menu_hides_dead_tron_preview_by_default() -> None:
    keyboard = assets_pick_kb(
        _settings(),
        ["USDT"],
        "receive",
    )
    callbacks = {
        button.callback_data
        for row in keyboard.inline_keyboard
        for button in row
        if button.callback_data
    }

    assert "receive:tron:preview" not in callbacks
    assert "receive:sym:USDT" in callbacks


def test_send_recipient_picker_includes_saved_and_manual_recipient_options() -> None:
    keyboard = send_recipient_kb(
        _settings(),
        saved_recipients=[(12, "Treasury", "ETH", "Ethereum Sepolia")],
    )
    callbacks = {
        button.callback_data
        for row in keyboard.inline_keyboard
        for button in row
        if button.callback_data
    }

    assert "send:recipient:saved:12" in callbacks
    assert "send:to:address" in callbacks
    assert "addressbook:add:send" in callbacks


def test_transfer_picker_hides_unconfigured_assets_and_tron_testnet() -> None:
    networks = [
        SimpleNamespace(
            key="ethereum",
            network_family="evm",
            tokens=[
                SimpleNamespace(symbol="ETH", kind=AssetKind.NATIVE, contract_address=None, is_active=True),
                SimpleNamespace(symbol="USDT", kind=AssetKind.ERC20, contract_address=None, is_active=True),
            ],
        ),
        SimpleNamespace(
            key="solana",
            network_family="solana",
            tokens=[
                SimpleNamespace(symbol="SOL", kind=AssetKind.NATIVE, contract_address=None, is_active=True)
            ],
        ),
        SimpleNamespace(
            key="tron_shasta",
            network_family="tron",
            tokens=[
                SimpleNamespace(symbol="TRX", kind=AssetKind.NATIVE, contract_address=None, is_active=True)
            ],
        ),
    ]

    assert set(collect_transfer_symbols(networks)) == {"ETH", "SOL"}
    assert transfer_networks_with_symbol(networks, "TRX") == []


def test_settings_require_new_token_name_and_redact_it(monkeypatch) -> None:
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setenv("BOT_TOKEN", "123456789:legacy-token")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)

    settings = _settings()
    token = settings.bot_token.get_secret_value()
    assert token not in repr(settings)


def test_settings_read_telegram_configuration_from_environment(monkeypatch) -> None:
    token = "123456789:environment-test-token"
    webapp_url = "https://app.example/miniapp/"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", token)
    monkeypatch.setenv("TELEGRAM_WEBAPP_URL", webapp_url)
    monkeypatch.setenv("DEPLOYMENT_ENV", "development")
    monkeypatch.setenv("NETWORK_MODE", "testnet")
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    monkeypatch.delenv("MINIAPP_URL", raising=False)

    settings = Settings(_env_file=None)

    assert settings.bot_token.get_secret_value() == token
    assert settings.miniapp_url == webapp_url


@pytest.mark.parametrize(
    "url",
    [
        "http://app.example/miniapp/",
        "https://app.example/",
        "https://user:password@app.example/miniapp/",
        "https://app.example/miniapp/?token=secret",
    ],
)
def test_miniapp_url_rejects_non_https_or_unsafe_urls(url: str) -> None:
    with pytest.raises(ValidationError, match="TELEGRAM_WEBAPP_URL"):
        _settings(TELEGRAM_WEBAPP_URL=url)


def test_miniapp_url_accepts_public_https_route() -> None:
    settings = _settings(TELEGRAM_WEBAPP_URL="https://app.example/miniapp/")
    assert settings.miniapp_url == "https://app.example/miniapp/"


def test_production_requires_miniapp_https_url() -> None:
    with pytest.raises(ValidationError, match="Treasury production infrastructure"):
        Settings(
            _env_file=None,
            TELEGRAM_BOT_TOKEN="123456789:test-token-for-tests",
            DEPLOYMENT_ENV="production",
            DATABASE_URL="postgresql+asyncpg://app:secret@db.example/wallet",
            REDIS_URL="redis://:secret@cache.example:6379/0",
            INTERNAL_API_TOKEN="i" * 32,
            OPERATOR_API_TOKEN="o" * 32,
            OPERATOR_PANEL_TOKEN="p" * 32,
            CUSTODIAL_ENABLED="false",
        )


def test_invalid_token_shape_is_rejected_without_exposing_value() -> None:
    token = "not-a-telegram-token"
    with pytest.raises(ValidationError) as error:
        _settings(TELEGRAM_BOT_TOKEN=token)
    assert token not in str(error.value)


def test_dispatcher_registers_existing_router_tree() -> None:
    dispatcher = bot_main.create_dispatcher(_settings())
    assert isinstance(dispatcher.storage, RedisStorage)
    assert {router.name for router in dispatcher.sub_routers[0].sub_routers} == {
        "admin_panel",
        "user_access",
        "start",
        "checks",
        "invoices",
        "menu",
        "send",
        "address_book",
    }


@pytest.mark.asyncio
async def test_bot_identity_is_verified_and_expected_username_is_enforced() -> None:
    settings = _settings(BOT_USERNAME="@nori_test_bot")
    bot = MagicMock()
    bot.get_me = AsyncMock(
        return_value=SimpleNamespace(
            username="nori_test_bot",
            supports_inline_queries=True,
        )
    )

    me = await bot_main.verify_bot_identity(bot, settings)
    assert me.username == settings.bot_username == "nori_test_bot"
    assert settings.supports_inline_queries is True

    settings.bot_username = "different_bot"
    with pytest.raises(bot_main.TelegramStartupError) as error:
        await bot_main.verify_bot_identity(bot, settings)
    assert error.value.error_category == "UsernameMismatch"


@pytest.mark.asyncio
async def test_bot_initialization_and_webapp_menu_are_configured_without_network() -> None:
    settings = _settings(TELEGRAM_WEBAPP_URL="https://app.example/miniapp/")
    bot = bot_main.create_bot(settings)
    mock_bot = MagicMock()
    mock_bot.set_my_name = AsyncMock()
    mock_bot.set_my_description = AsyncMock()
    mock_bot.set_my_short_description = AsyncMock()
    mock_bot.set_my_commands = AsyncMock()
    mock_bot.set_chat_menu_button = AsyncMock()

    try:
        assert bot.token == settings.bot_token.get_secret_value()
        assert bot.session.timeout == telegram_client.TELEGRAM_API_TIMEOUT_SECONDS
        await bot_main.setup_bot_chrome(mock_bot, settings)
        mock_bot.set_my_name.assert_awaited_once_with(name="NORI Wallet")
        mock_bot.set_my_description.assert_awaited_once_with(
            description=(
                "NORI — криптокошелёк в Telegram.\n"
                "Получение, отправка и история операций."
            )
        )
        menu_button = mock_bot.set_chat_menu_button.await_args.kwargs["menu_button"]
        assert menu_button.text == "NORI"
        assert menu_button.web_app.url == "https://app.example/miniapp/"
    finally:
        await bot.session.close()


@pytest.mark.asyncio
async def test_telegram_network_error_retries_with_backoff(monkeypatch) -> None:
    operation = AsyncMock(
        side_effect=[
            TelegramNetworkError(method=GetMe(), message="timeout"),
            "ok",
        ]
    )
    sleep = AsyncMock()
    monkeypatch.setattr(bot_main.asyncio, "sleep", sleep)

    assert await bot_main._telegram_request(operation, action="get_me") == "ok"
    assert operation.await_count == 2
    sleep.assert_awaited_once_with(0.5)


@pytest.mark.asyncio
async def test_telegram_rate_limit_retries_after_server_delay(monkeypatch) -> None:
    operation = AsyncMock(
        side_effect=[
            TelegramRetryAfter(
                method=GetMe(),
                message="rate limited",
                retry_after=7,
            ),
            "ok",
        ]
    )
    sleep = AsyncMock()
    monkeypatch.setattr(bot_main.asyncio, "sleep", sleep)

    assert await bot_main._telegram_request(operation, action="set_commands") == "ok"
    sleep.assert_awaited_once_with(7.0)


@pytest.mark.asyncio
async def test_webhook_removal_preserves_pending_updates() -> None:
    bot = MagicMock()
    bot.delete_webhook = AsyncMock(return_value=True)

    assert await bot_main._remove_webhook_preserving_updates(bot) is True
    bot.delete_webhook.assert_awaited_once_with(drop_pending_updates=False)


@pytest.mark.asyncio
async def test_long_telegram_rate_limit_fails_startup_without_early_retry(monkeypatch) -> None:
    operation = AsyncMock(
        side_effect=TelegramRetryAfter(
            method=GetMe(),
            message="rate limited",
            retry_after=60,
        )
    )
    sleep = AsyncMock()
    monkeypatch.setattr(bot_main.asyncio, "sleep", sleep)

    with pytest.raises(bot_main.TelegramStartupError) as error:
        await bot_main._telegram_request(operation, action="get_me")

    assert error.value.error_category == "RateLimited"
    operation.assert_awaited_once()
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_unauthorized_token_error_is_safe() -> None:
    token = "123456789:secret-test-token"

    async def unauthorized():
        raise TelegramUnauthorizedError(
            method=GetMe(),
            message=f"Unauthorized token {token}",
        )

    with pytest.raises(bot_main.TelegramStartupError) as error:
        await bot_main._telegram_request(unauthorized, action="get_me")
    assert error.value.error_category == "Unauthorized"
    assert token not in str(error.value)


def test_token_redaction_filter_sanitizes_telegram_error_logs() -> None:
    token = "123456789:secret-test-token"
    log_record = logging.LogRecord(
        "aiogram",
        logging.ERROR,
        __file__,
        1,
        "Telegram request failed: %s",
        (token,),
        None,
    )

    assert telegram_client._TokenRedactionFilter(token).filter(log_record) is True
    assert token not in log_record.getMessage()
    assert "[REDACTED]" in log_record.getMessage()


@pytest.mark.asyncio
async def test_start_command_routes_existing_user_to_home(monkeypatch) -> None:
    user = User(id=123, is_bot=False, first_name="Operator")
    message = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=user.id, type="private"),
        from_user=user,
        text="/start",
    )
    monkeypatch.setattr(start, "seed_networks", AsyncMock())
    monkeypatch.setattr(
        start,
        "_ensure_user",
        AsyncMock(return_value=(SimpleNamespace(), False)),
    )
    monkeypatch.setattr(start, "present_home", AsyncMock())
    wallet_service = SimpleNamespace(ensure_user_wallet=AsyncMock())
    prefs = SimpleNamespace(get=AsyncMock(return_value={"onboarded": True}))

    await start.cmd_start(
        message,
        session=object(),
        settings=_settings(ADMIN_IDS=str(user.id)),
        wallet_service=wallet_service,
        balance_service=object(),
        check_service=object(),
        prefs=prefs,
    )

    start.present_home.assert_awaited_once()
    wallet_service.ensure_user_wallet.assert_not_awaited()


@pytest.mark.asyncio
async def test_home_does_not_create_a_wallet_implicitly(monkeypatch) -> None:
    user = SimpleNamespace(id=17)
    monkeypatch.setattr(
        start.UserRepository,
        "get_by_telegram_id",
        AsyncMock(return_value=user),
    )
    monkeypatch.setattr(
        start.TransactionRepository,
        "count_open",
        AsyncMock(return_value=0),
    )
    result = MagicMock()
    result.one_or_none.return_value = None
    session = SimpleNamespace(execute=AsyncMock(return_value=result))
    wallet_service = SimpleNamespace(
        list_wallets=AsyncMock(return_value=[]),
        ensure_user_wallet=AsyncMock(),
    )
    balance_service = SimpleNamespace(get_wallet_balances=AsyncMock())
    prefs = SimpleNamespace(
        get=AsyncMock(return_value={"hide_balance": False, "hide_zero": True})
    )

    text, _, _ = await start.render_home(
        settings=_settings(),
        session=session,
        telegram_id=123,
        wallet_service=wallet_service,
        balance_service=balance_service,
        prefs=prefs,
    )

    assert "В сети пока пусто" in text
    query = str(session.execute.await_args.args[0])
    assert "transactions.amount" in query
    assert "transactions.asset_symbol" in query
    assert "wallets.label" in query
    assert "transfer_quote_id" not in query
    assert "service_fee_amount" not in query
    wallet_service.ensure_user_wallet.assert_not_awaited()
    balance_service.get_wallet_balances.assert_not_awaited()


@pytest.mark.asyncio
async def test_home_banner_uses_accounting_balance_not_onchain_total(monkeypatch) -> None:
    user = SimpleNamespace(id=17)
    wallet = SimpleNamespace(
        id=23,
        is_selected=True,
        label="Primary",
        addresses=[],
    )
    monkeypatch.setattr(
        start.UserRepository,
        "get_by_telegram_id",
        AsyncMock(return_value=user),
    )
    monkeypatch.setattr(
        start.TransactionRepository,
        "count_open",
        AsyncMock(return_value=0),
    )
    result = MagicMock()
    result.one_or_none.return_value = (
        TxDirection.DEPOSIT,
        Decimal("3"),
        "ETH",
        "Primary",
        TxStatus.CONFIRMING,
        "pending",
    )
    session = SimpleNamespace(execute=AsyncMock(return_value=result))
    wallet_service = SimpleNamespace(list_wallets=AsyncMock(return_value=[wallet]))
    balance_service = SimpleNamespace(
        get_wallet_balances=AsyncMock(
            return_value=[
                SimpleNamespace(
                    symbol="ETH",
                    amount=Decimal("3"),
                    usd=Decimal("90"),
                    network_key="ethereum_sepolia",
                    network_name="Ethereum Sepolia",
                )
            ]
        ),
        get_wallet_accounting_balances=AsyncMock(
            return_value=([], Decimal("1.50"))
        ),
    )
    prefs = SimpleNamespace(
        get=AsyncMock(return_value={"hide_balance": False, "hide_zero": True})
    )

    text, _, banner_balance = await start.render_home(
        settings=_settings(),
        session=session,
        telegram_id=123,
        wallet_service=wallet_service,
        balance_service=balance_service,
        prefs=prefs,
    )

    assert banner_balance == "$1.50"
    assert "подтверждается" in text
    assert "+3 ETH" not in text


@pytest.mark.asyncio
async def test_start_command_onboards_new_user(monkeypatch) -> None:
    user = User(id=123, is_bot=False, first_name="Operator")
    message = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=user.id, type="private"),
        from_user=user,
        text="/start",
    )
    monkeypatch.setattr(start, "seed_networks", AsyncMock())
    monkeypatch.setattr(
        start,
        "_ensure_user",
        AsyncMock(return_value=(SimpleNamespace(), True)),
    )
    setup_banner = AsyncMock()
    monkeypatch.setattr(start, "_send_setup_banner", setup_banner)
    wallet_service = SimpleNamespace(ensure_user_wallet=AsyncMock())
    prefs = SimpleNamespace(get=AsyncMock(return_value={"onboarded": False}))

    await start.cmd_start(
        message,
        session=object(),
        settings=_settings(ADMIN_IDS=str(user.id)),
        wallet_service=wallet_service,
        balance_service=object(),
        check_service=object(),
        prefs=prefs,
    )

    setup_banner.assert_awaited_once()


@pytest.mark.asyncio
async def test_start_records_pending_access_without_creating_a_wallet(monkeypatch) -> None:
    sender = SimpleNamespace(id=123, username="new_user", language_code="en")
    message = MagicMock()
    message.from_user = sender
    message.text = "/start"
    message.answer = AsyncMock()
    session = SimpleNamespace(commit=AsyncMock())
    request_access = AsyncMock(return_value="pending")
    monkeypatch.setattr(start.TelegramAccessService, "request_access", request_access)
    ensure_user = AsyncMock()
    seed_networks = AsyncMock()
    monkeypatch.setattr(start, "_ensure_user", ensure_user)
    monkeypatch.setattr(start, "seed_networks", seed_networks)
    wallet_service = SimpleNamespace(ensure_user_wallet=AsyncMock())

    await start.cmd_start(
        message,
        session=session,
        settings=_settings(),
        wallet_service=wallet_service,
        balance_service=object(),
        check_service=object(),
        prefs=SimpleNamespace(),
    )

    request_access.assert_awaited_once_with(123, "new_user", "en")
    message.answer.assert_awaited_once()
    ensure_user.assert_not_awaited()
    seed_networks.assert_not_awaited()
    wallet_service.ensure_user_wallet.assert_not_awaited()
    assert message.answer.await_args.args[0] == (
        "⏳ <b>Запрос принят</b>\n\n"
        "После одобрения администратора снова откройте /start."
    )
    assert message.answer.await_args.kwargs["parse_mode"] == "HTML"


@pytest.mark.asyncio
async def test_start_does_not_restore_blocked_user_from_approved_access(monkeypatch) -> None:
    sender = SimpleNamespace(id=123, username="blocked_user", language_code="en")
    message = MagicMock()
    message.from_user = sender
    message.text = "/start"
    message.answer = AsyncMock()
    session = SimpleNamespace(commit=AsyncMock())
    monkeypatch.setattr(
        start.TelegramAccessService,
        "request_access",
        AsyncMock(return_value="approved"),
    )
    monkeypatch.setattr(start, "get_approved_telegram_user", AsyncMock(return_value=None))
    seed_networks = AsyncMock()
    monkeypatch.setattr(start, "seed_networks", seed_networks)
    wallet_service = SimpleNamespace(ensure_user_wallet=AsyncMock())

    await start.cmd_start(
        message,
        session=session,
        settings=_settings(),
        wallet_service=wallet_service,
        balance_service=object(),
        check_service=object(),
        prefs=SimpleNamespace(),
    )

    message.answer.assert_awaited_once()
    seed_networks.assert_not_awaited()
    wallet_service.ensure_user_wallet.assert_not_awaited()


@pytest.mark.asyncio
async def test_admin_command_is_restricted_to_configured_admin_ids() -> None:
    settings = _settings(ADMIN_IDS="42")
    unauthorized = MagicMock()
    unauthorized.from_user = SimpleNamespace(id=41)
    unauthorized.answer = AsyncMock()
    authorized = MagicMock()
    authorized.from_user = SimpleNamespace(id=42)
    authorized.answer = AsyncMock()

    await admin_panel.open_admin(unauthorized, settings)
    await admin_panel.open_admin(authorized, settings)

    unauthorized.answer.assert_not_awaited()
    authorized.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_lease_loss_stops_polling(monkeypatch) -> None:
    class _Transaction:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            del _args
            return None

    class _Session:
        def begin(self):
            return _Transaction()

    class _SessionContext:
        async def __aenter__(self):
            return _Session()

        async def __aexit__(self, *_args):
            del _args
            return None

    monkeypatch.setattr(bot_main, "SessionLocal", _SessionContext)
    monkeypatch.setattr(bot_main, "POLLING_HEARTBEAT_SECONDS", 0.01)
    monkeypatch.setattr(
        bot_main,
        "renew_worker_lease",
        AsyncMock(return_value=False),
    )
    record_status = AsyncMock()
    monkeypatch.setattr(bot_main, "record_treasury_worker_status", record_status)
    dispatcher = SimpleNamespace(stop_polling=AsyncMock())
    stop_event = asyncio.Event()
    lease_lost_event = asyncio.Event()
    identity = SimpleNamespace(worker_name=bot_main.POLLING_WORKER_NAME)

    await bot_main._maintain_polling_lease(
        dispatcher,
        identity,
        stop_event,
        lease_lost_event,
        logging.getLogger("test"),
    )

    assert lease_lost_event.is_set()
    dispatcher.stop_polling.assert_awaited_once()
    record_status.assert_awaited_once()


@pytest.mark.asyncio
async def test_graceful_shutdown_records_stop_and_releases_lease(monkeypatch) -> None:
    class _Transaction:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            del _args
            return None

    class _Session:
        def begin(self):
            return _Transaction()

    class _SessionContext:
        async def __aenter__(self):
            return _Session()

        async def __aexit__(self, *_args):
            del _args
            return None

    monkeypatch.setattr(bot_main, "SessionLocal", _SessionContext)
    status = AsyncMock()
    release = AsyncMock(return_value=True)
    stopping_status = AsyncMock()
    monkeypatch.setattr(bot_main, "_record_polling_status", stopping_status)
    monkeypatch.setattr(bot_main, "record_treasury_worker_status", status)
    monkeypatch.setattr(bot_main, "release_worker_lease", release)
    identity = SimpleNamespace(worker_name=bot_main.POLLING_WORKER_NAME)
    logger = MagicMock()

    await bot_main._shutdown_polling_worker(
        identity,
        lease_acquired=True,
        logger=logger,
    )

    stopping_status.assert_awaited_once_with(identity, state="stopping")
    status.assert_awaited_once()
    assert status.await_args.kwargs["state"] == "stopped"
    release.assert_awaited_once()
