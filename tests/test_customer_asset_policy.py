from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.bot.keyboards.menus import collect_check_assets
from app.core.config import Settings
from app.core.mainnet_asset_identity import (
    ETHEREUM_MAINNET_USDT_CONTRACT,
    SOLANA_MAINNET_USDT_MINT,
)
from app.core.tron_mainnet import TRON_MAINNET_USDT_CONTRACT
from app.database.enums import AssetKind, UserStatus
from app.services.check_service import CheckService
from app.services.customer_asset_policy import (
    is_customer_usdt_identity,
    is_supported_customer_usdt,
)
from app.services.transfer_quote_service import TransferQuoteService
from app.services.wallet_service import available_wallet_routes


def _network(
    *,
    network_id: int = 1,
    family: str = "evm",
    key: str = "ethereum",
    testnet: bool = True,
    chain_id: int | None = None,
) -> SimpleNamespace:
    mainnet_identity = {
        "ethereum_mainnet": (1, "ETH"),
        "bsc_mainnet": (56, "BNB"),
        "polygon_mainnet": (137, "POL"),
    }.get(key, (11155111, "ETH"))
    return SimpleNamespace(
        id=network_id,
        key=key,
        network_family=family,
        is_active=True,
        is_testnet=testnet,
        chain_id=chain_id if chain_id is not None else mainnet_identity[0],
        native_symbol=mainnet_identity[1],
    )


def _token(
    symbol: str,
    kind: AssetKind,
    *,
    contract: str | None,
    network_id: int = 1,
) -> SimpleNamespace:
    return SimpleNamespace(
        network_id=network_id,
        is_active=True,
        symbol=symbol,
        kind=kind,
        contract_address=contract,
        decimals=6,
    )


def test_testnet_customer_policy_allows_only_contract_usdt_tokens() -> None:
    network = _network()
    settings = SimpleNamespace(is_testnet=True)

    assert is_supported_customer_usdt(
        network,
        _token("USDT", AssetKind.ERC20, contract="0x" + "1" * 40),
        settings,
    )
    assert not is_supported_customer_usdt(
        network,
        _token("USDC", AssetKind.ERC20, contract="0x" + "2" * 40),
        settings,
    )
    assert not is_supported_customer_usdt(
        network,
        _token("ETH", AssetKind.NATIVE, contract=None),
        settings,
    )
    assert not is_supported_customer_usdt(
        network,
        _token("USDT", AssetKind.ERC20, contract=None),
        settings,
    )


def test_mainnet_customer_policy_requires_a_production_ready_route() -> None:
    contract = ETHEREUM_MAINNET_USDT_CONTRACT
    settings = SimpleNamespace(
        is_testnet=False,
        ethereum_mainnet_usdt_contract=contract,
        solana_mainnet_usdt_mint=None,
        solana_mainnet_usdt_decimals=None,
    )

    assert is_customer_usdt_identity(
        _network(testnet=False, key="ethereum_mainnet"),
        _token("USDT", AssetKind.ERC20, contract=contract),
        settings,
    )
    assert not is_supported_customer_usdt(
        _network(testnet=False, key="ethereum_mainnet"),
        _token("USDT", AssetKind.ERC20, contract=contract),
        settings,
    )
    assert not is_supported_customer_usdt(
        _network(testnet=False, key="ethereum_mainnet"),
        _token("USDT", AssetKind.ERC20, contract="0x" + "2" * 40),
        settings,
    )
    assert not is_supported_customer_usdt(
        _network(testnet=False, key="ethereum_mainnet"),
        _token("USDC", AssetKind.ERC20, contract="0x" + "3" * 40),
        settings,
    )
    assert not is_customer_usdt_identity(
        _network(testnet=False, key="ethereum_mainnet", chain_id=56),
        _token("USDT", AssetKind.ERC20, contract=contract),
        settings,
    )
    assert not is_supported_customer_usdt(
        _network(testnet=False, key="bsc_mainnet", network_id=2),
        _token("USDT", AssetKind.ERC20, contract=contract, network_id=2),
        SimpleNamespace(
            is_testnet=False,
            bsc_mainnet_usdt_contract=contract,
            ethereum_mainnet_usdt_contract=contract,
            solana_mainnet_usdt_mint=None,
            solana_mainnet_usdt_decimals=None,
        ),
    )


def test_wallet_selection_hides_mainnet_routes_until_production_ready() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="mainnet",
        SOLANA_MAINNET_RPC_URL="https://rpc.example",
        SOLANA_MAINNET_USDT_MINT=SOLANA_MAINNET_USDT_MINT,
        SOLANA_MAINNET_USDT_DECIMALS=6,
    )
    network = SimpleNamespace(
        id=1,
        key="solana_mainnet",
        name="Solana Mainnet",
        network_family="solana",
        chain_id=101,
        native_symbol="SOL",
        is_testnet=False,
        is_active=True,
        tokens=[
            _token(
                "USDT",
                AssetKind.SPL,
                contract=SOLANA_MAINNET_USDT_MINT,
            ),
        ],
    )

    class Adapter:
        @staticmethod
        def validate_address(address: str) -> str:
            return address

        async def get_balance(self, _address: str) -> int:
            return 0

        async def get_token_balance(self, _address: str, _contract: str) -> int:
            return 0

        async def estimate_fee(self, **_kwargs: object) -> object:
            return object()

        async def send_transaction(self, **_kwargs: object) -> object:
            return object()

    class Adapters:
        @staticmethod
        def get(*_args: object) -> Adapter:
            return Adapter()

    assert available_wallet_routes([network], settings, Adapters()) == []


