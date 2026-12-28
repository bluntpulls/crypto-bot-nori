import os

import pytest

# Ensure settings can load during unit tests without a full .env
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:TEST")
os.environ.setdefault("NETWORK_MODE", "testnet")
os.environ.setdefault("FINANCIAL_EXECUTION_ENABLED", "false")
os.environ.setdefault("MAINNET_BROADCAST_ENABLED", "false")
os.environ.setdefault("CUSTODIAL_ENABLED", "true")
os.environ.setdefault("ENCRYPTION_KEY", "aiAyYpkEyHCmMEpktHgQ289AAq6jyClZGqEY2sb7VmE=")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://wallet:wallet@localhost:5432/wallet_bot")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("RPC_ETHEREUM", "https://ethereum-sepolia-rpc.publicnode.com")
os.environ.setdefault("RPC_BSC", "https://bsc-testnet-rpc.publicnode.com")
os.environ.setdefault("RPC_POLYGON", "https://polygon-amoy-bor-rpc.publicnode.com")
os.environ.setdefault("RPC_ARBITRUM", "https://arbitrum-sepolia-rpc.publicnode.com")
os.environ.setdefault("RPC_BASE", "https://base-sepolia-rpc.publicnode.com")


@pytest.fixture
def allow_financial_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import financial_execution

    monkeypatch.setattr(
        financial_execution,
        "assert_financial_execution_allowed",
        lambda _operation: None,
    )
    monkeypatch.setattr(
        financial_execution,
        "assert_mainnet_broadcast_allowed",
        lambda _operation: None,
    )
    monkeypatch.setattr(
        financial_execution,
        "assert_testnet_execution_enabled",
        lambda _settings: None,
    )
    monkeypatch.setattr(
        financial_execution,
        "assert_testnet_execution_allowed",
        lambda _settings, **_kwargs: None,
    )
