from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.api.routes import wallets
from app.bot.handlers import send
from app.bot.keyboards.menus import transfer_quote_review_kb
from app.bot.states.forms import SendStates
from app.core.config import Settings
from app.database.enums import AssetKind
from app.database.models import User
from app.services.transfer_quote_service import POLICY_VERSION


def _quote_payload() -> dict:
    return {
        "quote_id": str(uuid4()),
        "status": "quoted",
        "operation_type": "ledger_transfer",
        "wallet_id": 7,
        "network": "ethereum",
        "asset": "USDT",
        "recipient": {"type": "user", "user_id": 9, "username": "recipient"},
        "amount": "40.000000",
        "recipient_amount": "40.000000",
        "amount_usd": "40.000000000000000000",
        "platform_fee": {
            "amount": "20.000000",
            "asset": "USDT",
            "usd": "20.000000000000000000",
        },
        "network_fee": {"amount": "0", "asset": None, "usd": "0"},
        "total_cost_usd": "60.000000000000000000",
        "total_debit_by_asset": [
            {"asset": "USDT", "amount": "60.000000"},
        ],
        "policy_version": POLICY_VERSION,
        "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
    }


def test_internal_quote_review_keyboard_has_confirmation_action() -> None:
    quote_id = str(uuid4())
    keyboard = transfer_quote_review_kb(
        Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
        quote_id,
        can_confirm=True,
    )
    callbacks = [
        button.callback_data
        for row in keyboard.inline_keyboard
        for button in row
    ]

    assert f"quote:review:{quote_id}" in callbacks
    assert f"quote:confirm:{quote_id}" in callbacks


def test_tron_quote_review_keyboard_has_confirm_and_cancel_actions() -> None:
    quote_id = str(uuid4())
    keyboard = transfer_quote_review_kb(
        Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
        quote_id,
        can_confirm_withdrawal=True,
        can_cancel_withdrawal=True,
    )
    callbacks = [
        button.callback_data
        for row in keyboard.inline_keyboard
        for button in row
    ]

    assert f"quote:confirm-withdrawal:{quote_id}" in callbacks
    assert f"quote:cancel-withdrawal:{quote_id}" in callbacks


def test_reviewed_testnet_quote_keyboard_has_confirmation_action() -> None:
    quote_id = str(uuid4())
    keyboard = transfer_quote_review_kb(
        Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
        quote_id,
        can_confirm_reviewed_withdrawal=True,
    )
    callbacks = [
        button.callback_data
        for row in keyboard.inline_keyboard
        for button in row
    ]

    assert f"quote:confirm-reviewed:{quote_id}" in callbacks
    assert "send:start" in callbacks


def test_reviewed_withdrawal_route_rejects_unsupported_assets_and_fee_tokens() -> None:
    settings = Settings(
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="testnet",
    )
    solana = SimpleNamespace(
        id=8,
        key="solana",
        network_family="solana",
        chain_id=103,
        native_symbol="SOL",
        is_active=True,
        is_testnet=True,
    )
    sol = SimpleNamespace(
        network_id=8,
        is_active=True,
        symbol="SOL",
        kind=AssetKind.NATIVE,
        contract_address=None,
    )
    spl = SimpleNamespace(
        network_id=8,
        is_active=True,
        symbol="USDC",
        kind=AssetKind.ERC20,
        contract_address="TestOnlyContract",
    )
    usdt = SimpleNamespace(
        network_id=8,
        is_active=True,
        symbol="USDT",
        kind=AssetKind.ERC20,
        contract_address="TestOnlyContract",
    )
    fee_usdt = SimpleNamespace(
        network_id=8,
        is_active=True,
        symbol="USDT",
        decimals=6,
    )
    tron = SimpleNamespace(
        id=9,
        key="tron_shasta",
        network_family="tron",
        chain_id=None,
        native_symbol="TRX",
        is_active=True,
        is_testnet=True,
    )
    trx = SimpleNamespace(
        network_id=9,
        is_active=True,
        symbol="TRX",
        kind=AssetKind.NATIVE,
        contract_address=None,
    )

    assert send._supports_reviewed_withdrawal_route(solana, sol, fee_usdt, settings)
    assert not send._supports_reviewed_withdrawal_route(solana, spl, fee_usdt, settings)
    assert not send._supports_reviewed_withdrawal_route(solana, usdt, fee_usdt, settings)
    assert not send._supports_reviewed_withdrawal_route(tron, trx, fee_usdt, settings)

    bsc = SimpleNamespace(
        id=10,
        key="bsc",
        network_family="evm",
        chain_id=97,
        native_symbol="BNB",
        is_active=True,
        is_testnet=True,
    )
    bnb = SimpleNamespace(
        network_id=10,
        is_active=True,
        symbol="BNB",
        kind=AssetKind.NATIVE,
        contract_address=None,
    )
    bsc_usdt = SimpleNamespace(
        network_id=10,
        is_active=True,
        symbol="USDT",
        decimals=18,
    )
    assert not send._supports_reviewed_withdrawal_route(bsc, bnb, bsc_usdt, settings)


