from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.core.config import Settings, get_settings
from app.database.enums import AssetKind
from app.database.models import SupportedNetwork, SupportedToken
from app.database.seed import MAINNET_NETWORKS, TESTNET_NETWORKS, seed_networks


def test_testnet_catalog_has_evm_and_solana() -> None:
    keys = {item["key"] for item in TESTNET_NETWORKS}
    assert {"ethereum", "bsc", "polygon", "arbitrum", "base", "solana"} <= keys
    ethereum = [item for item in TESTNET_NETWORKS if item["key"] == "ethereum"]
    assert all(item["chain_id"] != 1 for item in ethereum)
    # Sepolia ethereum is not chain 1
    eth = next(item for item in TESTNET_NETWORKS if item["key"] == "ethereum")
    assert eth["chain_id"] != 1


def test_tron_catalog_is_shasta_only_and_native_only() -> None:
    shasta = next(item for item in TESTNET_NETWORKS if item["key"] == "tron_shasta")
    assert shasta["network_family"] == "tron"
    assert shasta["chain_id"] is None
    assert shasta["is_testnet"] is True
    assert shasta["is_active"] is True
    assert [(token["symbol"], token["kind"].value) for token in shasta["tokens"]] == [
        ("TRX", "native")
    ]


def test_shasta_usdt_contract_stays_unconfigured_by_default() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="testnet",
    )
    assert settings.tron_shasta_usdt_contract == ""


@pytest.mark.asyncio
async def test_mainnet_seed_activates_supported_mainnet_assets() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="mainnet",
    )
    added: list[object] = []

    class SeedSession:
        async def scalar(self, _statement):
            del _statement
            return None

        async def scalars(self, _statement):
            del _statement
            return []

        def add(self, value) -> None:
            added.append(value)

        async def flush(self) -> None:
            return None

        async def commit(self) -> None:
            return None

    await seed_networks(SeedSession(), settings)

    networks = [item for item in added if isinstance(item, SupportedNetwork)]
    tokens = [item for item in added if isinstance(item, SupportedToken)]
    assert {item["key"] for item in MAINNET_NETWORKS} == {
        "ethereum_mainnet",
        "arbitrum_mainnet",
        "base_mainnet",
        "bsc_mainnet",
        "polygon_mainnet",
        "solana_mainnet",
        "tron_mainnet",
    }
    assert all(network.is_testnet is False and network.is_active for network in networks)
    assert any(
        token.symbol == "USDT"
        and token.contract_address == "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
        and token.is_active
        for token in tokens
    )
    assert any(token.kind == AssetKind.NATIVE and token.is_active for token in tokens)


@pytest.mark.asyncio
async def test_seed_networks_preserves_operator_route_configuration() -> None:
    network = SimpleNamespace(
        id=1,
        key="ethereum",
        name="Operator name",
        network_family="evm",
        chain_id=11155111,
        is_testnet=True,
        native_symbol="ETH",
        explorer_url="https://sepolia.etherscan.io",
        is_active=False,
        confirmations=12,
    )
    token = SimpleNamespace(
        id=10,
        network_id=1,
        symbol="USDT",
        name="Operator token",
        kind=AssetKind.ERC20,
        contract_address="0x" + "1" * 40,
        decimals=6,
        coingecko_id="tether",
        is_active=False,
    )

    class SeedSession:
        def __init__(self) -> None:
            self.networks = {"ethereum": network}
            self.tokens = {(1, "USDT"): token}
            self.next_id = 20

        async def scalar(self, statement):
            entity = statement.column_descriptions[0]["entity"]
            values = statement.compile().params
            if entity is SupportedNetwork:
                return self.networks.get(values["key_1"])
            return self.tokens.get((values["network_id_1"], values["symbol_1"]))

        def add(self, value) -> None:
            if isinstance(value, SupportedNetwork):
                value.id = self.next_id
                self.next_id += 1
                self.networks[value.key] = value
            elif isinstance(value, SupportedToken):
                value.id = self.next_id
                self.next_id += 1
                self.tokens[(value.network_id, value.symbol)] = value

        async def flush(self) -> None:
            return None

        async def commit(self) -> None:
            return None

    await seed_networks(SeedSession(), get_settings())

    assert network.is_active is False
    assert token.is_active is False
    assert token.contract_address == "0x" + "1" * 40
