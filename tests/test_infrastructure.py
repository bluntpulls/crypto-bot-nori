from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api import main as api_main
from app.api.dependencies.auth import require_operator_auth
from app.api.main import app
from app.blockchain.adapters.evm import EvmAdapter
from app.blockchain.adapters.solana import SolanaAdapter
from app.blockchain.adapters.tron import TronAdapter
from app.core import financial_execution
from app.core.config import Settings

ROOT = Path(__file__).resolve().parents[1]


def test_compose_does_not_publish_database_or_cache_ports() -> None:
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert '5432:5432' not in compose
    assert '6379:6379' not in compose
    assert 'POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:?Set POSTGRES_PASSWORD}' in compose
    assert 'REDIS_PASSWORD:?Set REDIS_PASSWORD' in compose


def test_treasury_readiness_requires_operator_authentication() -> None:
    route = next(
        route
        for route in app.routes
        if getattr(route, "path", None) == "/health/treasury-readiness"
    )

    assert any(
        dependency.call is require_operator_auth
        for dependency in route.dependant.dependencies
    )


def test_withdrawal_review_routes_require_operator_authentication() -> None:
    protected_paths = {
        "/admin/withdrawals/pending-review",
        "/admin/withdrawals/{quote_id}/approve",
        "/admin/withdrawals/{quote_id}/reject",
        "/admin/transactions",
    }
    routes = {
        route.path: route
        for route in app.routes
        if getattr(route, "path", None) in protected_paths
    }

    assert routes.keys() == protected_paths
    assert all(
        any(
            dependency.call is require_operator_auth
            for dependency in route.dependant.dependencies
        )
        for route in routes.values()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_phase", ["startup", "lifespan", "redis_close"])
async def test_api_lifespan_closes_redis_after_failure(
    monkeypatch: pytest.MonkeyPatch,
    failure_phase: str,
) -> None:
    class SessionContext:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, exc_type, exc_value, traceback):
            return False

    close_redis = AsyncMock()
    database_engine = MagicMock(dispose=AsyncMock())

    monkeypatch.setattr(api_main, "get_settings", lambda: MagicMock(log_level="INFO"))
    monkeypatch.setattr(api_main, "setup_logging", MagicMock())
    monkeypatch.setattr(api_main, "SessionLocal", SessionContext)
    monkeypatch.setattr(api_main, "close_redis", close_redis)
    monkeypatch.setattr(api_main, "engine", database_engine)
    if failure_phase == "startup":
        monkeypatch.setattr(
            api_main,
            "seed_networks",
            AsyncMock(side_effect=RuntimeError("seed failed")),
        )
    else:
        monkeypatch.setattr(api_main, "seed_networks", AsyncMock())
    if failure_phase == "redis_close":
        close_redis.side_effect = RuntimeError("redis cleanup failed")

    with pytest.raises(RuntimeError):
        async with api_main.lifespan(app):
            if failure_phase == "lifespan":
                raise RuntimeError("lifespan failed")

    close_redis.assert_awaited_once()
    database_engine.dispose.assert_awaited_once()


def test_docker_build_context_excludes_environment_secrets() -> None:
    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8")
    assert ".env" in dockerignore.splitlines()
    assert ".env.*" in dockerignore.splitlines()
    assert "!.env.example" in dockerignore.splitlines()


def test_production_rejects_missing_database_credentials() -> None:
    with pytest.raises(ValueError, match="DATABASE_URL"):
        Settings(
            TELEGRAM_BOT_TOKEN="123456789:test",
            DEPLOYMENT_ENV="production",
            NETWORK_MODE="testnet",
            DATABASE_URL="",
            REDIS_URL="redis://:secret@redis:6379/0",
        )


def test_production_rejects_placeholder_database_credentials() -> None:
    with pytest.raises(ValueError, match="placeholder"):
        Settings(
            TELEGRAM_BOT_TOKEN="123456789:test",
            DEPLOYMENT_ENV="production",
            NETWORK_MODE="testnet",
            DATABASE_URL="postgresql+asyncpg://wallet:wallet@postgres:5432/wallet_bot",
            REDIS_URL="redis://:secret@redis:6379/0",
        )


def test_production_requires_authenticated_redis() -> None:
    with pytest.raises(ValueError, match="Redis authentication"):
        Settings(
            TELEGRAM_BOT_TOKEN="123456789:test",
            DEPLOYMENT_ENV="production",
            NETWORK_MODE="testnet",
            DATABASE_URL="postgresql+asyncpg://app:secret@postgres:5432/wallet_bot",
            REDIS_URL="redis://redis:6379/0",
        )


def test_shasta_rpc_requires_explicit_testnet_configuration() -> None:
    settings = Settings(
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="testnet",
        TRON_SHASTA_RPC_URL="",
    )
    with pytest.raises(ValueError, match="not configured"):
        settings.rpc_for("tron_shasta")


def test_shasta_rpc_accepts_only_official_https_endpoint() -> None:
    settings = Settings(
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="testnet",
        TRON_SHASTA_RPC_URL="https://api.shasta.trongrid.io/",
    )
    assert settings.rpc_for("tron_shasta") == "https://api.shasta.trongrid.io"

    for endpoint in (
        "https://api.trongrid.io",
        "https://nile.trongrid.io",
        "http://api.shasta.trongrid.io",
        "https://api.shasta.trongrid.io.attacker.example",
    ):
        with pytest.raises(ValueError, match="official Shasta"):
            Settings(
                TELEGRAM_BOT_TOKEN="123456789:test",
                NETWORK_MODE="testnet",
                TRON_SHASTA_RPC_URL=endpoint,
            )


