from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace

from app.core.config import Settings
from app.services.balance_service import BalanceService
from app.services.mainnet_asset_registry import MainnetAssetRoute

_ADDRESS = "0x" + "44" * 20


class _Session:
    def __init__(self, network: SimpleNamespace) -> None:
        self.network = network

    async def scalars(self, statement: object) -> list[SimpleNamespace]:
        del statement
        return [self.network]


class _Networks:
    async def list_active(self, testnet: bool) -> list[SimpleNamespace]:
        del testnet
        return []


class _Redis:
    async def get(self, key: str) -> None:
        del key
        return None

    async def setex(self, key: str, ttl: int, value: str) -> None:
        del key, ttl, value


class _Prices:
    async def get_usd_prices(self, ids: list[str]) -> dict[str, Decimal]:
        return {
            price_id: Decimal("2000")
            for price_id in ids
            if price_id == "ethereum"
        } | {
            price_id: Decimal("1")
            for price_id in ids
            if price_id in {"tether", "usd-coin"}
        }


class _MainnetProvider:
    async def get_asset_balance(
        self,
        address: str,
        asset: MainnetAssetRoute,
    ) -> int:
        assert address == _ADDRESS
        return 10**asset.decimals


def _service(
    settings: Settings,
    *,
    network_key: str = "ethereum",
    chain_id: int = 11155111,
    is_testnet: bool = True,
) -> BalanceService:
    network = SimpleNamespace(
        id=1,
        key=network_key,
        network_family="evm",
        chain_id=chain_id,
        is_testnet=is_testnet,
        native_symbol={
            "ethereum": "ETH",
            "ethereum_mainnet": "ETH",
            "bsc_mainnet": "BNB",
            "polygon_mainnet": "POL",
        }.get(network_key, "ETH"),
        name={
            "ethereum": "Ethereum Sepolia",
            "ethereum_mainnet": "Ethereum Mainnet",
            "bsc_mainnet": "BNB Chain Mainnet",
            "polygon_mainnet": "Polygon Mainnet",
        }.get(network_key, "Ethereum Sepolia"),
    )
    service = BalanceService(
        _Session(network),  # type: ignore[arg-type]
        settings,
        None,  # type: ignore[arg-type]
        _Prices(),  # type: ignore[arg-type]
        _Redis(),  # type: ignore[arg-type]
        ethereum_mainnet_provider=_MainnetProvider(),
    )
    service.networks = _Networks()  # type: ignore[assignment]
    return service


def test_shared_balance_service_returns_mainnet_balances_separately() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ETHEREUM_MAINNET_USDT_CONTRACT="0x" + "11" * 20,
        ETHEREUM_MAINNET_USDC_CONTRACT="0x" + "22" * 20,
    )
    wallet = SimpleNamespace(
        network_id=None,
        asset_token_id=None,
        addresses=[SimpleNamespace(network_id=1, address=_ADDRESS)],
    )

    service = _service(
        settings,
        network_key="ethereum_mainnet",
        chain_id=1,
        is_testnet=False,
    )
    lines = asyncio.run(service.get_wallet_balances(wallet))  # type: ignore[arg-type]

    assert {(line.network_key, line.symbol) for line in lines} == {
        ("ethereum_mainnet", "ETH"),
        ("ethereum_mainnet", "USDT"),
        ("ethereum_mainnet", "USDC"),
    }
    assert all(line.network_name == "Ethereum Mainnet" for line in lines)
    assert all(line.amount == 1 for line in lines)
    assert all(line.usd is not None for line in lines)


def test_mainnet_network_record_uses_mainnet_balance_provider() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ETHEREUM_MAINNET_USDT_CONTRACT="0x" + "11" * 20,
        ETHEREUM_MAINNET_USDC_CONTRACT="0x" + "22" * 20,
    )
    service = _service(
        settings,
        network_key="ethereum_mainnet",
        chain_id=1,
        is_testnet=False,
    )
    wallet = SimpleNamespace(
        network_id=None,
        asset_token_id=None,
        addresses=[SimpleNamespace(network_id=1, address=_ADDRESS)],
    )

    lines = asyncio.run(service._ethereum_mainnet_lines(wallet))  # type: ignore[arg-type]

    assert {(line.network_key, line.symbol) for line in lines} == {
        ("ethereum_mainnet", "ETH"),
        ("ethereum_mainnet", "USDT"),
        ("ethereum_mainnet", "USDC"),
    }


