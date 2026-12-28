"""Application settings. Secrets come only from environment / .env."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

import base58
from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.mainnet_asset_identity import (
    ETHEREUM_MAINNET_USDT_CONTRACT,
    SOLANA_MAINNET_USDT_DECIMALS,
    SOLANA_MAINNET_USDT_MINT,
)
from app.core.rpc_policy import assert_testnet_rpc_endpoint
from app.core.tron_mainnet import (
    TRON_MAINNET_NETWORK_KEY,
    TRON_MAINNET_USDT_CONTRACT,
    TRON_MAINNET_USDT_DECIMALS,
)
from app.services.tron_wallet import validate_tron_address


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    bot_token: SecretStr = Field(alias="TELEGRAM_BOT_TOKEN")
    admin_ids: str = Field(default="", alias="ADMIN_IDS")
    internal_api_token: str = Field(default="", alias="INTERNAL_API_TOKEN")
    operator_api_token: str = Field(default="", alias="OPERATOR_API_TOKEN")
    operator_panel_token: str = Field(default="", alias="OPERATOR_PANEL_TOKEN")
    telegram_init_data_max_age_seconds: int = Field(
        default=300,
        alias="TELEGRAM_INIT_DATA_MAX_AGE_SECONDS",
    )
    max_wallets_per_user: int = Field(default=20, alias="MAX_WALLETS_PER_USER")
    wallet_create_cooldown_seconds: int = Field(default=60, alias="WALLET_CREATE_COOLDOWN_SECONDS")
    wallet_create_rate_limit: int = Field(default=5, alias="WALLET_CREATE_RATE_LIMIT")
    max_wallet_creations_per_day: int = Field(default=20, alias="MAX_WALLET_CREATIONS_PER_DAY")

    network_mode: Literal["testnet", "mainnet"] = Field(default="mainnet", alias="NETWORK_MODE")
    custodial_enabled: bool = Field(default=True, alias="CUSTODIAL_ENABLED")
    financial_execution_enabled: bool = Field(
        default=True,
        alias="FINANCIAL_EXECUTION_ENABLED",
    )
    mainnet_broadcast_enabled: bool = Field(
        default=True,
        alias="MAINNET_BROADCAST_ENABLED",
    )
    testnet_financial_execution_enabled: bool = Field(
        default=False,
        alias="TESTNET_FINANCIAL_EXECUTION_ENABLED",
    )
    testnet_execution_networks: str = Field(
        default="",
        alias="TESTNET_EXECUTION_NETWORKS",
    )
    treasury_signing_enabled: bool = Field(
        default=False,
        alias="TREASURY_SIGNING_ENABLED",
    )
    treasury_signing_mode: Literal["disabled", "external_signer", "hsm", "kms"] = Field(
        default="disabled",
        alias="TREASURY_SIGNING_MODE",
    )
    treasury_signing_authorization_audience: str = Field(
        default="",
        alias="TREASURY_SIGNING_AUTHORIZATION_AUDIENCE",
    )
    deployment_environment: Literal["development", "production"] = Field(
        default="development",
        alias="DEPLOYMENT_ENV",
    )

    database_url: str = Field(
        default="",
        alias="DATABASE_URL",
    )
    redis_url: str = Field(default="", alias="REDIS_URL")
    operations_alerts_enabled: bool = Field(
        default=False,
        alias="OPERATIONS_ALERTS_ENABLED",
    )
    operations_monitor_poll_interval_seconds: int = Field(
        default=30,
        ge=5,
        le=3600,
        alias="OPERATIONS_MONITOR_POLL_INTERVAL_SECONDS",
    )
    operations_alert_rate_limit_seconds: int = Field(
        default=300,
        ge=30,
        le=86400,
        alias="OPERATIONS_ALERT_RATE_LIMIT_SECONDS",
    )

    encryption_key: str = Field(default="", alias="ENCRYPTION_KEY")
    encryption_key_previous: str = Field(default="", alias="ENCRYPTION_KEY_PREVIOUS")

    rpc_ethereum: str = Field(default="", alias="RPC_ETHEREUM")
    rpc_bsc: str = Field(default="", alias="RPC_BSC")
    rpc_polygon: str = Field(default="", alias="RPC_POLYGON")
    rpc_arbitrum: str = Field(default="", alias="RPC_ARBITRUM")
    rpc_base: str = Field(default="", alias="RPC_BASE")
    tron_shasta_rpc_url: str = Field(default="", alias="TRON_SHASTA_RPC_URL")
    tron_shasta_usdt_contract: str = Field(
        default="",
        alias="TRON_SHASTA_USDT_CONTRACT",
    )
    sepolia_usdc_contract: str = Field(
        default="0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238",
        alias="SEPOLIA_USDC_CONTRACT",
    )
    arbitrum_sepolia_usdc_contract: str = Field(
        default="0x75faf114eafb1BDbe2F0316DF893fd58CE46AA4d",
        alias="ARBITRUM_SEPOLIA_USDC_CONTRACT",
    )
    base_sepolia_usdc_contract: str = Field(
        default="0x036CbD53842c5426634e7929541eC2318f3dCF7e",
        alias="BASE_SEPOLIA_USDC_CONTRACT",
    )
    polygon_amoy_usdc_contract: str = Field(
        default="0x41E94Eb019C0762f9Bfcf9Fb1E58725BfB0e7582",
        alias="POLYGON_AMOY_USDC_CONTRACT",
    )
    solana_devnet_usdc_mint: str = Field(
        default="4zMMC9srt5Ri5X14GAgXhaHii3GnPAEERYPJgZJDncDU",
        alias="SOLANA_DEVNET_USDC_MINT",
    )
    sepolia_usdt_contract: str = Field(default="", alias="SEPOLIA_USDT_CONTRACT")
    bsc_testnet_usdt_contract: str = Field(default="", alias="BSC_TESTNET_USDT_CONTRACT")
    bsc_testnet_usdc_contract: str = Field(default="", alias="BSC_TESTNET_USDC_CONTRACT")
    tron_max_fee_sun: int = Field(default=5_000_000, ge=1, le=100_000_000, alias="TRON_MAX_FEE_SUN")
    tron_mainnet_rpc_url: str = Field(default="", alias="TRON_MAINNET_RPC_URL")
    tron_mainnet_api_key: SecretStr = Field(
        default=SecretStr(""),
        alias="TRON_MAINNET_API_KEY",
    )
    tron_mainnet_secondary_rpc_url: str = Field(
        default="",
        alias="TRON_MAINNET_SECONDARY_RPC_URL",
    )
    tron_mainnet_secondary_api_key: SecretStr = Field(
        default=SecretStr(""),
        alias="TRON_MAINNET_SECONDARY_API_KEY",
    )
    tron_mainnet_primary_provider_id: str = Field(
        default="",
        alias="TRON_MAINNET_PRIMARY_PROVIDER_ID",
    )
    tron_mainnet_secondary_provider_id: str = Field(
        default="",
        alias="TRON_MAINNET_SECONDARY_PROVIDER_ID",
    )
    ethereum_mainnet_rpc_url: SecretStr = Field(
        default=SecretStr(""),
        alias="ETHEREUM_MAINNET_RPC_URL",
    )
    ethereum_mainnet_secondary_rpc_url: SecretStr = Field(
        default=SecretStr(""),
        alias="ETHEREUM_MAINNET_SECONDARY_RPC_URL",
    )
    ethereum_signing_service_url: str = Field(
        default="",
        alias="ETHEREUM_SIGNING_SERVICE_URL",
    )
    ethereum_signing_service_token: SecretStr = Field(
        default=SecretStr(""),
        alias="ETHEREUM_SIGNING_SERVICE_TOKEN",
    )
    ethereum_signing_service_timeout_seconds: float = Field(
        default=10.0,
        ge=0.5,
        le=30.0,
        alias="ETHEREUM_SIGNING_SERVICE_TIMEOUT_SECONDS",
    )
    evm_mainnet_signing_service_url: str = Field(
        default="",
        alias="EVM_MAINNET_SIGNING_SERVICE_URL",
    )
    evm_mainnet_signing_service_token: SecretStr = Field(
        default=SecretStr(""),
        alias="EVM_MAINNET_SIGNING_SERVICE_TOKEN",
    )
    evm_mainnet_signing_service_timeout_seconds: float = Field(
        default=10.0,
        ge=0.5,
        le=30.0,
        alias="EVM_MAINNET_SIGNING_SERVICE_TIMEOUT_SECONDS",
    )
    ethereum_withdrawal_drop_timeout_seconds: int = Field(
        default=3600,
        ge=60,
        le=86400,
        alias="ETHEREUM_WITHDRAWAL_DROP_TIMEOUT_SECONDS",
    )
    ethereum_withdrawal_recovery_max_scan_blocks: int = Field(
        default=10000,
        ge=1,
        le=100000,
        alias="ETHEREUM_WITHDRAWAL_RECOVERY_MAX_SCAN_BLOCKS",
    )
    bsc_mainnet_rpc_url: SecretStr = Field(
        default=SecretStr(""),
        alias="BSC_MAINNET_RPC_URL",
    )
    bsc_mainnet_secondary_rpc_url: SecretStr = Field(
        default=SecretStr(""),
        alias="BSC_MAINNET_SECONDARY_RPC_URL",
    )
    polygon_mainnet_rpc_url: SecretStr = Field(
        default=SecretStr(""),
        alias="POLYGON_MAINNET_RPC_URL",
    )
    polygon_mainnet_secondary_rpc_url: SecretStr = Field(
        default=SecretStr(""),
        alias="POLYGON_MAINNET_SECONDARY_RPC_URL",
    )
    arbitrum_mainnet_rpc_url: SecretStr = Field(
        default=SecretStr(""),
        alias="ARBITRUM_MAINNET_RPC_URL",
    )
    arbitrum_mainnet_secondary_rpc_url: SecretStr = Field(
        default=SecretStr(""),
        alias="ARBITRUM_MAINNET_SECONDARY_RPC_URL",
    )
    base_mainnet_rpc_url: SecretStr = Field(
        default=SecretStr(""),
        alias="BASE_MAINNET_RPC_URL",
    )
    base_mainnet_secondary_rpc_url: SecretStr = Field(
        default=SecretStr(""),
        alias="BASE_MAINNET_SECONDARY_RPC_URL",
    )
    solana_mainnet_rpc_url: SecretStr = Field(
        default=SecretStr(""),
        alias="SOLANA_MAINNET_RPC_URL",
    )
    solana_mainnet_secondary_rpc_url: SecretStr = Field(
        default=SecretStr(""),
        alias="SOLANA_MAINNET_SECONDARY_RPC_URL",
    )
    solana_mainnet_usdt_mint: str = Field(
        default="Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",
        alias="SOLANA_MAINNET_USDT_MINT",
    )
    solana_mainnet_usdt_decimals: int | None = Field(
        default=6,
        ge=0,
        le=18,
        alias="SOLANA_MAINNET_USDT_DECIMALS",
    )
    solana_mainnet_usdc_mint: str = Field(
        default="EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
        alias="SOLANA_MAINNET_USDC_MINT",
    )
    solana_mainnet_usdc_decimals: int | None = Field(
        default=6,
        ge=0,
        le=18,
        alias="SOLANA_MAINNET_USDC_DECIMALS",
    )
    mainnet_rpc_timeout_seconds: float = Field(
        default=10.0,
        ge=0.5,
        le=30.0,
        alias="MAINNET_RPC_TIMEOUT_SECONDS",
    )
    mainnet_rpc_max_retries: int = Field(
        default=2,
        ge=0,
        le=3,
        alias="MAINNET_RPC_MAX_RETRIES",
    )
    ethereum_mainnet_usdt_contract: str = Field(
        default=ETHEREUM_MAINNET_USDT_CONTRACT,
        alias="ETHEREUM_MAINNET_USDT_CONTRACT",
    )
    ethereum_mainnet_usdc_contract: str = Field(
        default="0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
        alias="ETHEREUM_MAINNET_USDC_CONTRACT",
    )
    bsc_mainnet_usdt_contract: str = Field(
        default="0x55d398326f99059fF775485246999027B3197955",
        alias="BSC_MAINNET_USDT_CONTRACT",
    )
    bsc_mainnet_usdc_contract: str = Field(
        default="",
        alias="BSC_MAINNET_USDC_CONTRACT",
    )
    polygon_mainnet_usdt_contract: str = Field(
        default="0xc2132D05D31c914a87C6611C10748AEb04B58e8F",
        alias="POLYGON_MAINNET_USDT_CONTRACT",
    )
    polygon_mainnet_usdc_contract: str = Field(
        default="0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",
        alias="POLYGON_MAINNET_USDC_CONTRACT",
    )
    arbitrum_mainnet_usdt_contract: str = Field(
        default="0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9",
        alias="ARBITRUM_MAINNET_USDT_CONTRACT",
    )
    arbitrum_mainnet_usdc_contract: str = Field(
        default="0xaf88d065e77c8cC2239327C5EDb3A432268e5831",
        alias="ARBITRUM_MAINNET_USDC_CONTRACT",
    )
    base_mainnet_usdt_contract: str = Field(
        default="",
        alias="BASE_MAINNET_USDT_CONTRACT",
    )
    base_mainnet_usdc_contract: str = Field(
        default="0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
        alias="BASE_MAINNET_USDC_CONTRACT",
    )
    treasury_tron_mainnet_address: str = Field(
        default="",
        alias="TREASURY_TRON_MAINNET_ADDRESS",
    )
    treasury_tron_network_key: str = Field(
        default=TRON_MAINNET_NETWORK_KEY,
        alias="TREASURY_TRON_NETWORK_KEY",
    )
    treasury_tron_mainnet_usdt_contract: str = Field(
        default=TRON_MAINNET_USDT_CONTRACT,
        alias="TREASURY_TRON_MAINNET_USDT_CONTRACT",
    )
    treasury_tron_mainnet_usdt_decimals: int = Field(
        default=TRON_MAINNET_USDT_DECIMALS,
        alias="TREASURY_TRON_MAINNET_USDT_DECIMALS",
    )
    treasury_infrastructure_version: str = Field(
        default="",
        alias="TREASURY_INFRASTRUCTURE_VERSION",
    )
    treasury_signer_provider_id: str = Field(
        default="",
        alias="TREASURY_SIGNER_PROVIDER_ID",
    )
    treasury_signer_id: str = Field(default="", alias="TREASURY_SIGNER_ID")
    treasury_aws_kms_region: str = Field(
        default="",
        alias="TREASURY_AWS_KMS_REGION",
    )
    treasury_aws_kms_key_arn: str = Field(
        default="",
        alias="TREASURY_AWS_KMS_KEY_ARN",
    )
    treasury_signer_endpoint: str = Field(
        default="",
        alias="TREASURY_SIGNER_ENDPOINT",
    )
    treasury_signer_credentials_ref: str = Field(
        default="",
        alias="TREASURY_SIGNER_CREDENTIALS_REF",
    )
    treasury_signer_request_timeout_seconds: float = Field(
        default=5.0,
        alias="TREASURY_SIGNER_REQUEST_TIMEOUT_SECONDS",
    )
    treasury_signer_max_retries: int = Field(
        default=0,
        alias="TREASURY_SIGNER_MAX_RETRIES",
    )
    treasury_broadcaster_provider_id: str = Field(
        default="",
        alias="TREASURY_BROADCASTER_PROVIDER_ID",
    )
    treasury_broadcaster_endpoint: str = Field(
        default="",
        alias="TREASURY_BROADCASTER_ENDPOINT",
    )
    treasury_broadcaster_credentials_ref: str = Field(
        default="",
        alias="TREASURY_BROADCASTER_CREDENTIALS_REF",
    )
    treasury_broadcaster_request_timeout_seconds: float = Field(
        default=10.0,
        alias="TREASURY_BROADCASTER_REQUEST_TIMEOUT_SECONDS",
    )
    treasury_broadcaster_max_retries: int = Field(
        default=0,
        alias="TREASURY_BROADCASTER_MAX_RETRIES",
    )
    tron_mainnet_liquidity_max_age_seconds: int = Field(
        default=300,
        alias="TRON_MAINNET_LIQUIDITY_MAX_AGE_SECONDS",
    )
    tron_mainnet_health_max_age_seconds: int = Field(
        default=300,
        alias="TRON_MAINNET_HEALTH_MAX_AGE_SECONDS",
    )
    tron_mainnet_request_timeout_seconds: float = Field(
        default=10.0,
        ge=0.5,
        le=30.0,
        alias="TRON_MAINNET_REQUEST_TIMEOUT_SECONDS",
    )
    tron_mainnet_max_retries: int = Field(
        default=2,
        ge=0,
        le=3,
        alias="TRON_MAINNET_MAX_RETRIES",
    )
    tron_withdrawal_max_fee_sun: int = Field(
        default=0,
        ge=0,
        le=100_000_000_000,
        alias="TRON_WITHDRAWAL_MAX_FEE_SUN",
    )
    tron_withdrawal_resource_max_age_seconds: int = Field(
        default=30,
        ge=1,
        le=3600,
        alias="TRON_WITHDRAWAL_RESOURCE_MAX_AGE_SECONDS",
    )
    tron_withdrawal_reconciliation_enabled: bool = Field(
        default=False,
        alias="TRON_WITHDRAWAL_RECONCILIATION_ENABLED",
    )
    tron_withdrawal_reconciliation_poll_interval_seconds: int = Field(
        default=15,
        ge=1,
        le=3600,
        alias="TRON_WITHDRAWAL_RECONCILIATION_POLL_INTERVAL_SECONDS",
    )
    tron_deposit_worker_enabled: bool = Field(
        default=False,
        alias="TRON_DEPOSIT_WORKER_ENABLED",
    )
    tron_deposit_poll_interval_seconds: int = Field(
        default=15,
        ge=1,
        le=3600,
        alias="TRON_DEPOSIT_POLL_INTERVAL_SECONDS",
    )
    tron_deposit_initial_block: int = Field(
        default=0,
        ge=0,
        alias="TRON_DEPOSIT_INITIAL_BLOCK",
    )
    tron_deposit_scan_batch_blocks: int = Field(
        default=100,
        ge=1,
        le=1000,
        alias="TRON_DEPOSIT_SCAN_BATCH_BLOCKS",
    )
    tron_deposit_transaction_page_size: int = Field(
        default=100,
        ge=1,
        le=1000,
        alias="TRON_DEPOSIT_TRANSACTION_PAGE_SIZE",
    )
    tron_deposit_max_batches_per_address: int = Field(
        default=10,
        ge=1,
        le=100,
        alias="TRON_DEPOSIT_MAX_BATCHES_PER_ADDRESS",
    )
    tron_deposit_backoff_base_seconds: int = Field(
        default=2,
        ge=1,
        le=300,
        alias="TRON_DEPOSIT_BACKOFF_BASE_SECONDS",
    )
    tron_deposit_backoff_max_seconds: int = Field(
        default=300,
        ge=1,
        le=3600,
        alias="TRON_DEPOSIT_BACKOFF_MAX_SECONDS",
    )
    tron_deposit_health_max_age_seconds: int = Field(
        default=300,
        ge=30,
        le=86400,
        alias="TRON_DEPOSIT_HEALTH_MAX_AGE_SECONDS",
    )
    treasury_bingx_reconciliation_enabled: bool = Field(
        default=False,
        alias="TREASURY_BINGX_RECONCILIATION_ENABLED",
    )
    treasury_bingx_reconciliation_poll_interval_seconds: int = Field(
        default=60,
        ge=5,
        le=3600,
        alias="TREASURY_BINGX_RECONCILIATION_POLL_INTERVAL_SECONDS",
    )
    bingx_deposit_history_enabled: bool = Field(
        default=False,
        alias="BINGX_DEPOSIT_HISTORY_ENABLED",
    )
    bingx_api_key: SecretStr = Field(default=SecretStr(""), alias="BINGX_API_KEY")
    bingx_api_secret: SecretStr = Field(
        default=SecretStr(""),
        alias="BINGX_API_SECRET",
    )
    bingx_recv_window_ms: int = Field(
        default=5000,
        ge=1,
        le=60000,
        alias="BINGX_RECV_WINDOW_MS",
    )
    treasury_chain_reconciliation_enabled: bool = Field(
        default=False,
        alias="TREASURY_CHAIN_RECONCILIATION_ENABLED",
    )
    treasury_chain_reconciliation_poll_interval_seconds: int = Field(
        default=15,
        ge=1,
        le=3600,
        alias="TREASURY_CHAIN_RECONCILIATION_POLL_INTERVAL_SECONDS",
    )
    treasury_outbox_recovery_enabled: bool = Field(
        default=False,
        alias="TREASURY_OUTBOX_RECOVERY_ENABLED",
    )
    treasury_outbox_recovery_poll_interval_seconds: int = Field(
        default=15,
        ge=1,
        le=3600,
        alias="TREASURY_OUTBOX_RECOVERY_POLL_INTERVAL_SECONDS",
    )
    treasury_payout_processing_enabled: bool = Field(
        default=False,
        alias="TREASURY_PAYOUT_PROCESSING_ENABLED",
    )
    treasury_signing_recovery_enabled: bool = Field(
        default=False,
        alias="TREASURY_SIGNING_RECOVERY_ENABLED",
    )
    treasury_broadcast_recovery_enabled: bool = Field(
        default=False,
        alias="TREASURY_BROADCAST_RECOVERY_ENABLED",
    )
    treasury_clearing_reconciliation_enabled: bool = Field(
        default=False,
        alias="TREASURY_CLEARING_RECONCILIATION_ENABLED",
    )
    treasury_clearing_reconciliation_poll_interval_seconds: int = Field(
        default=30,
        ge=1,
        le=3600,
        alias="TREASURY_CLEARING_RECONCILIATION_POLL_INTERVAL_SECONDS",
    )
    treasury_outbox_release_enabled: bool = Field(
        default=False,
        alias="TREASURY_OUTBOX_RELEASE_ENABLED",
    )
    treasury_worker_health_max_age_seconds: int = Field(
        default=300,
        ge=30,
        le=86400,
        alias="TREASURY_WORKER_HEALTH_MAX_AGE_SECONDS",
    )
    rpc_solana: str = Field(
        default="https://api.devnet.solana.com",
        alias="RPC_SOLANA",
    )

    price_api_url: str = Field(default="https://api.coingecko.com/api/v3", alias="PRICE_API_URL")
    price_api_key: str = Field(default="", alias="PRICE_API_KEY")
    price_max_age_seconds: int = Field(default=300, alias="PRICE_MAX_AGE_SECONDS")
    price_max_deviation_percent: float = Field(default=10.0, alias="PRICE_MAX_DEVIATION_PERCENT")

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

    miniapp_url: str = Field(
        default="",
        validation_alias=AliasChoices("TELEGRAM_WEBAPP_URL", "MINIAPP_URL"),
    )
    bot_username: str = Field(default="", alias="BOT_USERNAME")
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

    @model_validator(mode="after")
    def validate_infrastructure_secrets(self) -> Settings:
        if self.network_mode == "mainnet" and self.testnet_financial_execution_enabled:
            raise ValueError(
                "Testnet financial execution cannot be enabled in Mainnet mode"
            )
        if (
            self.deployment_environment == "production"
            and self.network_mode == "mainnet"
            and self.ethereum_mainnet_usdt_contract.lower()
            != ETHEREUM_MAINNET_USDT_CONTRACT
        ):
            raise ValueError(
                "Production Ethereum Mainnet USDT must use the verified Tether contract"
            )
        if self.testnet_execution_network_set - {
            "ethereum",
            "bsc",
            "polygon",
            "arbitrum",
            "base",
            "solana",
            "tron_shasta",
        }:
            raise ValueError("TESTNET_EXECUTION_NETWORKS contains an unsupported network")
        if self.testnet_financial_execution_enabled and (
            self.deployment_environment != "development"
            or not self.custodial_enabled
            or not self.testnet_execution_network_set
        ):
            raise ValueError(
                "Testnet execution requires development mode, custodial wallets, "
                "and an explicit testnet network allowlist"
            )
        if self.operations_alerts_enabled and (
            not self.admin_id_set or any(admin_id <= 0 for admin_id in self.admin_id_set)
        ):
            raise ValueError(
                "Valid positive ADMIN_IDS are required when operations alerts are enabled"
            )
        if self.bingx_deposit_history_enabled:
            if (
                not self.bingx_api_key.get_secret_value().strip()
                or not self.bingx_api_secret.get_secret_value().strip()
            ):
                raise ValueError(
                    "BINGX_API_KEY and BINGX_API_SECRET are required when "
                    "BINGX_DEPOSIT_HISTORY_ENABLED=true"
                )
        if (
            self.treasury_bingx_reconciliation_enabled
            and not self.bingx_deposit_history_enabled
        ):
            raise ValueError(
                "BINGX_DEPOSIT_HISTORY_ENABLED is required for Treasury BingX reconciliation"
            )
        if self.treasury_signing_enabled:
            if self.treasury_signing_mode == "disabled":
                raise ValueError(
                    "TREASURY_SIGNING_MODE must identify an isolated signer"
                )
            if not self.treasury_signing_authorization_audience.strip():
                raise ValueError(
                    "TREASURY_SIGNING_AUTHORIZATION_AUDIENCE is required"
                )
        if bool(self.ethereum_signing_service_url.strip()) != bool(
            self.ethereum_signing_service_token.get_secret_value().strip()
        ):
            raise ValueError(
                "ETHEREUM_SIGNING_SERVICE_URL and "
                "ETHEREUM_SIGNING_SERVICE_TOKEN must be configured together"
            )
        if bool(self.evm_mainnet_signing_service_url.strip()) != bool(
            self.evm_mainnet_signing_service_token.get_secret_value().strip()
        ):
            raise ValueError(
                "EVM_MAINNET_SIGNING_SERVICE_URL and "
                "EVM_MAINNET_SIGNING_SERVICE_TOKEN must be configured together"
            )
        for mint_name, decimals_name in (
            ("solana_mainnet_usdt_mint", "solana_mainnet_usdt_decimals"),
            ("solana_mainnet_usdc_mint", "solana_mainnet_usdc_decimals"),
        ):
            if bool(getattr(self, mint_name)) != (
                getattr(self, decimals_name) is not None
            ):
                raise ValueError(
                    f"{mint_name} and {decimals_name} must be configured together"
                )
        if (
            self.solana_mainnet_usdt_mint
            and self.solana_mainnet_usdt_mint != SOLANA_MAINNET_USDT_MINT
        ):
            raise ValueError(
                "SOLANA_MAINNET_USDT_MINT must match the verified Tether mint"
            )
        if (
            self.solana_mainnet_usdt_decimals is not None
            and self.solana_mainnet_usdt_decimals != SOLANA_MAINNET_USDT_DECIMALS
        ):
            raise ValueError(
                "SOLANA_MAINNET_USDT_DECIMALS must match the verified Tether mint"
            )
        if self.deployment_environment == "production":
            if not self.database_url:
                raise ValueError("DATABASE_URL is required in production")
            if "wallet:wallet@" in self.database_url:
                raise ValueError("Database placeholder credentials are not allowed")

            if not self.redis_url:
                raise ValueError("REDIS_URL is required in production")
            if "@" not in self.redis_url or ":@" in self.redis_url:
                raise ValueError("Redis authentication is required in production")

            token = self.bot_token.get_secret_value().strip().lower()
            if (
                not token
                or "replace-me" in token
                or "replace-with" in token
                or "change-me" in token
            ):
                raise ValueError("TELEGRAM_BOT_TOKEN is required in production")
            if self.custodial_enabled and not self.encryption_key:
                raise ValueError("ENCRYPTION_KEY is required in production custodial mode")
            if len(self.internal_api_token) < 32:
                raise ValueError("INTERNAL_API_TOKEN must contain at least 32 characters")
            if len(self.operator_api_token) < 32:
                raise ValueError("OPERATOR_API_TOKEN must contain at least 32 characters")
            if len(self.operator_panel_token) < 32:
                raise ValueError("OPERATOR_PANEL_TOKEN must contain at least 32 characters")
            if self.telegram_init_data_max_age_seconds < 30:
                raise ValueError("TELEGRAM_INIT_DATA_MAX_AGE_SECONDS is too low")
            from app.core.treasury_infrastructure import (
                require_valid_treasury_infrastructure_configuration,
            )

            require_valid_treasury_infrastructure_configuration(self)
        return self

    @field_validator("bot_token")
    @classmethod
    def _validate_bot_token(cls, value: SecretStr) -> SecretStr:
        token = value.get_secret_value().strip()
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
            raise ValueError("TELEGRAM_BOT_TOKEN has an invalid format")
        return SecretStr(token)

    @field_validator("miniapp_url", mode="before")
    @classmethod
    def _validate_miniapp_url(cls, value: object) -> object:
        if value is None or value == "":
            return ""
        if not isinstance(value, str):
            raise ValueError("TELEGRAM_WEBAPP_URL must be an HTTPS URL")
        url = value.strip()
        parsed = urlsplit(url)
        if (
            parsed.scheme.lower() != "https"
            or not parsed.hostname
            or not parsed.path.rstrip("/").endswith("/miniapp")
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("TELEGRAM_WEBAPP_URL must be an HTTPS URL")
        return url

    @field_validator("network_mode", mode="before")
    @classmethod
    def _normalize_mode(cls, value: object) -> object:
        if isinstance(value, str):
            return value.lower().strip()
        return value

    @field_validator("ethereum_signing_service_url")
    @classmethod
    def _validate_ethereum_signing_service_url(cls, value: object) -> object:
        if not isinstance(value, str) or not value.strip():
            return ""
        parsed = urlsplit(value.strip())
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "ETHEREUM_SIGNING_SERVICE_URL must be an HTTPS URL without "
                "embedded credentials, query, or fragment"
            )
        return value.strip().rstrip("/")

    @field_validator("evm_mainnet_signing_service_url")
    @classmethod
    def _validate_evm_mainnet_signing_service_url(cls, value: object) -> object:
        if not isinstance(value, str) or not value.strip():
            return ""
        parsed = urlsplit(value.strip())
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "EVM_MAINNET_SIGNING_SERVICE_URL must be an HTTPS URL without "
                "embedded credentials, query, or fragment"
            )
        return value.strip().rstrip("/")

    @field_validator("tron_shasta_rpc_url", mode="before")
    @classmethod
    def _validate_tron_shasta_rpc_url(cls, value: object) -> object:
        if value is None or value == "":
            return ""
        if not isinstance(value, str):
            raise ValueError("TRON_SHASTA_RPC_URL must be the official Shasta HTTPS endpoint")

        endpoint = value.strip()
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme.lower() != "https"
            or parsed.hostname != "api.shasta.trongrid.io"
            or parsed.port is not None
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("TRON_SHASTA_RPC_URL must be the official Shasta HTTPS endpoint")
        return endpoint.rstrip("/")

    @field_validator("tron_shasta_usdt_contract", mode="before")
    @classmethod
    def _validate_tron_shasta_usdt_contract(cls, value: object) -> object:
        if value is None or value == "":
            return ""
        if not isinstance(value, str):
            raise ValueError("TRON_SHASTA_USDT_CONTRACT must be a valid TRON address")
        try:
            return validate_tron_address(value.strip())
        except ValueError as exc:
            raise ValueError(
                "TRON_SHASTA_USDT_CONTRACT must be a valid TRON address"
            ) from exc

    @field_validator("tron_mainnet_rpc_url", "tron_mainnet_secondary_rpc_url", mode="before")
    @classmethod
    def _validate_tron_mainnet_rpc_url(cls, value: object) -> object:
        if value is None or value == "":
            return ""
        if not isinstance(value, str):
            raise ValueError("TRON Mainnet RPC URLs must use explicit HTTPS endpoints")

        endpoint = value.strip()
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme.lower() != "https"
            or not parsed.hostname
            or parsed.hostname.lower() in {"api.shasta.trongrid.io", "nile.trongrid.io"}
            or parsed.port not in (None, 443)
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("TRON Mainnet RPC URLs must use explicit HTTPS endpoints")
        return endpoint.rstrip("/")

    @field_validator(
        "ethereum_mainnet_rpc_url",
        "ethereum_mainnet_secondary_rpc_url",
        "bsc_mainnet_rpc_url",
        "bsc_mainnet_secondary_rpc_url",
        "polygon_mainnet_rpc_url",
        "polygon_mainnet_secondary_rpc_url",
        "solana_mainnet_rpc_url",
        "solana_mainnet_secondary_rpc_url",
        mode="before",
    )
    @classmethod
    def _validate_evm_solana_mainnet_rpc_url(cls, value: object) -> object:
        if isinstance(value, SecretStr):
            value = value.get_secret_value()
        if value is None or value == "":
            return ""
        if not isinstance(value, str) or len(value) > 2048:
            raise ValueError("Mainnet RPC URLs must be explicit HTTPS endpoints")
        endpoint = value.strip()
        try:
            parsed = urlsplit(endpoint)
            port = parsed.port
        except ValueError as exc:
            raise ValueError("Mainnet RPC URLs must be explicit HTTPS endpoints") from exc
        if (
            parsed.scheme.lower() != "https"
            or not parsed.hostname
            or port not in (None, 443)
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
        ):
            raise ValueError("Mainnet RPC URLs must be explicit HTTPS endpoints")
        return endpoint

    @field_validator(
        "ethereum_mainnet_usdt_contract",
        "ethereum_mainnet_usdc_contract",
        "bsc_mainnet_usdt_contract",
        "bsc_mainnet_usdc_contract",
        "polygon_mainnet_usdt_contract",
        "polygon_mainnet_usdc_contract",
        "arbitrum_mainnet_usdt_contract",
        "arbitrum_mainnet_usdc_contract",
        "base_mainnet_usdt_contract",
        "base_mainnet_usdc_contract",
        mode="before",
    )
    @classmethod
    def _validate_evm_mainnet_token_contract(cls, value: object) -> object:
        if value is None or value == "":
            return ""
        if not isinstance(value, str):
            raise ValueError("EVM Mainnet token contracts must be EVM addresses")
        contract = value.strip()
        if not re.fullmatch(r"0x[0-9a-fA-F]{40}", contract):
            raise ValueError("EVM Mainnet token contracts must be EVM addresses")
        return contract

    @field_validator(
        "solana_mainnet_usdt_mint",
        "solana_mainnet_usdc_mint",
        mode="before",
    )
    @classmethod
    def _validate_solana_mainnet_mint(cls, value: object) -> object:
        if value is None or value == "":
            return ""
        if not isinstance(value, str):
            raise ValueError("Solana Mainnet token mints must be base58 public keys")
        mint = value.strip()
        try:
            decoded = base58.b58decode(mint)
        except ValueError as exc:
            raise ValueError(
                "Solana Mainnet token mints must be base58 public keys"
            ) from exc
        if len(decoded) != 32:
            raise ValueError("Solana Mainnet token mints must be 32-byte public keys")
        return base58.b58encode(decoded).decode("ascii")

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

    @property
    def testnet_execution_network_set(self) -> set[str]:
        return {
            item.strip().lower()
            for item in self.testnet_execution_networks.split(",")
            if item.strip()
        }

    def rpc_for(self, network_key: str) -> str:
        if not self.is_testnet:
            raise ValueError("NETWORK_MODE=testnet is required for RPC access")
        if network_key == "tron_shasta":
            url = self.tron_shasta_rpc_url
        elif network_key == "solana":
            url = self.rpc_solana
        else:
            mapping = {
                "ethereum": self.rpc_ethereum,
                "bsc": self.rpc_bsc,
                "polygon": self.rpc_polygon,
                "arbitrum": self.rpc_arbitrum,
                "base": self.rpc_base,
            }
            url = mapping.get(network_key, "")
        if not url:
            raise ValueError(f"RPC URL for {network_key} is not configured")
        assert_testnet_rpc_endpoint(network_key, url)
        return url

    def mainnet_rpc_urls_for(self, network_key: str) -> tuple[str, ...]:
        settings_by_network = {
            "ethereum": (
                self.ethereum_mainnet_rpc_url,
                self.ethereum_mainnet_secondary_rpc_url,
            ),
            "bsc": (self.bsc_mainnet_rpc_url, self.bsc_mainnet_secondary_rpc_url),
            "polygon": (
                self.polygon_mainnet_rpc_url,
                self.polygon_mainnet_secondary_rpc_url,
            ),
            "arbitrum": (
                self.arbitrum_mainnet_rpc_url,
                self.arbitrum_mainnet_secondary_rpc_url,
            ),
            "base": (
                self.base_mainnet_rpc_url,
                self.base_mainnet_secondary_rpc_url,
            ),
            "solana": (
                self.solana_mainnet_rpc_url,
                self.solana_mainnet_secondary_rpc_url,
            ),
        }
        endpoints = settings_by_network.get(network_key)
        if endpoints is None:
            raise ValueError(f"Mainnet RPC access is not available for {network_key}")
        primary, secondary = (
            endpoint.get_secret_value().strip() for endpoint in endpoints
        )
        if secondary and not primary:
            raise ValueError(f"Primary Mainnet RPC URL is required for {network_key}")
        return tuple(endpoint for endpoint in (primary, secondary) if endpoint)


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
