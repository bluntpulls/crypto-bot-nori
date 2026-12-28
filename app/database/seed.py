"""Seed supported networks and tokens for the active NETWORK_MODE."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.mainnet_networks import (
    SOLANA_MAINNET_CHAIN_ID,
    SOLANA_MAINNET_NETWORK_KEY,
)
from app.database.enums import AssetKind
from app.database.models import SupportedNetwork, SupportedToken

# Testnet NFT/token contracts vary; native assets always work.
# USDT/USDC on public testnets are optional — empty contract means native-only until configured.
TESTNET_NETWORKS = [
    {
        "key": "ethereum",
        "network_family": "evm",
        "name": "Ethereum Sepolia",
        "chain_id": 11155111,
        "native_symbol": "ETH",
        "explorer_url": "https://sepolia.etherscan.io",
        "tokens": [
            {
                "symbol": "ETH",
                "name": "Ether",
                "kind": AssetKind.NATIVE,
                "decimals": 18,
                "coingecko_id": "ethereum",
            },
            {
                "symbol": "USDT",
                "name": "Tether USD",
                "kind": AssetKind.ERC20,
                "decimals": 6,
                "contract_address": None,
                "coingecko_id": "tether",
            },
            {
                "symbol": "USDC",
                "name": "USD Coin",
                "kind": AssetKind.ERC20,
                "decimals": 6,
                "contract_address": "0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238",
                "coingecko_id": "usd-coin",
            },
        ],
    },
    {
        "key": "bsc",
        "network_family": "evm",
        "name": "BNB Smart Chain Testnet",
        "chain_id": 97,
        "native_symbol": "BNB",
        "explorer_url": "https://testnet.bscscan.com",
        "tokens": [
            {
                "symbol": "BNB",
                "name": "BNB",
                "kind": AssetKind.NATIVE,
                "decimals": 18,
                "coingecko_id": "binancecoin",
            },
            {
                "symbol": "USDT",
                "name": "Tether USD",
                "kind": AssetKind.ERC20,
                "decimals": 18,
                "contract_address": None,
                "coingecko_id": "tether",
            },
            {
                "symbol": "USDC",
                "name": "USD Coin",
                "kind": AssetKind.ERC20,
                "decimals": 18,
                "contract_address": None,
                "coingecko_id": "usd-coin",
            },
        ],
    },
    {
        "key": "polygon",
        "network_family": "evm",
        "name": "Polygon Amoy",
        "chain_id": 80002,
        "native_symbol": "POL",
        "explorer_url": "https://amoy.polygonscan.com",
        "tokens": [
            {
                "symbol": "POL",
                "name": "POL",
                "kind": AssetKind.NATIVE,
                "decimals": 18,
                "coingecko_id": "matic-network",
            },
            {
                "symbol": "USDT",
                "name": "Tether USD",
                "kind": AssetKind.ERC20,
                "decimals": 6,
                "contract_address": None,
                "coingecko_id": "tether",
            },
            {
                "symbol": "USDC",
                "name": "USD Coin",
                "kind": AssetKind.ERC20,
                "decimals": 6,
                "contract_address": "0x41E94Eb019C0762f9Bfcf9Fb1E58725BfB0e7582",
                "coingecko_id": "usd-coin",
            },
        ],
    },
    {
        "key": "arbitrum",
        "network_family": "evm",
        "name": "Arbitrum Sepolia",
        "chain_id": 421614,
        "native_symbol": "ETH",
        "explorer_url": "https://sepolia.arbiscan.io",
        "tokens": [
            {
                "symbol": "ETH",
                "name": "Ether",
                "kind": AssetKind.NATIVE,
                "decimals": 18,
                "coingecko_id": "ethereum",
            },
            {
                "symbol": "USDT",
                "name": "Tether USD",
                "kind": AssetKind.ERC20,
                "decimals": 6,
                "contract_address": None,
                "coingecko_id": "tether",
            },
            {
                "symbol": "USDC",
                "name": "USD Coin",
                "kind": AssetKind.ERC20,
                "decimals": 6,
                "contract_address": "0x75faf114eafb1BDbe2F0316DF893fd58CE46AA4d",
                "coingecko_id": "usd-coin",
            },
        ],
    },
    {
        "key": "base",
        "network_family": "evm",
        "name": "Base Sepolia",
        "chain_id": 84532,
        "native_symbol": "ETH",
        "explorer_url": "https://sepolia.basescan.org",
        "tokens": [
            {
                "symbol": "ETH",
                "name": "Ether",
                "kind": AssetKind.NATIVE,
                "decimals": 18,
                "coingecko_id": "ethereum",
            },
            {
                "symbol": "USDT",
                "name": "Tether USD",
                "kind": AssetKind.ERC20,
                "decimals": 6,
                "contract_address": None,
                "coingecko_id": "tether",
            },
            {
                "symbol": "USDC",
                "name": "USD Coin",
                "kind": AssetKind.ERC20,
                "decimals": 6,
                "contract_address": "0x036CbD53842c5426634e7929541eC2318f3dCF7e",
                "coingecko_id": "usd-coin",
            },
        ],
    },
    {
        "key": "solana",
        "network_family": "solana",
        "name": "Solana Devnet",
        "chain_id": 103,
        "native_symbol": "SOL",
        "explorer_url": "https://solscan.io/?cluster=devnet",
        "tokens": [
            {
                "symbol": "SOL",
                "name": "Solana",
                "kind": AssetKind.NATIVE,
                "decimals": 9,
                "coingecko_id": "solana",
            },
            {
                "symbol": "USDT",
                "name": "Tether USD",
                "kind": AssetKind.ERC20,
                "decimals": 6,
                "contract_address": None,
                "coingecko_id": "tether",
            },
            {
                "symbol": "USDC",
                "name": "USD Coin",
                "kind": AssetKind.SPL,
                "decimals": 6,
                "contract_address": "4zMMC9srt5Ri5X14GAgXhaHii3GnPAEERYPJgZJDncDU",
                "coingecko_id": "usd-coin",
            },
        ],
    },
    {
        "key": "tron_shasta",
        "network_family": "tron",
        "name": "TRON Shasta Testnet",
        "chain_id": None,
        "is_testnet": True,
        "is_active": True,
        "native_symbol": "TRX",
        "explorer_url": "https://shasta.tronscan.org",
        "tokens": [
            {
                "symbol": "TRX",
                "name": "TRX (Shasta testnet)",
                "kind": AssetKind.NATIVE,
                "decimals": 6,
            },
        ],
    },
]


def _mainnet_token(
    symbol: str,
    name: str,
    kind: AssetKind,
    decimals: int,
    coingecko_id: str,
    contract_address: str | None = None,
) -> dict:
    token = {
        "symbol": symbol,
        "name": name,
        "kind": kind,
        "decimals": decimals,
        "coingecko_id": coingecko_id,
        "is_active": kind == AssetKind.NATIVE or bool(contract_address),
    }
    if contract_address:
        token["contract_address"] = contract_address
    return token


MAINNET_NETWORKS = [
    {
        "key": "ethereum_mainnet",
        "network_family": "evm",
        "name": "Ethereum",
        "chain_id": 1,
        "is_testnet": False,
        "is_active": True,
        "native_symbol": "ETH",
        "explorer_url": "https://etherscan.io",
        "tokens": [
            _mainnet_token("ETH", "Ethereum", AssetKind.NATIVE, 18, "ethereum"),
            _mainnet_token(
                "USDT",
                "Tether USD",
                AssetKind.ERC20,
                6,
                "tether",
                "0xdac17f958d2ee523a2206206994597c13d831ec7",
            ),
            _mainnet_token(
                "USDC",
                "USD Coin",
                AssetKind.ERC20,
                6,
                "usd-coin",
                "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
            ),
        ],
    },
    {
        "key": "arbitrum_mainnet",
        "network_family": "evm",
        "name": "Arbitrum One",
        "chain_id": 42161,
        "is_testnet": False,
        "is_active": True,
        "native_symbol": "ETH",
        "explorer_url": "https://arbiscan.io",
        "tokens": [
            _mainnet_token("ETH", "Ethereum", AssetKind.NATIVE, 18, "ethereum"),
            _mainnet_token(
                "USDT",
                "Tether USD",
                AssetKind.ERC20,
                6,
                "tether",
                "0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9",
            ),
            _mainnet_token(
                "USDC",
                "USD Coin",
                AssetKind.ERC20,
                6,
                "usd-coin",
                "0xaf88d065e77c8cC2239327C5EDb3A432268e5831",
            ),
        ],
    },
    {
        "key": "base_mainnet",
        "network_family": "evm",
        "name": "Base",
        "chain_id": 8453,
        "is_testnet": False,
        "is_active": True,
        "native_symbol": "ETH",
        "explorer_url": "https://basescan.org",
        "tokens": [
            _mainnet_token("ETH", "Ethereum", AssetKind.NATIVE, 18, "ethereum"),
            _mainnet_token(
                "USDC",
                "USD Coin",
                AssetKind.ERC20,
                6,
                "usd-coin",
                "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
            ),
        ],
    },
    {
        "key": "bsc_mainnet",
        "network_family": "evm",
        "name": "BNB Smart Chain",
        "chain_id": 56,
        "is_testnet": False,
        "is_active": True,
        "native_symbol": "BNB",
        "explorer_url": "https://bscscan.com",
        "tokens": [
            _mainnet_token("BNB", "BNB", AssetKind.NATIVE, 18, "binancecoin"),
            _mainnet_token(
                "USDT",
                "Tether USD",
                AssetKind.ERC20,
                18,
                "tether",
                "0x55d398326f99059fF775485246999027B3197955",
            ),
        ],
    },
    {
        "key": "polygon_mainnet",
        "network_family": "evm",
        "name": "Polygon PoS",
        "chain_id": 137,
        "is_testnet": False,
        "is_active": True,
        "native_symbol": "POL",
        "explorer_url": "https://polygonscan.com",
        "tokens": [
            _mainnet_token("POL", "POL", AssetKind.NATIVE, 18, "polygon-ecosystem-token"),
            _mainnet_token(
                "USDT",
                "Tether USD",
                AssetKind.ERC20,
                6,
                "tether",
                "0xc2132D05D31c914a87C6611C10748AEb04B58e8F",
            ),
            _mainnet_token(
                "USDC",
                "USD Coin",
                AssetKind.ERC20,
                6,
                "usd-coin",
                "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",
            ),
        ],
    },
    {
        "key": SOLANA_MAINNET_NETWORK_KEY,
        "network_family": "solana",
        "name": "Solana",
        "chain_id": SOLANA_MAINNET_CHAIN_ID,
        "is_testnet": False,
        "is_active": True,
        "native_symbol": "SOL",
        "explorer_url": "https://solscan.io",
        "tokens": [
            _mainnet_token("SOL", "Solana", AssetKind.NATIVE, 9, "solana"),
        ],
    },
    {
        "key": "tron_mainnet",
        "network_family": "tron",
        "name": "TRON",
        "chain_id": None,
        "is_testnet": False,
        "is_active": True,
        "native_symbol": "TRX",
        "explorer_url": "https://tronscan.org",
        "tokens": [
            _mainnet_token("TRX", "TRON", AssetKind.NATIVE, 6, "tron"),
            _mainnet_token(
                "USDT",
                "Tether USD",
                AssetKind.TRC20,
                6,
                "tether",
                "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t",
            ),
        ],
    },
]


async def seed_networks(session: AsyncSession, settings: Settings) -> None:
    networks = TESTNET_NETWORKS if settings.is_testnet else MAINNET_NETWORKS
    for item in networks:
        tokens = [dict(token) for token in item["tokens"]]
        usdc_overrides = {
            "ethereum": settings.sepolia_usdc_contract,
            "arbitrum": settings.arbitrum_sepolia_usdc_contract,
            "base": settings.base_sepolia_usdc_contract,
            "polygon": settings.polygon_amoy_usdc_contract,
            "solana": settings.solana_devnet_usdc_mint,
        }
        usdt_overrides = {
            "ethereum": settings.sepolia_usdt_contract,
            "bsc": settings.bsc_testnet_usdt_contract,
        }
        if item["key"] in usdc_overrides and usdc_overrides[item["key"]].strip():
            for token in tokens:
                if token["symbol"] == "USDC":
                    token["contract_address"] = usdc_overrides[item["key"]].strip()
        if item["key"] in usdt_overrides and usdt_overrides[item["key"]].strip():
            for token in tokens:
                if token["symbol"] == "USDT":
                    token["contract_address"] = usdt_overrides[item["key"]].strip()
        if item["key"] == "bsc" and settings.bsc_testnet_usdc_contract.strip():
            for token in tokens:
                if token["symbol"] == "USDC":
                    token["contract_address"] = settings.bsc_testnet_usdc_contract.strip()
        if (
            item["key"] == "tron_shasta"
            and settings.tron_shasta_usdt_contract.strip()
        ):
            tokens.append(
                {
                    "symbol": "USDT",
                    "name": "Tether USD (Shasta testnet)",
                    "kind": AssetKind.TRC20,
                    "contract_address": settings.tron_shasta_usdt_contract.strip(),
                    "decimals": 6,
                    "coingecko_id": "tether",
                }
            )
        if item["key"] == SOLANA_MAINNET_NETWORK_KEY:
            for symbol, mint, decimals in (
                (
                    "USDT",
                    settings.solana_mainnet_usdt_mint,
                    settings.solana_mainnet_usdt_decimals,
                ),
                (
                    "USDC",
                    settings.solana_mainnet_usdc_mint,
                    settings.solana_mainnet_usdc_decimals,
                ),
            ):
                if mint and decimals is not None:
                    tokens.append(
                        {
                            "symbol": symbol,
                            "name": "Tether USD" if symbol == "USDT" else "USD Coin",
                            "kind": AssetKind.SPL,
                            "contract_address": mint,
                            "decimals": decimals,
                            "coingecko_id": "tether" if symbol == "USDT" else "usd-coin",
                            "is_active": True,
                        }
                    )
        mainnet_contract_overrides = {
            "ethereum_mainnet": {
                "USDC": settings.ethereum_mainnet_usdc_contract,
            },
            "bsc_mainnet": {
                "USDT": settings.bsc_mainnet_usdt_contract,
                "USDC": settings.bsc_mainnet_usdc_contract,
            },
            "polygon_mainnet": {
                "USDT": settings.polygon_mainnet_usdt_contract,
                "USDC": settings.polygon_mainnet_usdc_contract,
            },
            "arbitrum_mainnet": {
                "USDT": settings.arbitrum_mainnet_usdt_contract,
                "USDC": settings.arbitrum_mainnet_usdc_contract,
            },
            "base_mainnet": {
                "USDT": settings.base_mainnet_usdt_contract,
                "USDC": settings.base_mainnet_usdc_contract,
            },
        }
        for symbol, contract in mainnet_contract_overrides.get(item["key"], {}).items():
            contract = (contract or "").strip()
            if not contract:
                tokens = [token for token in tokens if token["symbol"] != symbol]
                continue
            found_token = False
            for token in tokens:
                if token["symbol"] == symbol:
                    token["contract_address"] = contract
                    token["is_active"] = True
                    found_token = True
            if not found_token:
                tokens.append(
                    _mainnet_token(
                        symbol,
                        "Tether USD" if symbol == "USDT" else "USD Coin",
                        AssetKind.ERC20,
                        18 if item["key"] == "bsc_mainnet" else 6,
                        "tether" if symbol == "USDT" else "usd-coin",
                        contract,
                    )
                )
        existing = await session.scalar(
            select(SupportedNetwork).where(SupportedNetwork.key == item["key"])
        )
        if existing is None:
            network = SupportedNetwork(
                key=item["key"],
                name=item["name"],
                network_family=item["network_family"],
                chain_id=item["chain_id"],
                is_testnet=item.get("is_testnet", settings.is_testnet),
                native_symbol=item["native_symbol"],
                explorer_url=item["explorer_url"],
                is_active=item.get("is_active", True),
                confirmations=settings.required_confirmations,
            )
            session.add(network)
            await session.flush()
        else:
            network = existing
            network.name = item["name"]
            network.network_family = item["network_family"]
            network.chain_id = item["chain_id"]
            network.is_testnet = item.get("is_testnet", settings.is_testnet)
            network.explorer_url = item["explorer_url"]
            if not settings.is_testnet:
                network.is_active = item.get("is_active", True)

        if not settings.is_testnet:
            existing_tokens = list(
                await session.scalars(
                    select(SupportedToken).where(
                        SupportedToken.network_id == network.id
                    )
                )
            )
            configured = {token["symbol"] for token in tokens}
            for existing_token in existing_tokens:
                if existing_token.symbol not in configured:
                    existing_token.is_active = False

        for token in tokens:
            found = await session.scalar(
                select(SupportedToken).where(
                    SupportedToken.network_id == network.id,
                    SupportedToken.symbol == token["symbol"],
                )
            )
            if found is None:
                session.add(
                    SupportedToken(
                        network_id=network.id,
                        symbol=token["symbol"],
                        name=token["name"],
                        kind=token["kind"],
                        contract_address=token.get("contract_address"),
                        decimals=token["decimals"],
                        coingecko_id=token.get("coingecko_id"),
                        is_active=token.get("is_active", True),
                    )
                )
            else:
                if token.get("contract_address") is not None:
                    found.contract_address = token["contract_address"]
                if token.get("decimals") is not None:
                    found.decimals = token["decimals"]
                found.kind = token["kind"]
                if token.get("coingecko_id") is not None:
                    found.coingecko_id = token["coingecko_id"]
                if "is_active" in token and (
                    not settings.is_testnet or found.contract_address
                ):
                    found.is_active = token["is_active"]
    await session.commit()