def test_bsc_and_polygon_mainnet_balances_use_separate_provider_routes() -> None:
    for network_key, chain_id, native_symbol, rpc_key, contract_fields in (
        (
            "bsc_mainnet",
            56,
            "BNB",
            "bsc",
            {
                "BSC_MAINNET_USDT_CONTRACT": "0x" + "11" * 20,
                "BSC_MAINNET_USDC_CONTRACT": "0x" + "22" * 20,
            },
        ),
        (
            "polygon_mainnet",
            137,
            "POL",
            "polygon",
            {
                "POLYGON_MAINNET_USDT_CONTRACT": "0x" + "33" * 20,
                "POLYGON_MAINNET_USDC_CONTRACT": "0x" + "44" * 20,
            },
        ),
    ):
        settings = Settings(
            _env_file=None,
            TELEGRAM_BOT_TOKEN="123456789:test",
            **contract_fields,
        )
        service = _service(
            settings,
            network_key=network_key,
            chain_id=chain_id,
            is_testnet=False,
        )
        service._evm_mainnet_providers[rpc_key] = _MainnetProvider()
        wallet = SimpleNamespace(
            network_id=None,
            asset_token_id=None,
            addresses=[SimpleNamespace(network_id=1, address=_ADDRESS)],
        )

        lines = asyncio.run(
            service._evm_mainnet_lines(wallet)  # type: ignore[arg-type]
        )

        assert {(line.network_key, line.symbol) for line in lines} == {
            (network_key, native_symbol),
            (network_key, "USDT"),
            (network_key, "USDC"),
        }
        assert all(line.amount == 1 for line in lines)


def test_unconfigured_mainnet_rpc_does_not_make_mainnet_requests() -> None:
    settings = Settings(_env_file=None, TELEGRAM_BOT_TOKEN="123456789:test")
    wallet = SimpleNamespace(
        network_id=None,
        asset_token_id=None,
        addresses=[SimpleNamespace(network_id=1, address=_ADDRESS)],
    )
    service = _service(
        settings,
        network_key="ethereum_mainnet",
        chain_id=1,
        is_testnet=False,
    )
    service.ethereum_mainnet_provider = None

    lines = asyncio.run(service.get_wallet_balances(wallet))  # type: ignore[arg-type]

    assert lines == []


def test_balance_service_without_mainnet_setting_skips_optional_provider() -> None:
    settings = SimpleNamespace(is_testnet=True)
    service = _service(settings)  # type: ignore[arg-type]
    service.ethereum_mainnet_provider = None
    wallet = SimpleNamespace(
        network_id=10,
        asset_token_id=1,
        addresses=[SimpleNamespace(network_id=10, address="0xwallet")],
    )

    lines = asyncio.run(service.get_wallet_balances(wallet))  # type: ignore[arg-type]

    assert lines == []


def test_mainnet_balance_cache_is_scoped_to_token_contract() -> None:
    settings = Settings(_env_file=None, TELEGRAM_BOT_TOKEN="123456789:test")
    service = _service(settings)

    class _ContractBalanceProvider:
        async def get_asset_balance(
            self,
            address: str,
            asset: MainnetAssetRoute,
        ) -> int:
            assert address == _ADDRESS
            assert asset.contract_or_mint is not None
            return (
                1_000_000
                if asset.contract_or_mint.endswith("33" * 20)
                else 2_000_000
            )

    provider = _ContractBalanceProvider()
    service.ethereum_mainnet_provider = provider
    first_contract = MainnetAssetRoute(
        network_key="ethereum",
        symbol="USDT",
        kind="token",
        contract_or_mint="0x" + "33" * 20,
        decimals=6,
        minimum_withdrawal_base_units=None,
        minimum_deposit_base_units=None,
        fee_policy=None,
        confirmation_threshold=None,
        operational_status="disabled",
    )
    second_contract = MainnetAssetRoute(
        network_key="ethereum",
        symbol="USDT",
        kind="token",
        contract_or_mint="0x" + "44" * 20,
        decimals=6,
        minimum_withdrawal_base_units=None,
        minimum_deposit_base_units=None,
        fee_policy=None,
        confirmation_threshold=None,
        operational_status="disabled",
    )

    first_balance = asyncio.run(
        service._ethereum_mainnet_amount(
            provider,
            _ADDRESS,
            first_contract,
        )
    )
    second_balance = asyncio.run(
        service._ethereum_mainnet_amount(
            provider,
            _ADDRESS,
            second_contract,
        )
    )

    assert first_balance == Decimal("1")
    assert second_balance == Decimal("2")
