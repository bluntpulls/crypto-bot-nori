"""Fail-closed policy for application financial side effects."""

from __future__ import annotations

import os
from typing import Protocol

from app.core.rpc_policy import TESTNET_CHAIN_IDS

TESTNET_EXECUTION_NETWORKS: frozenset[str] = frozenset(
    {"ethereum", "bsc", "polygon", "arbitrum", "base", "solana", "tron_shasta"}
)


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def financial_execution_enabled() -> bool:
    return _env_flag("FINANCIAL_EXECUTION_ENABLED", True)


def mainnet_broadcast_enabled() -> bool:
    return _env_flag("MAINNET_BROADCAST_ENABLED", True)


# Snapshot used by monitoring and tests. Call financial_execution_enabled() for live checks.
FINANCIAL_EXECUTION_ENABLED: bool = financial_execution_enabled()


class TestnetExecutionSettings(Protocol):
    testnet_financial_execution_enabled: bool
    testnet_execution_network_set: set[str]
    network_mode: str
    deployment_environment: str
    custodial_enabled: bool

    def rpc_for(self, network_key: str) -> str: ...


class FinancialExecutionDisabledError(RuntimeError):
    """Raised when an execution path is reached while execution is disabled."""


def assert_financial_execution_allowed(operation: str) -> None:
    del operation
    if not financial_execution_enabled():
        raise FinancialExecutionDisabledError(
            "Financial execution is disabled by the application policy"
        )


def assert_mainnet_broadcast_allowed(operation: str) -> None:
    assert_financial_execution_allowed(operation)
    if not mainnet_broadcast_enabled():
        raise FinancialExecutionDisabledError(
            "Mainnet broadcasting is disabled by the application policy"
        )


def assert_testnet_execution_enabled(settings: TestnetExecutionSettings) -> None:
    if (
        settings.testnet_financial_execution_enabled is not True
        or settings.network_mode != "testnet"
        or settings.deployment_environment != "development"
        or settings.custodial_enabled is not True
        or not settings.testnet_execution_network_set
    ):
        raise FinancialExecutionDisabledError(
            "Testnet financial execution is not explicitly enabled for development"
        )


def assert_testnet_execution_allowed(
    settings: TestnetExecutionSettings,
    *,
    network_key: str,
    network_is_testnet: bool,
    chain_id: int | None,
) -> None:
    assert_testnet_execution_enabled(settings)
    if (
        network_is_testnet is not True
        or network_key not in TESTNET_EXECUTION_NETWORKS
        or network_key not in settings.testnet_execution_network_set
        or chain_id != TESTNET_CHAIN_IDS.get(network_key)
    ):
        raise FinancialExecutionDisabledError(
            "Financial execution is not allowed for this network"
        )
    settings.rpc_for(network_key)