@pytest.mark.asyncio
async def test_telegram_amount_creates_durable_quote_without_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = SimpleNamespace(id=3, telegram_id=300, status="active")
    wallet = SimpleNamespace(
        id=7,
        label="Main",
        addresses=[
            SimpleNamespace(
                address="0x0000000000000000000000000000000000000001",
                network_id=2,
            )
        ],
    )
    quote = SimpleNamespace(id=uuid4(), wallet_id=wallet.id)
    network = SimpleNamespace(id=2, name="Ethereum Sepolia")
    payload = _quote_payload()
    captured: dict = {}

    class Repo:
        def __init__(self, _session) -> None:
            pass

        async def get_by_telegram_id(self, _telegram_id):
            return user

    class QuoteService:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def create_quote(self, **kwargs):
            captured.update(kwargs)
            return quote

        async def response(self, _quote):
            return payload

    registry = MagicMock()
    monkeypatch.setattr(send, "UserRepository", Repo)
    monkeypatch.setattr(
        send.NetworkRepository,
        "get_by_key",
        AsyncMock(return_value=network),
    )
    monkeypatch.setattr(send, "TransferQuoteService", QuoteService)
    monkeypatch.setattr(send, "PriceService", MagicMock())
    monkeypatch.setattr(send, "get_redis", AsyncMock(return_value=MagicMock()))
    monkeypatch.setattr(
        "app.blockchain.services.registry.AdapterRegistry",
        lambda _settings: registry,
    )

    state = SimpleNamespace(
        get_data=AsyncMock(
            return_value={
                "wallet_id": wallet.id,
                "network_key": "ethereum",
                "symbol": "USDT",
                "to_username": "recipient",
                "to_telegram_id": 900,
                "to_address": "TRecipientWallet",
            }
        ),
        clear=AsyncMock(),
        set_state=AsyncMock(),
        update_data=AsyncMock(),
    )
    message = SimpleNamespace(
        text="40",
        from_user=SimpleNamespace(id=300),
        chat=SimpleNamespace(id=300),
        message_id=44,
        answer=AsyncMock(),
    )
    wallet_service = SimpleNamespace(
        get_wallet=AsyncMock(return_value=wallet),
        validate_financial_wallet=MagicMock(return_value=wallet),
        address_for_network=MagicMock(
            return_value="0x0000000000000000000000000000000000000001"
        ),
    )

    await send.send_amount(
        message,
        state,
        MagicMock(),
        Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
        wallet_service,
    )

    assert captured["user"] is user
    assert captured["wallet_id"] == wallet.id
    wallet_service.get_wallet.assert_awaited_once_with(wallet.id, user.id)
    wallet_service.address_for_network.assert_called_once_with(
        wallet, 2
    )
    assert captured["operation_type"] == "ledger_transfer"
    assert captured["recipient_username"] == "recipient"
    assert captured["amount"] == Decimal("40")
    assert captured["idempotency_key"] == "telegram:3:300:44"
    assert state.set_state.await_args.args == (SendStates.reviewing_quote,)
    callbacks = [
        button.callback_data
        for row in message.answer.await_args.kwargs["reply_markup"].inline_keyboard
        for button in row
    ]
    assert f"quote:confirm:{quote.id}" in callbacks
    assert f"quote:review:{quote.id}" in callbacks
    assert "ОЖИДАЕТ ПОДТВЕРЖДЕНИЯ" in message.answer.await_args.args[0]
    assert "20.000000 USDT" in message.answer.await_args.args[0]
    assert "Кошелёк отправителя" in message.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_telegram_amount_recovers_from_incomplete_fsm_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = SimpleNamespace(id=3)

    class Repo:
        def __init__(self, _session) -> None:
            pass

        async def get_by_telegram_id(self, _telegram_id):
            return user

    state = SimpleNamespace(
        get_data=AsyncMock(return_value={"wallet_id": 7}),
        clear=AsyncMock(),
    )
    message = SimpleNamespace(
        text="40",
        from_user=SimpleNamespace(id=300),
        chat=SimpleNamespace(id=300),
        message_id=44,
        answer=AsyncMock(),
    )
    wallet = SimpleNamespace(id=7)
    wallet_service = SimpleNamespace(
        get_wallet=AsyncMock(return_value=wallet),
        validate_financial_wallet=MagicMock(return_value=wallet),
    )
    monkeypatch.setattr(send, "UserRepository", Repo)
    monkeypatch.setattr(send, "PriceService", MagicMock())
    monkeypatch.setattr(send, "get_redis", AsyncMock(return_value=MagicMock()))
    monkeypatch.setattr(
        "app.blockchain.services.registry.AdapterRegistry",
        lambda _settings: MagicMock(),
    )

    await send.send_amount(
        message,
        state,
        MagicMock(),
        Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
        wallet_service,
    )

    state.clear.assert_awaited_once()
    message.answer.assert_awaited_once()
    assert "сессия" in message.answer.await_args.args[0].lower()


