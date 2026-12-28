from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql

from app.blockchain.adapters.base import FeeEstimate
from app.core.config import Settings
from app.database.enums import AssetKind, UserStatus
from app.services.fee_policy_service import (
    LEGACY_PLATFORM_FEE_USDT,
    FeePolicyService,
    FeeRuleIntegrityError,
    calculate_service_fee_usd,
    validate_fee_configuration,
)
from app.services.price_service import VerifiedPrice
from app.services.transfer_quote_service import (
    POLICY_VERSION,
    TransferQuoteIntegrityError,
    TransferQuoteService,
)


@pytest.mark.parametrize(
    ("amount", "percentage", "fixed", "minimum", "maximum", "expected"),
    [
        ("1000", "2", "0.5", "0", "25", "20.5"),
        ("100", "1", "0", "3", "25", "3"),
        ("2000", "2", "0", "0", "25", "25"),
    ],
)
def test_service_fee_usd_uses_percentage_fixed_minimum_and_maximum(
    amount: str,
    percentage: str,
    fixed: str,
    minimum: str,
    maximum: str,
    expected: str,
) -> None:
    fee = calculate_service_fee_usd(
        amount_usd=Decimal(amount),
        percentage_rate=Decimal(percentage),
        fixed_service_fee_usd=Decimal(fixed),
        minimum_service_fee_usd=Decimal(minimum),
        maximum_service_fee_usd=Decimal(maximum),
    )

    assert fee == Decimal(expected)


def test_disabled_rule_returns_zero_and_legacy_usdt_amount_is_fixed() -> None:
    fee = calculate_service_fee_usd(
        amount_usd=Decimal("1000"),
        percentage_rate=Decimal("2"),
        fixed_service_fee_usd=Decimal("1"),
        minimum_service_fee_usd=Decimal("2"),
        maximum_service_fee_usd=Decimal("25"),
        enabled=False,
    )
    session = SimpleNamespace(scalar=AsyncMock())
    policy = FeePolicyService(session)

    assert fee == Decimal("0")
    assert policy._legacy_policy("withdrawal").legacy_fee_amount_usdt == (
        LEGACY_PLATFORM_FEE_USDT
    )
    session.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_list_compatible_routes_compiles_with_token_outer_join() -> None:
    network = SimpleNamespace(id=3, name="Ethereum Sepolia", key="ethereum_sepolia")
    token = SimpleNamespace(id=7, symbol="ETH")

    async def compile_query(statement):
        statement.compile(dialect=postgresql.dialect())
        return SimpleNamespace(all=lambda: [(network, token)])

    session = SimpleNamespace(execute=AsyncMock(side_effect=compile_query))
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="testnet",
    )

    routes = await FeePolicyService(session).list_compatible_routes(settings)

    assert routes == [
        {
            "network_id": 3,
            "network": "Ethereum Sepolia",
            "network_key": "ethereum_sepolia",
            "asset_token_id": 7,
            "asset": "ETH",
            "transaction_types": ["withdrawal"],
        }
    ]


@pytest.mark.parametrize(
    ("percentage", "fixed", "minimum", "maximum"),
    [
        ("-0.01", "0", "0", "25"),
        ("2.000001", "0", "0", "25"),
        ("0", "26", "0", "25"),
        ("0", "0", "5", "4"),
        ("NaN", "0", "0", "25"),
    ],
)
def test_fee_rule_rejects_out_of_policy_values(
    percentage: str,
    fixed: str,
    minimum: str,
    maximum: str,
) -> None:
    with pytest.raises(ValueError):
        validate_fee_configuration(
            percentage_rate=Decimal(percentage),
            fixed_service_fee_usd=Decimal(fixed),
            minimum_service_fee_usd=Decimal(minimum),
            maximum_service_fee_usd=Decimal(maximum),
        )


@pytest.mark.asyncio
async def test_quote_policy_uses_one_persisted_rule_version() -> None:
    rule = SimpleNamespace(
        id=9,
        version=3,
        transaction_type="withdrawal",
        percentage_rate=Decimal("1.5"),
        fixed_service_fee_usd=Decimal("0.5"),
        minimum_service_fee_usd=Decimal("1"),
        maximum_service_fee_usd=Decimal("25"),
        enabled=True,
    )
    session = SimpleNamespace(scalar=AsyncMock(return_value=rule))

    policy = await FeePolicyService(session).quote_policy(
        network_id=2,
        asset_token_id=4,
        asset_symbol="ETH",
        transaction_type="withdrawal",
        amount_usd=Decimal("100"),
    )

    assert policy.service_fee_usd == Decimal("2.000000000000000000")
    assert policy.snapshot["rule_id"] == 9
    assert policy.snapshot["version"] == 3
    assert policy.snapshot["enabled"] is True
    session.scalar.assert_awaited_once()


