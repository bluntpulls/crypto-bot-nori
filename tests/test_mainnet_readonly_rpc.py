from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.blockchain.adapters.mainnet_readonly_rpc import (
    SOLANA_MAINNET_GENESIS_HASH,
    MainnetReadOnlyRpcPool,
    MainnetRpcError,
    MainnetRpcNetwork,
)
from app.core.config import Settings


def _rpc_response(request: httpx.Request, result: object) -> httpx.Response:
    payload = json.loads(request.content)
    return httpx.Response(
        200,
        json={
            "jsonrpc": "2.0",
            "id": payload["id"],
            "result": result,
        },
    )


@pytest.mark.parametrize(
    ("network", "chain_id"),
    (("ethereum", "0x1"), ("bsc", "0x38"), ("polygon", "0x89")),
)
def test_evm_pool_checks_identity_before_read_only_calls(
    network: MainnetRpcNetwork,
    chain_id: str,
) -> None:
    methods: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        method = payload["method"]
        methods.append(method)
        if method == "eth_chainId":
            return _rpc_response(request, chain_id)
        if method == "eth_getBalance":
            return _rpc_response(request, "0x0")
        raise AssertionError(f"Unexpected RPC method: {method}")

    pool = MainnetReadOnlyRpcPool(
        network_key=network,
        endpoints=("https://rpc-primary.example/path/key",),
        max_retries=0,
        transport=httpx.MockTransport(handler),
    )

    result = asyncio.run(pool.call("eth_getBalance", ["0xabc", "latest"]))

    assert result == "0x0"
    assert methods == ["eth_chainId", "eth_getBalance"]


def test_wrong_network_is_rejected_without_trying_secondary_provider() -> None:
    contacted_hosts: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        contacted_hosts.append(request.url.host)
        return _rpc_response(request, "0x61")

    pool = MainnetReadOnlyRpcPool(
        network_key="bsc",
        endpoints=(
            "https://rpc-primary.example/path/provider-secret",
            "https://rpc-secondary.example",
        ),
        max_retries=0,
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(MainnetRpcError) as error:
        asyncio.run(pool.call("eth_blockNumber"))

    assert error.value.category == "network_mismatch"
    assert "provider-secret" not in str(error.value)
    assert contacted_hosts == ["rpc-primary.example"]


def test_transient_primary_failure_fails_over_to_explicit_secondary() -> None:
    contacted_hosts: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        contacted_hosts.append(request.url.host)
        if request.url.host == "rpc-primary.example":
            return httpx.Response(503)
        payload = json.loads(request.content)
        if payload["method"] == "eth_chainId":
            return _rpc_response(request, "0x1")
        if payload["method"] == "eth_blockNumber":
            return _rpc_response(request, "0x10")
        raise AssertionError(f"Unexpected RPC method: {payload['method']}")

    pool = MainnetReadOnlyRpcPool(
        network_key="ethereum",
        endpoints=(
            "https://rpc-primary.example",
            "https://rpc-secondary.example",
        ),
        max_retries=0,
        transport=httpx.MockTransport(handler),
    )

    result = asyncio.run(pool.call("eth_blockNumber"))

    assert result == "0x10"
    assert contacted_hosts == [
        "rpc-primary.example",
        "rpc-secondary.example",
        "rpc-secondary.example",
    ]


def test_rate_limit_retries_with_bounded_retry_after() -> None:
    attempts = 0
    delays: list[float] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "9"})
        return _rpc_response(request, "0x1")

    async def sleep(delay: float) -> None:
        delays.append(delay)

    pool = MainnetReadOnlyRpcPool(
        network_key="ethereum",
        endpoints=("https://rpc-primary.example",),
        max_retries=1,
        transport=httpx.MockTransport(handler),
        sleep=sleep,
    )

    assert asyncio.run(pool.call("eth_chainId")) == "0x1"
    assert attempts == 2
    assert delays == [2.0]


def test_health_check_validates_identity_and_head_for_every_provider() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if payload["method"] == "eth_chainId":
            return _rpc_response(request, "0x89")
        if payload["method"] == "eth_blockNumber":
            return _rpc_response(request, "0x2a")
        raise AssertionError(f"Unexpected RPC method: {payload['method']}")

    pool = MainnetReadOnlyRpcPool(
        network_key="polygon",
        endpoints=(
            "https://polygon-primary.example",
            "https://polygon-secondary.example",
        ),
        max_retries=0,
        transport=httpx.MockTransport(handler),
    )

    health = asyncio.run(pool.health_check())

    assert health.healthy
    assert health.available
    assert [provider.head for provider in health.providers] == [42, 42]
    assert [provider.chain_identity for provider in health.providers] == ["137", "137"]


