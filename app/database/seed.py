"""Seed supported networks and tokens for the active NETWORK_MODE."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.database.enums import AssetKind
from app.database.models import SupportedNetwork, SupportedToken

# Testnet NFT/token contracts vary; native assets always work.
# USDT/USDC on public testnets are optional — empty contract means native-only until configured.
TESTNET_NETWORKS = [
    {
        "key": "ethereum",
        "name": "Ethereum Sepolia",
        "chain_id": 11155111,
        "native_symbol": "ETH",
        "explorer_url": "https://sepolia.etherscan.io",
        "tokens": [
            {"symbol": "ETH", "name": "Ether", "kind": AssetKind.NATIVE, "decimals": 18, "coingecko_id": "ethereum"},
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
                "contract_address": None,
                "coingecko_id": "usd-coin",
            },
        ],
    },
    {
        "key": "bsc",
        "name": "BNB Smart Chain Testnet",
        "chain_id": 97,
        "native_symbol": "BNB",
        "explorer_url": "https://testnet.bscscan.com",
        "tokens": [
            {"symbol": "BNB", "name": "BNB", "kind": AssetKind.NATIVE, "decimals": 18, "coingecko_id": "binancecoin"},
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
        "name": "Polygon Amoy",
        "chain_id": 80002,
        "native_symbol": "POL",
        "explorer_url": "https://amoy.polygonscan.com",
        "tokens": [
            {"symbol": "POL", "name": "POL", "kind": AssetKind.NATIVE, "decimals": 18, "coingecko_id": "matic-network"},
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
                "contract_address": None,
                "coingecko_id": "usd-coin",
            },
        ],
    },
    {
        "key": "arbitrum",
        "name": "Arbitrum Sepolia",
        "chain_id": 421614,
        "native_symbol": "ETH",
        "explorer_url": "https://sepolia.arbiscan.io",
        "tokens": [
            {"symbol": "ETH", "name": "Ether", "kind": AssetKind.NATIVE, "decimals": 18, "coingecko_id": "ethereum"},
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
                "contract_address": None,
                "coingecko_id": "usd-coin",
            },
        ],
    },
    {
        "key": "base",
        "name": "Base Sepolia",
        "chain_id": 84532,
        "native_symbol": "ETH",
        "explorer_url": "https://sepolia.basescan.org",
        "tokens": [
            {"symbol": "ETH", "name": "Ether", "kind": AssetKind.NATIVE, "decimals": 18, "coingecko_id": "ethereum"},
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
                "contract_address": None,
                "coingecko_id": "usd-coin",
            },
        ],
    },
    {
        "key": "solana",
        "name": "Solana Devnet",
        "chain_id": 103,
        "native_symbol": "SOL",
        "explorer_url": "https://solscan.io/?cluster=devnet",
        "tokens": [
            {"symbol": "SOL", "name": "Solana", "kind": AssetKind.NATIVE, "decimals": 9, "coingecko_id": "solana"},
            {
                "symbol": "USDT",
                "name": "Tether USD",
                "kind": AssetKind.ERC20,
                "decimals": 6,
                "contract_address": None,
                "coingecko_id": "tether",
            },
        ],
    },
]

MAINNET_NETWORKS = [
    {
        "key": "ethereum",
        "name": "Ethereum",
        "chain_id": 1,
        "native_symbol": "ETH",
        "explorer_url": "https://etherscan.io",
        "tokens": [
            {"symbol": "ETH", "name": "Ether", "kind": AssetKind.NATIVE, "decimals": 18, "coingecko_id": "ethereum"},
            {
                "symbol": "USDT",
                "name": "Tether USD",
                "kind": AssetKind.ERC20,
                "decimals": 6,
                "contract_address": "0xdAC17F958D2ee523a2206206994597C13D831ec7",
                "coingecko_id": "tether",
            },
            {
                "symbol": "USDC",
                "name": "USD Coin",
                "kind": AssetKind.ERC20,
                "decimals": 6,
                "contract_address": "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
                "coingecko_id": "usd-coin",
            },
        ],
    },
    {
        "key": "bsc",
        "name": "BNB Smart Chain",
        "chain_id": 56,
        "native_symbol": "BNB",
        "explorer_url": "https://bscscan.com",
        "tokens": [
            {"symbol": "BNB", "name": "BNB", "kind": AssetKind.NATIVE, "decimals": 18, "coingecko_id": "binancecoin"},
            {
                "symbol": "USDT",
                "name": "Tether USD",
                "kind": AssetKind.ERC20,
                "decimals": 18,
                "contract_address": "0x55d398326f99059fF775485246999027B3197955",
                "coingecko_id": "tether",
            },
            {
                "symbol": "USDC",
                "name": "USD Coin",
                "kind": AssetKind.ERC20,
                "decimals": 18,
                "contract_address": "0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d",
                "coingecko_id": "usd-coin",
            },
        ],
    },
    {
        "key": "polygon",
        "name": "Polygon",
        "chain_id": 137,
        "native_symbol": "POL",
        "explorer_url": "https://polygonscan.com",
        "tokens": [
            {"symbol": "POL", "name": "POL", "kind": AssetKind.NATIVE, "decimals": 18, "coingecko_id": "matic-network"},
            {
                "symbol": "USDT",
                "name": "Tether USD",
                "kind": AssetKind.ERC20,
                "decimals": 6,
                "contract_address": "0xc2132D05D31c914a87C6611C10748AEb04B58e8F",
                "coingecko_id": "tether",
            },
            {
                "symbol": "USDC",
                "name": "USD Coin",
                "kind": AssetKind.ERC20,
                "decimals": 6,
                "contract_address": "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",
                "coingecko_id": "usd-coin",
            },
        ],
    },
    {
        "key": "arbitrum",
        "name": "Arbitrum One",
        "chain_id": 42161,
        "native_symbol": "ETH",
        "explorer_url": "https://arbiscan.io",
        "tokens": [
            {"symbol": "ETH", "name": "Ether", "kind": AssetKind.NATIVE, "decimals": 18, "coingecko_id": "ethereum"},
            {
                "symbol": "USDT",
                "name": "Tether USD",
                "kind": AssetKind.ERC20,
                "decimals": 6,
                "contract_address": "0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9",
                "coingecko_id": "tether",
            },
            {
                "symbol": "USDC",
                "name": "USD Coin",
                "kind": AssetKind.ERC20,
                "decimals": 6,
                "contract_address": "0xaf88d065e77c8cC2239327C5EDb3A432268e5831",
                "coingecko_id": "usd-coin",
            },
        ],
    },
    {
        "key": "base",
        "name": "Base",
        "chain_id": 8453,
        "native_symbol": "ETH",
        "explorer_url": "https://basescan.org",
        "tokens": [
            {"symbol": "ETH", "name": "Ether", "kind": AssetKind.NATIVE, "decimals": 18, "coingecko_id": "ethereum"},
            {
                "symbol": "USDC",
                "name": "USD Coin",
                "kind": AssetKind.ERC20,
                "decimals": 6,
                "contract_address": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
                "coingecko_id": "usd-coin",
            },
        ],
    },
    {
        "key": "solana",
        "name": "Solana",
        "chain_id": 101,
        "native_symbol": "SOL",
        "explorer_url": "https://solscan.io",
        "tokens": [
            {"symbol": "SOL", "name": "Solana", "kind": AssetKind.NATIVE, "decimals": 9, "coingecko_id": "solana"},
            {
                "symbol": "USDT",
                "name": "Tether USD (Solana)",
                "kind": AssetKind.ERC20,
                "decimals": 6,
                "contract_address": "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",
                "coingecko_id": "tether",
            },
            {
                "symbol": "USDC",
                "name": "USD Coin (Solana)",
                "kind": AssetKind.ERC20,
                "decimals": 6,
                "contract_address": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
                "coingecko_id": "usd-coin",
            },
        ],
    },
]


async def seed_networks(session: AsyncSession, settings: Settings) -> None:
    catalog = TESTNET_NETWORKS if settings.is_testnet else MAINNET_NETWORKS
    for item in catalog:
        existing = await session.scalar(
            select(SupportedNetwork).where(SupportedNetwork.key == item["key"])
        )
        if existing is None:
            network = SupportedNetwork(
                key=item["key"],
                name=item["name"],
                chain_id=item["chain_id"],
                is_testnet=settings.is_testnet,
                native_symbol=item["native_symbol"],
                explorer_url=item["explorer_url"],
                is_active=True,
                confirmations=settings.required_confirmations,
            )
            session.add(network)
            await session.flush()
        else:
            network = existing
            network.name = item["name"]
            network.chain_id = item["chain_id"]
            network.is_testnet = settings.is_testnet
            network.explorer_url = item["explorer_url"]
            network.is_active = True

        for token in item["tokens"]:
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
                        is_active=True,
                    )
                )
            else:
                found.contract_address = token.get("contract_address")
                found.decimals = token["decimals"]
                found.kind = token["kind"]
                found.coingecko_id = token.get("coingecko_id")
                found.is_active = True
    await session.commit()
