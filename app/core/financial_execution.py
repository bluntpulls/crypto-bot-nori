"""Fail-closed policy for application financial side effects."""

from __future__ import annotations

from typing import Final, NoReturn, Protocol

from app.core.rpc_policy import TESTNET_CHAIN_IDS

FINANCIAL_EXECUTION_ENABLED: Final = False
TESTNET_EXECUTION_NETWORKS: Final = frozenset(
    {"ethereum", "bsc", "polygon", "arbitrum", "base", "solana", "tron_shasta"}
)


class TestnetExecutionSettings(Protocol):
    testnet_financial_execution_enabled: bool
    testnet_execution_network_set: set[str]
    network_mode: str
    deployment_environment: str
    custodial_enabled: bool

    def rpc_for(self, network_key: str) -> str: ...


class FinancialExecutionDisabledError(RuntimeError):
    """Raised when an execution path is reached while execution is disabled."""


def assert_financial_execution_allowed(operation: str) -> NoReturn:
    del operation
    raise FinancialExecutionDisabledError(
        "Financial execution is disabled by the application policy"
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
