from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.blockchain.adapters.ethereum_mainnet_withdrawal import (
    EthereumMainnetWithdrawalAdapter,
)
from app.blockchain.services.registry import build_adapter
from app.core.config import Settings
from app.core.mainnet_networks import (
    EVM_MAINNET_NETWORKS,
    is_evm_mainnet_network,
)


@pytest.mark.parametrize(
    ("network_key", "rpc_key", "chain_id", "native_symbol"),
    (
        ("ethereum_mainnet", "ethereum", 1, "ETH"),
        ("bsc_mainnet", "bsc", 56, "BNB"),
        ("polygon_mainnet", "polygon", 137, "POL"),
    ),
)
def test_evm_mainnet_identity_requires_exact_network_chain_and_asset(
    network_key: str,
    rpc_key: str,
    chain_id: int,
    native_symbol: str,
) -> None:
    network = SimpleNamespace(
        key=network_key,
        network_family="evm",
        chain_id=chain_id,
        native_symbol=native_symbol,
        is_testnet=False,
    )

    assert EVM_MAINNET_NETWORKS[network_key] == (
        rpc_key,
        chain_id,
        native_symbol,
    )
    assert is_evm_mainnet_network(network)
    assert not is_evm_mainnet_network(
        SimpleNamespace(
            **{
                **vars(network),
                "chain_id": chain_id + 1,
            }
        )
    )
    assert not is_evm_mainnet_network(
        SimpleNamespace(
            **{
                **vars(network),
                "native_symbol": "ETH" if native_symbol != "ETH" else "BNB",
            }
        )
    )
    assert not is_evm_mainnet_network(
        SimpleNamespace(**{**vars(network), "is_testnet": True})
    )


@pytest.mark.parametrize(
    ("network_key", "chain_id", "native_symbol", "rpc_env"),
    (
        ("ethereum_mainnet", 1, "ETH", "ETHEREUM_MAINNET_RPC_URL"),
        ("bsc_mainnet", 56, "BNB", "BSC_MAINNET_RPC_URL"),
        ("polygon_mainnet", 137, "POL", "POLYGON_MAINNET_RPC_URL"),
    ),
)
def test_adapter_registry_builds_chain_specific_mainnet_adapter(
    network_key: str,
    chain_id: int,
    native_symbol: str,
    rpc_env: str,
) -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        **{rpc_env: "https://rpc.example"},
    )

    adapter = build_adapter(
        network_key,
        chain_id,
        native_symbol,
        settings,
    )

    assert isinstance(adapter, EthereumMainnetWithdrawalAdapter)
    assert adapter.network_key == network_key
    assert adapter.chain_id == chain_id
    assert adapter.native_symbol == native_symbol


@pytest.mark.parametrize(
    ("network_key", "chain_id", "native_symbol", "rpc_env"),
    (
        ("bsc_mainnet", 1, "BNB", "BSC_MAINNET_RPC_URL"),
        ("polygon_mainnet", 137, "BNB", "POLYGON_MAINNET_RPC_URL"),
    ),
)
def test_adapter_registry_rejects_mismatched_mainnet_identity(
    network_key: str,
    chain_id: int,
    native_symbol: str,
    rpc_env: str,
) -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        **{rpc_env: "https://rpc.example"},
    )

    with pytest.raises(ValueError, match="Invalid .* chain identity"):
        build_adapter(network_key, chain_id, native_symbol, settings)