@pytest.mark.asyncio
async def test_quote_policy_rejects_corrupted_persisted_rule() -> None:
    rule = SimpleNamespace(
        id=9,
        version=1,
        transaction_type="withdrawal",
        percentage_rate=Decimal("3"),
        fixed_service_fee_usd=Decimal("0"),
        minimum_service_fee_usd=Decimal("0"),
        maximum_service_fee_usd=Decimal("25"),
        enabled=True,
    )
    session = SimpleNamespace(scalar=AsyncMock(return_value=rule))

    with pytest.raises(FeeRuleIntegrityError):
        await FeePolicyService(session).quote_policy(
            network_id=2,
            asset_token_id=4,
            asset_symbol="ETH",
            transaction_type="withdrawal",
            amount_usd=Decimal("100"),
        )


def test_quote_snapshot_verifies_fee_calculation_and_converted_amount() -> None:
    snapshot = {
        "mode": "admin_rule",
        "rule_id": 9,
        "version": 3,
        "transaction_type": "withdrawal",
        "percentage_rate": "1.5",
        "fixed_service_fee_usd": "0.5",
        "minimum_service_fee_usd": "1",
        "maximum_service_fee_usd": "25",
        "enabled": True,
        "computed_service_fee_usd": "2",
        "service_fee_usd": "2",
        "service_fee_amount": "2",
        "fee_asset_price_usd": "1",
    }
    quote = SimpleNamespace(
        operation_type="withdrawal",
        amount_usd=Decimal("100"),
        platform_fee_usd=Decimal("2"),
        price_provenance={
            "prices": {"platform_fee": {"price_usd": "1"}},
        },
    )

    TransferQuoteService._validate_fee_policy_snapshot(
        quote=quote,
        token=SimpleNamespace(symbol="ETH"),
        fee_token=SimpleNamespace(symbol="USDT", decimals=6),
        fee_amount=Decimal("2"),
        fee_policy=snapshot,
    )
    with pytest.raises(TransferQuoteIntegrityError):
        TransferQuoteService._validate_fee_policy_snapshot(
            quote=quote,
            token=SimpleNamespace(symbol="ETH"),
            fee_token=SimpleNamespace(symbol="USDT", decimals=6),
            fee_amount=Decimal("1.99"),
            fee_policy=snapshot,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("asset_symbol", "rule", "expected_fee", "expected_mode"),
    [
        ("ETH", SimpleNamespace(
            id=9,
            version=3,
            transaction_type="withdrawal",
            percentage_rate=Decimal("2"),
            fixed_service_fee_usd=Decimal("0"),
            minimum_service_fee_usd=Decimal("0"),
            maximum_service_fee_usd=Decimal("25"),
            enabled=True,
        ), Decimal("1.2"), "admin_rule"),
        ("ETH", None, Decimal("20"), "legacy_fixed_usdt"),
        ("USDT", None, Decimal("20"), "legacy_fixed_usdt"),
    ],
)
async def test_new_withdrawal_quotes_apply_custom_rules_and_preserve_usdt(
    asset_symbol: str,
    rule: SimpleNamespace | None,
    expected_fee: Decimal,
    expected_mode: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import Settings

    network = SimpleNamespace(
        id=1,
        key="ethereum",
        name="Ethereum testnet",
        chain_id=11155111,
        network_family="evm",
        is_testnet=True,
        is_active=True,
        native_symbol="ETH",
    )
    eth = SimpleNamespace(
        id=10,
        network_id=1,
        symbol="ETH",
        kind=AssetKind.NATIVE,
        contract_address=None,
        decimals=18,
        coingecko_id="ethereum",
        is_active=True,
    )
    usdt = SimpleNamespace(
        id=11,
        network_id=1,
        symbol="USDT",
        kind=AssetKind.ERC20,
        contract_address="0x" + "2" * 40,
        decimals=6,
        coingecko_id="tether",
        is_active=True,
    )
    asset = eth if asset_symbol == "ETH" else usdt
    wallet = SimpleNamespace(id=2, user_id=1)
    user = SimpleNamespace(id=1, status=UserStatus.ACTIVE)

    class Prices:
        async def get_verified_usd_price_snapshot(self, price_id: str):
            value = Decimal("3000") if price_id == "ethereum" else Decimal("1")
            return VerifiedPrice(value, "mocked-verified-price", datetime.now(UTC))

    session = SimpleNamespace(
        scalar=AsyncMock(
            side_effect=[
                rule if asset_symbol != "USDT" else None,
                None,
                None,
            ]
        ),
        add=lambda _value: None,
        flush=AsyncMock(),
        commit=AsyncMock(),
        refresh=AsyncMock(),
        get=AsyncMock(side_effect=[network, asset, usdt, eth]),
    )
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="testnet",
        PRICE_MAX_AGE_SECONDS=300,
    )
    adapter = SimpleNamespace(validate_address=lambda address: address.lower())
    adapters = SimpleNamespace(get=lambda *_args, **_kwargs: adapter)
    service = TransferQuoteService(session, settings, adapters, Prices())
    service.wallets = SimpleNamespace(get_owned=AsyncMock(return_value=wallet))
    service.wallet_service = SimpleNamespace(
        validate_financial_wallet=lambda owned, user_id: owned,
        address_for_network=lambda _wallet, _network_id: "0x" + "1" * 40,
    )
    service.networks = SimpleNamespace(
        get_by_key=AsyncMock(return_value=network),
        get_token=AsyncMock(
            side_effect=lambda _network_id, symbol: (
                usdt if symbol == "USDT" else eth
            )
        ),
    )
    service.transactions.estimate_withdrawal = AsyncMock(
        return_value=(
            network,
            asset,
            "0x" + "1" * 40,
            "0x" + "a" * 40,
            FeeEstimate(
                gas_limit=21_000,
                max_fee_per_gas_wei=2_000_000_000,
                max_priority_fee_per_gas_wei=1_000_000_000,
                estimated_fee_native=Decimal("0.005"),
                native_symbol="ETH",
            ),
        )
    )
    service._available_fee_balance = AsyncMock(
        return_value=(Decimal("100"), Decimal("0"), ["mocked_balance"])
    )
    monkeypatch.setattr(
        "app.services.financial_ledger_service.FinancialLedgerService.wallet_account_balances",
        AsyncMock(return_value=[("ethereum", "USDT", Decimal("100"))]),
    )

    quote = await service.create_quote(
        user=user,
        wallet_id=wallet.id,
        operation_type="withdrawal",
        network_key=network.key,
        symbol=asset_symbol,
        amount=Decimal("60") if asset_symbol == "USDT" else Decimal("0.02"),
        recipient_address="0x" + "A" * 40,
    )

    assert quote.platform_fee_amount == expected_fee
    assert quote.price_provenance["fee_policy"]["mode"] == expected_mode
    if asset_symbol == "USDT":
        session.scalar.assert_not_awaited()
    else:
        session.scalar.assert_awaited_once()
    response = await service.response(quote)
    assert response["service_fee"]["amount"] == format(
        expected_fee.quantize(Decimal("0.000001")), "f"
    )
    assert response["total_cost_usd"] == (
        "76.200000000000000000"
        if expected_mode == "admin_rule"
        else "95.000000000000000000"
    )


@pytest.mark.asyncio
async def test_expired_quote_idempotency_key_is_reused_without_mutating_quote() -> None:
    quote = SimpleNamespace(
        id="expired-quote",
        user_id=1,
        idempotency_key="same-key",
        wallet_id=2,
        operation_type="withdrawal",
        network_id=3,
        asset_token_id=4,
        recipient_address="0xrecipient",
        recipient_user_id=None,
        recipient_wallet_id=None,
        amount=Decimal("1"),
        policy_version=POLICY_VERSION,
        status="expired",
        expires_at=datetime.now(UTC) - timedelta(seconds=1),
    )
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=quote),
        flush=AsyncMock(),
    )
    service = object.__new__(TransferQuoteService)
    service.session = session

    result = await service._find_idempotent_quote(
        user_id=1,
        wallet_id=2,
        operation_type="withdrawal",
        network_id=3,
        asset_token_id=4,
        recipient_address="0xrecipient",
        recipient_user_id=None,
        recipient_wallet_id=None,
        amount=Decimal("1"),
        idempotency_key="same-key",
    )

    assert result is None
    assert quote.idempotency_key == "same-key"
    session.flush.assert_awaited_once()