@pytest.mark.asyncio
async def test_quote_review_callback_recovers_and_offers_internal_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quote_id = uuid4()
    quote = SimpleNamespace(
        id=quote_id,
        wallet_id=7,
        network_id=2,
        asset_token_id=1,
        fee_token_id=2,
    )
    user = SimpleNamespace(id=3)
    wallet = SimpleNamespace(
        label="Main",
        addresses=[
            SimpleNamespace(
                address="0x0000000000000000000000000000000000000001",
                network_id=2,
            )
        ],
    )
    service = SimpleNamespace(
        get_quote=AsyncMock(return_value=quote),
        response=AsyncMock(return_value=_quote_payload()),
    )
    async def get(model, object_id):
        if model is send.SupportedToken:
            return SimpleNamespace(id=object_id)
        return SimpleNamespace(username="recipient")

    session = SimpleNamespace(get=AsyncMock(side_effect=get))

    class Repo:
        def __init__(self, _session) -> None:
            pass

        async def get_by_telegram_id(self, _telegram_id):
            return user

    monkeypatch.setattr(send, "UserRepository", Repo)
    monkeypatch.setattr(send, "TransferQuoteService", lambda *_args, **_kwargs: service)
    monkeypatch.setattr(
        send.WalletRepository,
        "get_owned",
        AsyncMock(return_value=wallet),
    )
    monkeypatch.setattr(
        send.NetworkRepository,
        "get_by_id",
        AsyncMock(return_value=SimpleNamespace(name="Ethereum Sepolia")),
    )
    monkeypatch.setattr(
        "app.blockchain.services.registry.AdapterRegistry",
        lambda _settings: MagicMock(),
    )
    monkeypatch.setattr(send, "_safe_edit", AsyncMock())
    callback = SimpleNamespace(
        data=f"quote:review:{quote_id}",
        from_user=SimpleNamespace(id=300),
        answer=AsyncMock(),
    )

    await send.review_transfer_quote(
        callback,
        session,
        Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
    )
    await send.review_transfer_quote(
        callback,
        session,
        Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
    )

    assert service.get_quote.await_count == 2
    assert all(
        call.kwargs == {"quote_id": quote_id, "user_id": user.id}
        for call in service.get_quote.await_args_list
    )
    assert send._safe_edit.await_count == 2
    assert all("ОЖИДАЕТ ПОДТВЕРЖДЕНИЯ" in call.args[1] for call in send._safe_edit.await_args_list)


@pytest.mark.asyncio
async def test_legacy_telegram_confirm_callback_never_executes() -> None:
    callback = SimpleNamespace(answer=AsyncMock())

    await send.send_confirm(callback)

    callback.answer.assert_awaited_once()
    assert callback.answer.await_args.kwargs["show_alert"] is True


