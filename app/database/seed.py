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
                "contract_address": None,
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
                "contract_address": None,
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
                "contract_address": None,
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
                "contract_address": None,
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


MAINNET_NETWORKS = [
    {
        "key": SOLANA_MAINNET_NETWORK_KEY,
        "network_family": "solana",
        "name": "Solana Mainnet",
        "chain_id": SOLANA_MAINNET_CHAIN_ID,
        "is_testnet": False,
        "is_active": False,
        "native_symbol": "SOL",
        "explorer_url": "https://solscan.io",
        "tokens": [
            {
                "symbol": "SOL",
                "name": "Solana",
                "kind": AssetKind.NATIVE,
                "decimals": 9,
                "coingecko_id": "solana",
                "is_active": False,
            },
        ],
    },
]


async def seed_networks(session: AsyncSession, settings: Settings) -> None:
    networks = TESTNET_NETWORKS if settings.is_testnet else MAINNET_NETWORKS
    for item in networks:
        tokens = list(item["tokens"])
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
                            "name": "Configured Solana SPL token",
                            "kind": AssetKind.SPL,
                            "contract_address": mint,
                            "decimals": decimals,
                            "coingecko_id": "tether" if symbol == "USDT" else "usd-coin",
                            "is_active": False,
                        }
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
            if "is_active" in item:
                network.is_active = item["is_active"]

        if not settings.is_testnet:
            existing_tokens = list(
                await session.scalars(
                    select(SupportedToken).where(
                        SupportedToken.network_id == network.id
                    )
                )
            )
            for existing_token in existing_tokens:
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
                if "is_active" in token:
                    found.is_active = token["is_active"]
    await session.commit()