def test_solana_pool_requires_mainnet_genesis_hash() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if payload["method"] == "getGenesisHash":
            return _rpc_response(request, SOLANA_MAINNET_GENESIS_HASH)
        if payload["method"] == "getSlot":
            return _rpc_response(request, 123)
        raise AssertionError(f"Unexpected RPC method: {payload['method']}")

    pool = MainnetReadOnlyRpcPool(
        network_key="solana",
        endpoints=("https://solana-mainnet.example/rpc",),
        max_retries=0,
        transport=httpx.MockTransport(handler),
    )
    health = asyncio.run(pool.health_check())

    assert health.healthy
    assert health.providers[0].head == 123
    assert health.providers[0].chain_identity == SOLANA_MAINNET_GENESIS_HASH


def test_solana_consistent_read_rejects_provider_disagreement() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if payload["method"] == "getGenesisHash":
            return _rpc_response(request, SOLANA_MAINNET_GENESIS_HASH)
        if payload["method"] == "getTransaction":
            slot = 123 if request.url.host == "rpc-primary.example" else 124
            return _rpc_response(request, {"slot": slot})
        raise AssertionError(f"Unexpected RPC method: {payload['method']}")

    pool = MainnetReadOnlyRpcPool(
        network_key="solana",
        endpoints=(
            "https://rpc-primary.example",
            "https://rpc-secondary.example",
        ),
        max_retries=0,
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(MainnetRpcError) as error:
        asyncio.run(pool.call_consistent("getTransaction", ["signature"]))

    assert error.value.category == "provider_disagreement"


def test_solana_token_account_read_ignores_context_slot_and_order_only() -> None:
    accounts = [
        {"pubkey": "token-account-a", "account": {"owner": "token-program"}},
        {"pubkey": "token-account-b", "account": {"owner": "token-program"}},
    ]

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if payload["method"] == "getGenesisHash":
            return _rpc_response(request, SOLANA_MAINNET_GENESIS_HASH)
        if payload["method"] == "getTokenAccountsByOwner":
            ordered_accounts = (
                accounts if request.url.host == "rpc-primary.example" else list(reversed(accounts))
            )
            slot = 123 if request.url.host == "rpc-primary.example" else 124
            return _rpc_response(
                request,
                {"context": {"slot": slot}, "value": ordered_accounts},
            )
        raise AssertionError(f"Unexpected RPC method: {payload['method']}")

    pool = MainnetReadOnlyRpcPool(
        network_key="solana",
        endpoints=(
            "https://rpc-primary.example",
            "https://rpc-secondary.example",
        ),
        max_retries=0,
        transport=httpx.MockTransport(handler),
    )

    result = asyncio.run(
        pool.call_consistent(
            "getTokenAccountsByOwner",
            ["wallet", {"mint": "mint"}, {"encoding": "jsonParsed"}],
        )
    )

    assert result == {
        "context": {"slot": 123},
        "value": accounts,
    }


@pytest.mark.parametrize(
    ("network", "method"),
    (
        ("ethereum", "eth_sendRawTransaction"),
        ("solana", "sendTransaction"),
    ),
)
def test_mutating_methods_are_not_exposed(
    network: MainnetRpcNetwork,
    method: str,
) -> None:
    pool = MainnetReadOnlyRpcPool(
        network_key=network,
        endpoints=("https://rpc-primary.example",),
    )

    with pytest.raises(MainnetRpcError) as error:
        asyncio.run(pool.call(method, ["transaction-payload"]))

    assert error.value.category == "method_not_allowed"


def test_mainnet_urls_are_explicit_secret_settings_with_no_testnet_fallback() -> None:
    url = "https://provider.example/v1/private-token"
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        RPC_ETHEREUM="https://ethereum-sepolia-rpc.publicnode.com",
        ETHEREUM_MAINNET_RPC_URL=url,
    )

    assert settings.mainnet_rpc_urls_for("ethereum") == (url,)
    assert "private-token" not in repr(settings)
    with pytest.raises(ValueError, match="Configure one or two"):
        MainnetReadOnlyRpcPool.from_settings(
            "bsc",
            Settings(_env_file=None, TELEGRAM_BOT_TOKEN="123456789:test"),
        )


def test_mainnet_endpoint_validation_requires_https_and_distinct_hosts() -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        Settings(
            _env_file=None,
            TELEGRAM_BOT_TOKEN="123456789:test",
            ETHEREUM_MAINNET_RPC_URL="http://provider.example",
        )

    with pytest.raises(ValueError, match="distinct explicit HTTPS"):
        MainnetReadOnlyRpcPool(
            network_key="ethereum",
            endpoints=(
                "https://provider.example/primary",
                "https://provider.example/secondary",
            ),
        )