@pytest.mark.asyncio
async def test_telegram_withdrawal_confirmation_requires_pin_and_shared_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quote_id = uuid4()
    user = SimpleNamespace(
        id=12,
        withdrawal_pin_hash="stored-pin-hash",
        withdrawal_pin_failed_attempts=0,
        withdrawal_pin_locked_until=None,
    )
    captured: dict = {}

    class Repo:
        def __init__(self, _session) -> None:
            pass

        async def get_by_telegram_id(self, telegram_id):
            assert telegram_id == 300
            return user

    class WithdrawalService:
        def __init__(self, _session, **_kwargs) -> None:
            pass

        async def confirm(self, **kwargs):
            captured.update(kwargs)
            from app.core.financial_execution import FinancialExecutionDisabledError

            raise FinancialExecutionDisabledError("disabled")

    monkeypatch.setattr(send, "UserRepository", Repo)
    monkeypatch.setattr(
        "app.services.tron_withdrawal.TronWithdrawalIntentService",
        WithdrawalService,
    )
    callback = SimpleNamespace(
        data=f"quote:confirm-withdrawal:{quote_id}",
        from_user=SimpleNamespace(id=300),
        answer=AsyncMock(),
        message=SimpleNamespace(answer=AsyncMock()),
    )
    state = AsyncMock()
    state.set_state = AsyncMock()
    state.update_data = AsyncMock()
    state.clear = AsyncMock()
    state.get_data = AsyncMock(return_value={"withdrawal_quote_id": str(quote_id)})

    await send.confirm_tron_withdrawal(
        callback,
        MagicMock(),
        Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
        state,
    )

    assert captured == {}
    callback.answer.assert_awaited_once()
    callback.message.answer.assert_awaited_once_with(
        "Введите PIN для подтверждения вывода."
    )


@pytest.mark.asyncio
async def test_telegram_withdrawal_pin_handler_uses_shared_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quote_id = uuid4()
    user = SimpleNamespace(
        id=12,
        withdrawal_pin_hash="stored-pin-hash",
        withdrawal_pin_failed_attempts=0,
        withdrawal_pin_locked_until=None,
    )
    captured: dict = {}

    class Repo:
        def __init__(self, _session) -> None:
            pass

        async def get_by_telegram_id(self, _telegram_id):
            return user

    class WithdrawalService:
        def __init__(self, _session, **_kwargs) -> None:
            pass

        async def confirm(self, **kwargs):
            captured.update(kwargs)
            from app.core.financial_execution import FinancialExecutionDisabledError

            raise FinancialExecutionDisabledError("disabled")

    monkeypatch.setattr(send, "UserRepository", Repo)
    monkeypatch.setattr(
        "app.services.tron_withdrawal.TronWithdrawalIntentService",
        WithdrawalService,
    )
    monkeypatch.setattr(
        "app.services.withdrawal_pin_service.WithdrawalPinService.verify_pin",
        AsyncMock(return_value=True),
    )
    state = AsyncMock()
    state.clear = AsyncMock()
    state.get_data = AsyncMock(
        return_value={"withdrawal_quote_id": str(quote_id)}
    )
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=300),
        text="1234",
        delete=AsyncMock(),
        answer=AsyncMock(),
    )

    await send.confirm_tron_withdrawal_pin(
        message,
        state,
        MagicMock(),
        Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
    )

    assert captured == {"quote_id": quote_id, "user_id": user.id}
    message.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_telegram_withdrawal_cancel_is_durable_and_uses_authenticated_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quote_id = uuid4()
    user = SimpleNamespace(id=12)
    captured: dict = {}
    intent = SimpleNamespace(status="CANCELLED")

    class Repo:
        def __init__(self, _session) -> None:
            pass

        async def get_by_telegram_id(self, telegram_id):
            assert telegram_id == 300
            return user

    class WithdrawalService:
        def __init__(self, _session, **_kwargs) -> None:
            pass

        async def cancel(self, **kwargs):
            captured.update(kwargs)
            return intent

    monkeypatch.setattr(send, "UserRepository", Repo)
    monkeypatch.setattr(
        "app.services.tron_withdrawal.TronWithdrawalIntentService",
        WithdrawalService,
    )
    monkeypatch.setattr(send, "_safe_edit", AsyncMock())
    callback = SimpleNamespace(
        data=f"quote:cancel-withdrawal:{quote_id}",
        from_user=SimpleNamespace(id=300),
        answer=AsyncMock(),
    )

    await send.cancel_tron_withdrawal(
        callback,
        MagicMock(),
        Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
    )

    assert captured == {"quote_id": quote_id, "user_id": user.id}
    assert "cancelled" in send._safe_edit.await_args.args[1].lower()
    callback.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_mini_app_withdrawal_confirmation_uses_authenticated_user_and_shared_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quote_id = uuid4()
    user = SimpleNamespace(id=12)
    intent_id = uuid4()
    confirm = AsyncMock(
        return_value=SimpleNamespace(
            id=intent_id,
            status="APPROVED",
            transaction_id=None,
        )
    )

    class WithdrawalService:
        def __init__(self, _session, **_kwargs) -> None:
            pass

        async def confirm(self, **kwargs):
            return await confirm(**kwargs)

    monkeypatch.setattr(
        "app.services.tron_withdrawal.TronWithdrawalIntentService", WithdrawalService
    )
    monkeypatch.setattr(
        "app.services.withdrawal_pin_service.WithdrawalPinService.verify_pin",
        AsyncMock(return_value=True),
    )
    result = await wallets.confirm_tron_withdrawal_quote(
        quote_id,
        wallets.TronWithdrawalConfirmIn(confirm=True, pin="1234"),
        session=MagicMock(),
        settings=Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
        user=SimpleNamespace(
            id=user.id,
            withdrawal_pin_hash="stored-pin-hash",
            withdrawal_pin_failed_attempts=0,
            withdrawal_pin_locked_until=None,
        ),
    )

    assert result == {
        "intent_id": str(intent_id),
        "status": "APPROVED",
        "transaction_id": None,
    }
    confirm.assert_awaited_once_with(quote_id=quote_id, user_id=user.id)
    with pytest.raises(ValidationError):
        wallets.TronWithdrawalConfirmIn.model_validate(
            {"confirm": True, "user_id": user.id + 1}
        )


