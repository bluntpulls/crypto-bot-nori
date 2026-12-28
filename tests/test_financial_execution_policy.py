from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api.routes import miniapp, wallets
from app.blockchain.adapters.evm import EthereumAdapter
from app.blockchain.adapters.solana import SolanaAdapter
from app.blockchain.adapters.tron import TronAdapter
from app.core import financial_execution
from app.core.config import Settings
from app.database.enums import AssetKind, CheckStatus, UserStatus
from app.services.check_service import CheckService
from app.services.fee_service import FeeService
from app.services.invoice_service import InvoiceService
from app.services.ledger_service import LedgerService
from app.services.transaction_service import TransactionService
from app.services.transfer_quote_service import TransferQuoteService


def test_financial_execution_policy_is_immutable_default_deny() -> None:
    assert financial_execution.FINANCIAL_EXECUTION_ENABLED is False
    with pytest.raises(financial_execution.FinancialExecutionDisabledError):
        financial_execution.assert_financial_execution_allowed("test")


def test_testnet_execution_is_disabled_by_default() -> None:
    settings = Settings(TELEGRAM_BOT_TOKEN="123456789:test")

    with pytest.raises(financial_execution.FinancialExecutionDisabledError):
        financial_execution.assert_testnet_execution_allowed(
            settings,
            network_key="tron_shasta",
            network_is_testnet=True,
            chain_id=None,
        )


def test_testnet_execution_requires_explicit_development_allowlist() -> None:
    settings = Settings(
        TELEGRAM_BOT_TOKEN="123456789:test",
        DEPLOYMENT_ENV="development",
        NETWORK_MODE="testnet",
        CUSTODIAL_ENABLED=True,
        TESTNET_FINANCIAL_EXECUTION_ENABLED=True,
        TESTNET_EXECUTION_NETWORKS="ethereum",
        RPC_ETHEREUM="https://ethereum-sepolia-rpc.publicnode.com",
    )

    financial_execution.assert_testnet_execution_allowed(
        settings,
        network_key="ethereum",
        network_is_testnet=True,
        chain_id=11155111,
    )
    with pytest.raises(financial_execution.FinancialExecutionDisabledError):
        financial_execution.assert_testnet_execution_allowed(
            settings,
            network_key="tron_shasta",
            network_is_testnet=True,
            chain_id=None,
        )
    with pytest.raises(financial_execution.FinancialExecutionDisabledError):
        financial_execution.assert_testnet_execution_allowed(
            settings,
            network_key="ethereum",
            network_is_testnet=False,
            chain_id=11155111,
        )


def test_testnet_execution_cannot_be_enabled_in_production() -> None:
    with pytest.raises(ValueError, match="development mode"):
        Settings(
            TELEGRAM_BOT_TOKEN="123456789:test",
            DEPLOYMENT_ENV="production",
            CUSTODIAL_ENABLED=True,
            TESTNET_FINANCIAL_EXECUTION_ENABLED=True,
            TESTNET_EXECUTION_NETWORKS="ethereum",
        )


def test_testnet_execution_rejects_unapproved_network_names() -> None:
    with pytest.raises(ValueError, match="unsupported network"):
        Settings(
            TELEGRAM_BOT_TOKEN="123456789:test",
            TESTNET_EXECUTION_NETWORKS="tron_mainnet",
        )


@pytest.mark.asyncio
async def test_custodial_withdrawal_is_blocked_before_validation_or_database() -> None:
    session = MagicMock()
    service = TransactionService(
        session,
        MagicMock(),
        MagicMock(),
        MagicMock(),
    )
    service.wallets = cast(Any, MagicMock())

    with pytest.raises(financial_execution.FinancialExecutionDisabledError):
        await service.create_and_broadcast(
            user_id=1,
            wallet=MagicMock(),
            network_key="ethereum",
            symbol="ETH",
            to_address="0x" + "1" * 40,
            amount=Decimal("1"),
            idempotency_key="withdrawal",
        )

    cast(Any, service.wallets).validate_financial_wallet.assert_not_called()
    session.add.assert_not_called()
    session.flush.assert_not_called()
    session.commit.assert_not_called()
    cast(Any, service.adapters).get.assert_not_called()


@pytest.mark.asyncio
async def test_miniapp_execution_route_blocks_before_opening_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_factory = MagicMock(side_effect=AssertionError("database must not open"))
    monkeypatch.setattr(miniapp, "SessionLocal", session_factory)
    body = miniapp.MiniAppTransferIn(
        wallet_id=1,
        amount=Decimal("1"),
        symbol="ETH",
        network_key="ethereum",
        idempotency_key="disabled",
        username="recipient",
    )

    with pytest.raises(miniapp.HTTPException) as error:
        await miniapp.miniapp_transfer(body, x_telegram_init_data="unused")

    assert error.value.status_code == 503
    session_factory.assert_not_called()


