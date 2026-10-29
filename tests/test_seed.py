from __future__ import annotations

from app.database.seed import MAINNET_NETWORKS, TESTNET_NETWORKS


def test_testnet_catalog_has_evm_and_solana() -> None:
    keys = {item["key"] for item in TESTNET_NETWORKS}
    assert {"ethereum", "bsc", "polygon", "arbitrum", "base", "solana"} <= keys
    assert all(item["chain_id"] != 1 or item["key"] != "ethereum" for item in TESTNET_NETWORKS if item["key"] == "ethereum")
    # Sepolia ethereum is not chain 1
    eth = next(item for item in TESTNET_NETWORKS if item["key"] == "ethereum")
    assert eth["chain_id"] != 1


def test_mainnet_has_usdt_on_ethereum_and_solana() -> None:
    eth = next(item for item in MAINNET_NETWORKS if item["key"] == "ethereum")
    usdt = next(token for token in eth["tokens"] if token["symbol"] == "USDT")
    assert usdt["contract_address"]
    assert usdt["contract_address"].startswith("0x")
    sol = next(item for item in MAINNET_NETWORKS if item["key"] == "solana")
    sol_usdt = next(token for token in sol["tokens"] if token["symbol"] == "USDT")
    assert sol_usdt["contract_address"] == "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