def test_wallet_selection_does_not_expose_configured_ethereum_or_tron_routes() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="mainnet",
        ETHEREUM_MAINNET_RPC_URL="https://ethereum-primary.example",
        TRON_MAINNET_RPC_URL="https://api.trongrid.io",
        TRON_MAINNET_SECONDARY_RPC_URL="https://tron-secondary.example",
    )

    class Adapter:
        @staticmethod
        def validate_address(address: str) -> str:
            return address

        async def get_balance(self, _address: str) -> int:
            return 0

        async def get_token_balance(self, _address: str, _contract: str) -> int:
            return 0

        async def estimate_fee(self, **_kwargs: object) -> object:
            return object()

        async def send_transaction(self, **_kwargs: object) -> object:
            return object()

    class Adapters:
        @staticmethod
        def get(*_args: object) -> Adapter:
            return Adapter()

    ethereum = _network(
        network_id=11,
        key="ethereum_mainnet",
        testnet=False,
        chain_id=1,
    )
    ethereum.name = "Ethereum Mainnet"
    ethereum.native_symbol = "ETH"
    ethereum.tokens = [
        _token(
            "USDT",
            AssetKind.ERC20,
            contract=ETHEREUM_MAINNET_USDT_CONTRACT,
            network_id=ethereum.id,
        ),
    ]

    tron = _network(
        network_id=12,
        family="tron",
        key="tron_mainnet",
        testnet=False,
        chain_id=None,
    )
    tron.name = "TRON Mainnet"
    tron.native_symbol = "TRX"
    tron.tokens = [
        _token(
            "USDT",
            AssetKind.TRC20,
            contract=TRON_MAINNET_USDT_CONTRACT,
            network_id=tron.id,
        ),
    ]

    assert available_wallet_routes([ethereum, tron], settings, Adapters()) == []


def test_telegram_check_choices_include_only_the_approved_usdt_route() -> None:
    network = _network()
    network.name = "Ethereum Sepolia"
    network.tokens = [
        _token("USDT", AssetKind.ERC20, contract="0x" + "1" * 40),
        _token("USDC", AssetKind.ERC20, contract="0x" + "2" * 40),
        _token("ETH", AssetKind.NATIVE, contract=None),
    ]
    for token_id, token in enumerate(network.tokens, start=1):
        token.id = token_id
        token.network_id = network.id

    choices = collect_check_assets(
        [network],
        supported_route_ids={(network.id, network.tokens[0].id)},
    )

    assert choices == [("USDT", "ethereum", "Ethereum Sepolia")]


@pytest.mark.asyncio
async def test_transfer_quote_rejects_disabled_mainnet_usdt_route() -> None:
    service = object.__new__(TransferQuoteService)
    service.prices = object()
    service.transactions = object()
    service.settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="mainnet",
        SOLANA_MAINNET_RPC_URL="https://rpc.example",
        SOLANA_MAINNET_USDT_MINT=SOLANA_MAINNET_USDT_MINT,
        SOLANA_MAINNET_USDT_DECIMALS=6,
    )
    user = SimpleNamespace(id=1, status=UserStatus.ACTIVE)
    wallet = SimpleNamespace(id=2)
    network = SimpleNamespace(
        id=1,
        key="solana_mainnet",
        network_family="solana",
        chain_id=101,
        native_symbol="SOL",
        is_testnet=False,
        is_active=True,
    )
    token = _token(
        "USDT",
        AssetKind.SPL,
        contract=SOLANA_MAINNET_USDT_MINT,
    )

    async def get_owned(_wallet_id: int, _user_id: int) -> SimpleNamespace:
        return wallet

    async def get_network(_network_key: str) -> SimpleNamespace:
        return network

    async def get_token(_network_id: int, _symbol: str) -> SimpleNamespace:
        return token

    service.wallets = SimpleNamespace(get_owned=get_owned)
    service.wallet_service = SimpleNamespace(
        validate_financial_wallet=lambda _wallet, *, user_id: wallet,
    )
    service.networks = SimpleNamespace(
        get_by_key=get_network,
        get_token=get_token,
    )

    with pytest.raises(ValueError, match="Only configured USDT routes"):
        await service.create_quote(
            user=user,
            wallet_id=wallet.id,
            operation_type="withdrawal",
            network_key=network.key,
            symbol="USDT",
            amount=Decimal("100"),
            recipient_address="So11111111111111111111111111111111111111112",
        )


@pytest.mark.asyncio
async def test_payment_check_rejects_unready_solana_mainnet_usdt_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.services.check_service.financial_execution.assert_financial_execution_allowed",
        lambda _operation: None,
    )
    service = object.__new__(CheckService)
    service.settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="mainnet",
        SOLANA_MAINNET_USDT_MINT=SOLANA_MAINNET_USDT_MINT,
        SOLANA_MAINNET_USDT_DECIMALS=6,
    )
    network = SimpleNamespace(
        id=1,
        key="solana_mainnet",
        network_family="solana",
        chain_id=101,
        native_symbol="SOL",
        is_testnet=False,
        is_active=True,
    )
    token = _token(
        "USDT",
        AssetKind.SPL,
        contract=SOLANA_MAINNET_USDT_MINT,
    )

    async def get_network(_network_key: str) -> SimpleNamespace:
        return network

    async def get_token(_network_id: int, _symbol: str) -> SimpleNamespace:
        return token

    service.networks = SimpleNamespace(
        get_by_key=get_network,
        get_token=get_token,
    )

    with pytest.raises(ValueError, match="Доступны только настроенные маршруты USDT"):
        await service.create(
            user=SimpleNamespace(id=1),
            wallet=SimpleNamespace(id=2),
            network_key=network.key,
            symbol="USDT",
            amount=Decimal("1"),
        )