@pytest.mark.asyncio
async def test_legacy_withdrawal_route_only_creates_a_quote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wallet = SimpleNamespace(id=1, addresses=[])
    session = MagicMock(scalar=AsyncMock(return_value=wallet))
    quote = SimpleNamespace(id="quote-id")
    quote_service = MagicMock()
    quote_service.create_quote = AsyncMock(return_value=quote)
    quote_service.response = AsyncMock(return_value={"status": "quoted"})
    monkeypatch.setattr(wallets.WalletService, "validate_financial_wallet", MagicMock())
    monkeypatch.setattr(wallets, "get_redis", AsyncMock(return_value=object()))
    monkeypatch.setattr(wallets, "reject_init_data_replay", AsyncMock())
    monkeypatch.setattr(wallets, "AdapterRegistry", MagicMock())
    monkeypatch.setattr(wallets, "PriceService", MagicMock())
    monkeypatch.setattr(wallets, "TransferQuoteService", MagicMock(return_value=quote_service))
    body = wallets.WithdrawalIn(
        wallet_id=1,
        network_key="ethereum",
        symbol="ETH",
        to_address="0x" + "1" * 40,
        amount=Decimal("1"),
        idempotency_key="quote-only",
    )

    response = await wallets.create_withdrawal(
        body,
        session=session,
        settings=Settings(_env_file=None, TELEGRAM_BOT_TOKEN="123456789:test"),
        user=cast(Any, SimpleNamespace(id=1)),
    )

    assert response == {"status": "quoted"}
    quote_service.create_quote.assert_awaited_once()
    quote_service.response.assert_awaited_once_with(quote)


@pytest.mark.asyncio
async def test_ledger_invoice_and_fee_side_effects_are_blocked_before_database() -> None:
    session = MagicMock()
    ledger = LedgerService(session)

    with pytest.raises(financial_execution.FinancialExecutionDisabledError):
        await ledger.transfer(
            sender=MagicMock(),
            recipient=MagicMock(),
            network_key="ethereum",
            symbol="ETH",
            amount=Decimal("1"),
            on_chain_available=Decimal("10"),
        )
    with pytest.raises(financial_execution.FinancialExecutionDisabledError):
        await ledger.pay_invoice(
            payer=MagicMock(),
            payee=MagicMock(),
            network_id=1,
            symbol="ETH",
            amount=Decimal("1"),
            on_chain_available=Decimal("10"),
            check_reserved=Decimal("0"),
            invoice_code="invoice",
        )

    invoice = InvoiceService(session, MagicMock(), MagicMock())
    with pytest.raises(financial_execution.FinancialExecutionDisabledError):
        await invoice.pay(invoice=MagicMock(), payer=MagicMock())

    fee = FeeService(session, MagicMock())
    with pytest.raises(financial_execution.FinancialExecutionDisabledError):
        await fee.collect(
            payer=MagicMock(),
            network_key="ethereum",
            symbol="ETH",
            fee_amount=Decimal("1"),
            transfer_ref="transfer",
            on_chain_available=Decimal("10"),
        )

    session.execute.assert_not_called()
    session.add.assert_not_called()
    session.flush.assert_not_called()
    session.commit.assert_not_called()


@pytest.mark.asyncio
async def test_check_creation_claim_and_hold_updates_are_blocked() -> None:
    session = MagicMock()
    service = CheckService(
        session,
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
    )

    calls = (
        service.create(
            user=MagicMock(),
            wallet=MagicMock(),
            network_key="ethereum",
            symbol="ETH",
            amount=Decimal("1"),
        ),
        service.claim(check=MagicMock(), claimer=MagicMock()),
        service.update_amount(
            check=MagicMock(),
            user=MagicMock(),
            wallet=MagicMock(),
            amount=Decimal("2"),
        ),
        service.update_restrictions(
            check=MagicMock(),
            user_id=1,
            max_activations=2,
        ),
    )
    for call in calls:
        with pytest.raises(financial_execution.FinancialExecutionDisabledError):
            await call

    session.execute.assert_not_called()
    session.add.assert_not_called()
    session.commit.assert_not_called()


@pytest.mark.asyncio
async def test_check_cancellation_and_expiry_cleanup_remain_available() -> None:
    session = MagicMock()
    check = SimpleNamespace(
        id=1,
        creator_user_id=1,
        status=CheckStatus.ACTIVE,
    )
    session.scalar = AsyncMock(return_value=check)
    session.execute = AsyncMock(return_value=[])
    session.commit = AsyncMock()
    session.scalars = AsyncMock(return_value=[])
    service = CheckService(
        session,
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
    )

    assert await service.cancel(cast(Any, check), 1) is check
    assert await service.expire_due() == 0
    assert session.commit.await_count == 2