@pytest.mark.asyncio
async def test_mini_app_withdrawal_confirmation_reports_disabled_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException

    from app.core.financial_execution import FinancialExecutionDisabledError

    class WithdrawalService:
        def __init__(self, _session, **_kwargs) -> None:
            pass

        async def confirm(self, **_kwargs):
            raise FinancialExecutionDisabledError("disabled")

    monkeypatch.setattr(
        "app.services.tron_withdrawal.TronWithdrawalIntentService", WithdrawalService
    )
    monkeypatch.setattr(
        "app.services.withdrawal_pin_service.WithdrawalPinService.verify_pin",
        AsyncMock(return_value=True),
    )
    with pytest.raises(HTTPException) as raised:
        await wallets.confirm_tron_withdrawal_quote(
            uuid4(),
            wallets.TronWithdrawalConfirmIn(confirm=True, pin="1234"),
            session=MagicMock(),
            settings=Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
            user=SimpleNamespace(id=12),
        )

    assert raised.value.status_code == 503


@pytest.mark.asyncio
async def test_mini_app_withdrawal_cancel_uses_authenticated_user_and_shared_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quote_id = uuid4()
    user = SimpleNamespace(id=12)
    intent_id = uuid4()
    cancel = AsyncMock(
        return_value=SimpleNamespace(
            id=intent_id,
            status="CANCELLED",
            transaction_id=None,
        )
    )

    class WithdrawalService:
        def __init__(self, _session, **_kwargs) -> None:
            pass

        async def cancel(self, **kwargs):
            return await cancel(**kwargs)

    monkeypatch.setattr(
        "app.services.tron_withdrawal.TronWithdrawalIntentService",
        WithdrawalService,
    )
    result = await wallets.cancel_tron_withdrawal_quote(
        quote_id,
        wallets.TronWithdrawalCancelIn(cancel=True),
        session=MagicMock(),
        settings=Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
        user=user,
    )

    assert result == {
        "intent_id": str(intent_id),
        "status": "CANCELLED",
        "transaction_id": None,
    }
    cancel.assert_awaited_once_with(quote_id=quote_id, user_id=user.id)


@pytest.mark.asyncio
async def test_transfer_quote_api_uses_authenticated_user_and_idempotency_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = cast(User, SimpleNamespace(id=12))
    quote = SimpleNamespace(id=uuid4())
    payload = _quote_payload()
    captured: dict = {}

    class QuoteService:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def create_quote(self, **kwargs):
            captured.update(kwargs)
            return quote

        async def response(self, _quote):
            return payload

    monkeypatch.setattr(wallets, "TransferQuoteService", QuoteService)
    monkeypatch.setattr(wallets, "PriceService", MagicMock())
    monkeypatch.setattr(wallets, "get_redis", AsyncMock(return_value=MagicMock()))
    monkeypatch.setattr(
        wallets,
        "AdapterRegistry",
        lambda _settings: MagicMock(),
    )
    body = wallets.TransferQuoteIn(
        wallet_id=7,
        operation_type="ledger_transfer",
        network_key="ethereum",
        symbol="USDT",
        amount=Decimal("40"),
        recipient_username="recipient",
        idempotency_key="miniapp:quote-retry",
    )

    result = await wallets.create_transfer_quote(
        body,
        session=MagicMock(),
        settings=Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
        user=user,
    )

    assert result is payload
    assert captured["user"] is user
    assert captured["wallet_id"] == 7
    assert captured["recipient_username"] == "recipient"
    assert captured["idempotency_key"] == "miniapp:quote-retry"


