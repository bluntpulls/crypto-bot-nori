"""Application settings. Secrets come only from environment / .env."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    bot_token: str = Field(alias="BOT_TOKEN")
    admin_ids: str = Field(default="", alias="ADMIN_IDS")
    api_auth_token: str = Field(default="change-me", alias="API_AUTH_TOKEN")

    network_mode: Literal["testnet", "mainnet"] = Field(default="testnet", alias="NETWORK_MODE")
    custodial_enabled: bool = Field(default=False, alias="CUSTODIAL_ENABLED")

    database_url: str = Field(
        default="postgresql+asyncpg://wallet:wallet@localhost:5432/wallet_bot",
        alias="DATABASE_URL",
    )
    redis_url: str = Field(default="redis://localhost:6379/0", alias="REDIS_URL")

    encryption_key: str = Field(default="", alias="ENCRYPTION_KEY")

    rpc_ethereum: str = Field(default="", alias="RPC_ETHEREUM")
    rpc_bsc: str = Field(default="", alias="RPC_BSC")
    rpc_polygon: str = Field(default="", alias="RPC_POLYGON")
    rpc_arbitrum: str = Field(default="", alias="RPC_ARBITRUM")
    rpc_base: str = Field(default="", alias="RPC_BASE")
    rpc_solana: str = Field(
        default="https://api.mainnet-beta.solana.com",
        alias="RPC_SOLANA",
    )

    price_api_url: str = Field(default="https://api.coingecko.com/api/v3", alias="PRICE_API_URL")
    price_api_key: str = Field(default="", alias="PRICE_API_KEY")

    withdrawal_daily_limit: float = Field(default=1000, alias="WITHDRAWAL_DAILY_LIMIT")
    withdrawal_per_tx_limit: float = Field(default=500, alias="WITHDRAWAL_PER_TX_LIMIT")
    # Platform fee on transfers (Telegram + on-chain). Goes to fee collector's ledger.
    transfer_fee_usd: float = Field(default=1.5, alias="TRANSFER_FEE_USD")
    fee_collector_telegram_id: int = Field(default=0, alias="FEE_COLLECTOR_TELEGRAM_ID")
    new_address_cooldown_seconds: int = Field(default=300, alias="NEW_ADDRESS_COOLDOWN_SECONDS")
    required_confirmations: int = Field(default=3, alias="REQUIRED_CONFIRMATIONS")
    balance_cache_ttl_seconds: int = Field(default=30, alias="BALANCE_CACHE_TTL_SECONDS")
    rate_limit_per_minute: int = Field(default=30, alias="RATE_LIMIT_PER_MINUTE")

    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    miniapp_url: str = Field(default="", alias="MINIAPP_URL")
    bot_username: str = Field(default="asdsadadsdasdsdbot", alias="BOT_USERNAME")
    # Set at bot startup from getMe.supports_inline_queries (BotFather Inline Mode).
    supports_inline_queries: bool = Field(default=False)

    # Optional sticker file_ids (after first send, Telegram caches them)
    sticker_welcome: str = Field(default="", alias="STICKER_WELCOME")
    sticker_deposit: str = Field(default="", alias="STICKER_DEPOSIT")
    sticker_success: str = Field(default="", alias="STICKER_SUCCESS")
    sticker_wallet: str = Field(default="", alias="STICKER_WALLET")

    ce_wallet: str = Field(default="", alias="CE_WALLET")
    ce_deposit: str = Field(default="", alias="CE_DEPOSIT")
    ce_withdraw: str = Field(default="", alias="CE_WITHDRAW")
    ce_history: str = Field(default="", alias="CE_HISTORY")
    ce_settings: str = Field(default="", alias="CE_SETTINGS")
    ce_check: str = Field(default="", alias="CE_CHECK")
    ce_back: str = Field(default="", alias="CE_BACK")
    ce_ok: str = Field(default="", alias="CE_OK")
    ce_wait: str = Field(default="", alias="CE_WAIT")
    ce_fail: str = Field(default="", alias="CE_FAIL")
    ce_open_app: str = Field(default="", alias="CE_OPEN_APP")
    ce_refresh: str = Field(default="", alias="CE_REFRESH")
    ce_assets: str = Field(default="", alias="CE_ASSETS")
    ce_address: str = Field(default="", alias="CE_ADDRESS")
    ce_fire: str = Field(default="", alias="CE_FIRE")
    ce_star: str = Field(default="", alias="CE_STAR")
    ce_exchange: str = Field(default="", alias="CE_EXCHANGE")
    ce_checks: str = Field(default="", alias="CE_CHECKS")
    ce_copy: str = Field(default="", alias="CE_COPY")
    ce_qr: str = Field(default="", alias="CE_QR")
    ce_warn: str = Field(default="", alias="CE_WARN")
    ce_usdt: str = Field(default="", alias="CE_USDT")
    ce_usdc: str = Field(default="", alias="CE_USDC")
    ce_sol: str = Field(default="", alias="CE_SOL")
    ce_eth: str = Field(default="", alias="CE_ETH")
    ce_bnb: str = Field(default="", alias="CE_BNB")
    ce_matic: str = Field(default="", alias="CE_MATIC")
    ce_net_ethereum: str = Field(default="", alias="CE_NET_ETHEREUM")
    ce_net_bsc: str = Field(default="", alias="CE_NET_BSC")
    ce_net_polygon: str = Field(default="", alias="CE_NET_POLYGON")
    ce_net_arbitrum: str = Field(default="", alias="CE_NET_ARBITRUM")
    ce_net_base: str = Field(default="", alias="CE_NET_BASE")
    ce_net_solana: str = Field(default="", alias="CE_NET_SOLANA")
    ce_create_check: str = Field(default="", alias="CE_CREATE_CHECK")
    ce_my_checks: str = Field(default="", alias="CE_MY_CHECKS")
    ce_privacy: str = Field(default="", alias="CE_PRIVACY")
    ce_invite: str = Field(default="", alias="CE_INVITE")
    ce_magic: str = Field(default="", alias="CE_MAGIC")

    @field_validator("network_mode", mode="before")
    @classmethod
    def _normalize_mode(cls, value: object) -> object:
        if isinstance(value, str):
            return value.lower().strip()
        return value

    @property
    def admin_id_set(self) -> set[int]:
        if not self.admin_ids.strip():
            return set()
        return {int(part.strip()) for part in self.admin_ids.split(",") if part.strip()}

    @property
    def fee_collector_id(self) -> int | None:
        """Telegram id that receives platform transfer fees (ledger)."""
        if self.fee_collector_telegram_id:
            return int(self.fee_collector_telegram_id)
        ids = sorted(self.admin_id_set)
        return ids[0] if ids else None

    @property
    def is_testnet(self) -> bool:
        return self.network_mode == "testnet"

    def rpc_for(self, network_key: str) -> str:
        mapping = {
            "ethereum": self.rpc_ethereum,
            "bsc": self.rpc_bsc,
            "polygon": self.rpc_polygon,
            "arbitrum": self.rpc_arbitrum,
            "base": self.rpc_base,
            "solana": self.rpc_solana,
        }
        url = mapping.get(network_key, "")
        if not url:
            raise ValueError(f"RPC URL for {network_key} is not configured")
        return url


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