@pytest.mark.asyncio
async def test_direct_adapter_broadcasts_are_blocked_before_signing_or_io() -> None:
    evm = EthereumAdapter(
        "https://ethereum-sepolia-rpc.publicnode.com",
        chain_id=11155111,
    )
    solana = SolanaAdapter("https://api.devnet.solana.com")
    client_factory = MagicMock(side_effect=AssertionError("RPC must not start"))
    tron = TronAdapter(
        "https://api.shasta.trongrid.io",
        max_fee_sun=5_000_000,
        client_factory=client_factory,
    )
    on_signed = AsyncMock()

    broadcasts = (
        evm.send_transaction(
            private_key="not-a-key",
            to_address="0x" + "1" * 40,
            value=Decimal("1"),
        ),
        solana.send_transaction(
            private_key="not-a-key",
            to_address="11111111111111111111111111111111",
            value=Decimal("1"),
        ),
        tron.send_transaction(
            private_key="not-a-key",
            from_address="T-source",
            to_address="T-recipient",
            value=Decimal("1"),
            on_signed=on_signed,
        ),
    )
    for broadcast in broadcasts:
        with pytest.raises(financial_execution.FinancialExecutionDisabledError):
            await broadcast

    client_factory.assert_not_called()
    on_signed.assert_not_awaited()


@pytest.mark.asyncio
async def test_quote_create_and_retrieval_remain_ungated_and_read_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        financial_execution,
        "assert_financial_execution_allowed",
        lambda operation: pytest.fail(f"quote invoked execution policy: {operation}"),
    )
    settings = Settings(
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="testnet",
        RPC_ETHEREUM="https://ethereum-sepolia-rpc.publicnode.com",
    )
    session = MagicMock()
    session.scalar = AsyncMock(return_value=None)
    session.execute = AsyncMock(
        return_value=[(1, "ethereum", "USDT", Decimal("100"))]
    )
    session.scalars = AsyncMock(return_value=[])
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    network = SimpleNamespace(
        id=1,
        key="ethereum",
        network_family="evm",
        is_active=True,
        is_testnet=True,
        chain_id=11155111,
        native_symbol="ETH",
    )
    asset = SimpleNamespace(
        id=1,
        network_id=1,
        symbol="ETH",
        kind=AssetKind.NATIVE,
        decimals=18,
        contract_address=None,
        coingecko_id="ethereum",
    )
    fee_token = SimpleNamespace(
        id=2,
        network_id=1,
        symbol="USDT",
        kind=AssetKind.ERC20,
        decimals=6,
        contract_address="0x" + "2" * 40,
        coingecko_id="tether",
    )
    tokens = {"ETH": asset, "USDT": fee_token}
    wallet = SimpleNamespace(id=1)
    adapter = SimpleNamespace(
        validate_address=lambda address: address.lower(),
        get_token_balance=AsyncMock(return_value=Decimal("100")),
        send_transaction=AsyncMock(side_effect=AssertionError("quote must not broadcast")),
    )
    adapters = SimpleNamespace(get=MagicMock(return_value=adapter))

    class Prices:
        async def get_verified_usd_price_snapshot(self, price_id: str):
            from app.services.price_service import VerifiedPrice

            return VerifiedPrice(
                value_usd=Decimal("3000") if price_id == "ethereum" else Decimal("1"),
                source="unit-test",
                retrieved_at=datetime.now(UTC),
            )

    service = TransferQuoteService(
        session,
        settings,
        cast(Any, adapters),
        cast(Any, Prices()),
    )
    service_state = cast(Any, service)
    service_state.wallets.get_owned = AsyncMock(return_value=wallet)
    service_state.networks.get_by_key = AsyncMock(return_value=network)
    service_state.networks.get_token = AsyncMock(
        side_effect=lambda _network_id, symbol: tokens[symbol.upper()]
    )
    service_state.wallet_service.validate_financial_wallet = MagicMock(return_value=wallet)
    service_state.wallet_service.address_for_network = MagicMock(
        return_value="0x" + "1" * 40
    )
    service_state.transactions.estimate_withdrawal = AsyncMock(
        return_value=(
            network,
            asset,
            "0x" + "1" * 40,
            "0x" + "a" * 40,
            SimpleNamespace(
                estimated_fee_native=Decimal("0.005"),
                native_symbol="ETH",
            ),
        )
    )
    user = SimpleNamespace(id=1, status=UserStatus.ACTIVE)

    quote = await service.create_quote(
        user=cast(Any, user),
        wallet_id=1,
        operation_type="withdrawal",
        network_key="ethereum",
        symbol="ETH",
        amount=Decimal("0.02"),
        recipient_address="0x" + "a" * 40,
    )
    assert quote.status == "quoted"
    assert quote.estimated_network_fee == Decimal("0.005")
    service_state.transactions.estimate_withdrawal.assert_awaited_once()
    adapter.get_token_balance.assert_not_awaited()
    adapter.send_transaction.assert_not_awaited()

    session.scalar = AsyncMock(return_value=quote)

    async def get_model(model, _identity):
        if model.__name__ == "SupportedNetwork":
            return network
        if model.__name__ == "SupportedToken":
            return fee_token if _identity == fee_token.id else asset
        return None

    session.get = AsyncMock(side_effect=get_model)
    retrieved = await service.get_quote(quote_id=quote.id, user_id=1)
    assert retrieved is quote
    assert retrieved.expires_at > datetime.now(UTC)
    service_state.transactions.estimate_withdrawal.assert_awaited_once()
    adapter.get_token_balance.assert_not_awaited()
    session.execute.assert_awaited_once()
    adapter.send_transaction.assert_not_awaited()