@pytest.mark.asyncio
async def test_transfer_quote_get_recovers_only_for_authenticated_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quote_id = uuid4()
    user = SimpleNamespace(id=12)
    quote = SimpleNamespace(id=quote_id)
    service = SimpleNamespace(
        get_quote=AsyncMock(return_value=quote),
        response=AsyncMock(return_value=_quote_payload()),
    )
    monkeypatch.setattr(wallets, "TransferQuoteService", lambda *_args: service)
    monkeypatch.setattr(
        wallets,
        "AdapterRegistry",
        lambda _settings: MagicMock(),
    )

    result = await wallets.get_transfer_quote(
        quote_id,
        session=MagicMock(),
        settings=Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
        user=user,
    )

    assert result is not None
    service.get_quote.assert_awaited_once_with(quote_id=quote_id, user_id=user.id)


@pytest.mark.asyncio
async def test_transfer_confirmation_uses_saved_quote_and_authenticated_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = cast(User, SimpleNamespace(id=12))
    quote_id = uuid4()
    result = SimpleNamespace(
        operation_id=uuid4(),
        quote_id=quote_id,
        status="completed",
        recipient_user_id=31,
        amount=Decimal("40"),
        fee_amount=Decimal("20"),
        network_key="ethereum",
        asset_symbol="USDT",
    )
    captured: dict = {}

    class Ledger:
        def __init__(self, _session) -> None:
            pass

        async def execute_internal_transfer(self, **kwargs):
            captured.update(kwargs)
            return result

    monkeypatch.setattr(
        wallets.financial_execution,
        "assert_financial_execution_allowed",
        lambda _operation: None,
    )
    monkeypatch.setattr(wallets, "FinancialLedgerService", Ledger)
    settings = Settings(TELEGRAM_BOT_TOKEN="123456789:test")
    session = MagicMock()
    session.scalar = AsyncMock(
        return_value=SimpleNamespace(
            id=quote_id,
            user_id=user.id,
            operation_type="ledger_transfer",
            asset_token_id=6,
        )
    )
    session.get = AsyncMock(return_value=SimpleNamespace(symbol="USDT"))
    response = await wallets.confirm_transfer_quote(
        quote_id,
        wallets.TransferQuoteConfirmIn(idempotency_key="saved-key"),
        session=session,
        settings=settings,
        user=user,
    )

    assert response["status"] == "completed"
    assert response["amount"] == "40"
    assert response["asset"] == "USDT"
    assert response["network_fee"] == "0"
    assert captured == {
        "quote_id": quote_id,
        "user_id": user.id,
        "idempotency_key": "saved-key",
        "expected_is_testnet": settings.is_testnet,
    }


def test_miniapp_persists_quote_review_and_has_no_transfer_submission_call() -> None:
    root = Path(__file__).resolve().parents[1]
    script = (root / "app" / "miniapp" / "app.js").read_text(encoding="utf-8")
    markup = (root / "app" / "miniapp" / "index.html").read_text(encoding="utf-8")
    load_wallet = script[
        script.index("async function loadWallet()") : script.index("async function loadChecks()")
    ]

    assert 'fetchMiniAppJson("/transfer-quotes"' in script
    assert "fetchStoredQuote(pending.quote_id)" in script
    assert "pendingQuoteKey(state.userId)" in script
    assert "void restorePendingQuote();" in load_wallet
    assert 'fetchMiniAppJson("/miniapp/api/transfer"' not in script
    assert '`/transfer-quotes/${encodeURIComponent(state.activeQuoteId)}/confirm`' in script
    assert 'id="btnConfirmTransfer"' in markup


def test_miniapp_waits_for_telegram_initdata_before_initial_wallet_request() -> None:
    root = Path(__file__).resolve().parents[1]
    script = (root / "app" / "miniapp" / "app.js").read_text(encoding="utf-8")
    startup = script[
        script.index("function loadWalletWhenTelegramReady()") :
        script.index('window.addEventListener("norix:telegram-sdk-status"')
    ]

    assert "if (!telegramInitData())" in startup
    assert 'sdkStatus !== "loading"' in startup
    assert "if (startupWalletLoadStarted) return" in startup
    assert "void loadWallet().catch(showMiniAppStartupError)" in startup