def test_mainnet_mode_is_read_only_and_financial_execution_remains_disabled() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="mainnet",
    )

    assert not settings.is_testnet
    assert financial_execution.FINANCIAL_EXECUTION_ENABLED is False
    with pytest.raises(financial_execution.FinancialExecutionDisabledError):
        financial_execution.assert_financial_execution_allowed("Mainnet test")


@pytest.mark.parametrize(
    ("network", "field", "endpoint"),
    [
        ("ethereum", "RPC_ETHEREUM", "https://ethereum-sepolia-rpc.publicnode.com"),
        ("bsc", "RPC_BSC", "https://bsc-testnet-rpc.publicnode.com"),
        ("polygon", "RPC_POLYGON", "https://polygon-amoy-bor-rpc.publicnode.com"),
        ("arbitrum", "RPC_ARBITRUM", "https://arbitrum-sepolia-rpc.publicnode.com"),
        ("base", "RPC_BASE", "https://base-sepolia-rpc.publicnode.com"),
        ("solana", "RPC_SOLANA", "https://api.devnet.solana.com"),
        ("tron_shasta", "TRON_SHASTA_RPC_URL", "https://api.shasta.trongrid.io"),
    ],
)
def test_only_configured_testnet_rpc_endpoints_are_allowed(
    network: str,
    field: str,
    endpoint: str,
) -> None:
    settings = Settings.model_validate(
        {"TELEGRAM_BOT_TOKEN": "123456789:test", "NETWORK_MODE": "testnet", field: endpoint}
    )
    assert settings.rpc_for(network) == endpoint


@pytest.mark.parametrize(
    ("network", "field", "endpoint"),
    [
        ("ethereum", "RPC_ETHEREUM", "https://ethereum-rpc.publicnode.com"),
        ("bsc", "RPC_BSC", "https://bsc-rpc.publicnode.com"),
        ("solana", "RPC_SOLANA", "https://api.mainnet-beta.solana.com"),
        ("ethereum", "RPC_ETHEREUM", "https://rpc.example.invalid"),
        ("base", "RPC_BASE", "https://base-sepolia-rpc.publicnode.com/custom"),
    ],
)
def test_unknown_or_mainnet_rpc_endpoints_are_rejected(
    network: str,
    field: str,
    endpoint: str,
) -> None:
    settings = Settings.model_validate(
        {"TELEGRAM_BOT_TOKEN": "123456789:test", "NETWORK_MODE": "testnet", field: endpoint}
    )
    with pytest.raises(ValueError, match="approved testnet"):
        settings.rpc_for(network)


def test_unknown_network_rpc_is_rejected() -> None:
    settings = Settings(TELEGRAM_BOT_TOKEN="123456789:test", NETWORK_MODE="testnet")
    with pytest.raises(ValueError, match="not configured"):
        settings.rpc_for("custom")


def test_mainnet_rpc_environment_setting_is_ignored_and_cannot_be_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RPC_SOLANA_MAINNET", "https://api.mainnet-beta.solana.com")
    settings = Settings(TELEGRAM_BOT_TOKEN="123456789:test", NETWORK_MODE="testnet")
    assert settings.rpc_for("solana") == "https://api.devnet.solana.com"
    with pytest.raises(ValueError, match="approved testnet"):
        Settings(
            TELEGRAM_BOT_TOKEN="123456789:test",
            NETWORK_MODE="testnet",
            RPC_SOLANA="https://api.mainnet-beta.solana.com",
        ).rpc_for("solana")


def test_mainnet_configuration_cannot_enable_financial_execution() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="mainnet",
        TESTNET_FINANCIAL_EXECUTION_ENABLED=False,
    )

    assert not settings.is_testnet
    assert financial_execution.FINANCIAL_EXECUTION_ENABLED is False
    with pytest.raises(financial_execution.FinancialExecutionDisabledError):
        financial_execution.assert_financial_execution_allowed("Mainnet test")
    with pytest.raises(ValueError, match="cannot be enabled in Mainnet mode"):
        Settings(
            _env_file=None,
            TELEGRAM_BOT_TOKEN="123456789:test",
            NETWORK_MODE="mainnet",
            TESTNET_FINANCIAL_EXECUTION_ENABLED=True,
        )


@pytest.mark.asyncio
async def test_direct_adapter_rpc_boundaries_reject_changed_or_mainnet_urls() -> None:
    with pytest.raises(ValueError, match="approved testnet"):
        EvmAdapter("https://ethereum-rpc.publicnode.com", chain_id=1)

    evm = EvmAdapter(
        "https://ethereum-sepolia-rpc.publicnode.com",
        chain_id=11155111,
    )
    evm.rpc_url = "https://ethereum-rpc.publicnode.com"
    rpc_call = MagicMock()
    with pytest.raises(ValueError, match="approved testnet"):
        evm._run(rpc_call)
    rpc_call.assert_not_called()

    solana = SolanaAdapter("https://api.devnet.solana.com")
    solana.rpc_url = "https://api.mainnet-beta.solana.com"
    with pytest.raises(ValueError, match="approved testnet"):
        await solana._rpc("getBalance")

    client_factory = MagicMock()
    tron = TronAdapter(
        "https://api.shasta.trongrid.io",
        max_fee_sun=5_000_000,
        client_factory=client_factory,
    )
    tron.rpc_url = "https://api.trongrid.io"
    with pytest.raises(ValueError, match="approved testnet"):
        tron._rpc_client()
    client_factory.assert_not_called()
