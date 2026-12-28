from __future__ import annotations

import asyncio
import itertools
import json
import math
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Literal
from urllib.parse import urlsplit

import httpx

from app.core.config import Settings
from app.core.mainnet_networks import (
    EVM_MAINNET_CHAIN_IDS,
    SOLANA_MAINNET_GENESIS_HASH,
)

MainnetRpcNetwork = Literal["ethereum", "bsc", "polygon", "solana"]

_EVM_READ_ONLY_METHODS = frozenset(
    {
        "eth_chainId",
        "eth_blockNumber",
        "eth_call",
        "eth_estimateGas",
        "eth_feeHistory",
        "eth_gasPrice",
        "eth_getBalance",
        "eth_getBlockByHash",
        "eth_getBlockByNumber",
        "eth_getCode",
        "eth_getLogs",
        "eth_getTransactionByHash",
        "eth_getTransactionCount",
        "eth_getTransactionReceipt",
        "eth_maxPriorityFeePerGas",
    }
)
_SOLANA_READ_ONLY_METHODS = frozenset(
    {
        "getAccountInfo",
        "getBalance",
        "getBlock",
        "getFeeForMessage",
        "getGenesisHash",
        "getLatestBlockhash",
        "getMinimumBalanceForRentExemption",
        "getProgramAccounts",
        "getRecentPrioritizationFees",
        "getSignatureStatuses",
        "getSignaturesForAddress",
        "getSlot",
        "getTokenAccountsByOwner",
        "getTokenSupply",
        "getTransaction",
    }
)
_RETRYABLE_RPC_MESSAGES = (
    "rate limit",
    "too many requests",
    "temporarily unavailable",
    "service unavailable",
    "request timeout",
    "upstream timeout",
)


class MainnetRpcError(RuntimeError):
    def __init__(
        self,
        network_key: str,
        category: str,
        *,
        provider_id: str | None = None,
    ) -> None:
        self.network_key = network_key
        self.category = category
        self.provider_id = provider_id
        provider = f" ({provider_id})" if provider_id else ""
        super().__init__(f"{network_key} Mainnet RPC {category}{provider}")


@dataclass(frozen=True)
class MainnetRpcProviderHealth:
    provider_id: str
    healthy: bool
    chain_identity: str | None
    head: int | None
    error_category: str | None


@dataclass(frozen=True)
class MainnetRpcHealth:
    network_key: str
    providers: tuple[MainnetRpcProviderHealth, ...]

    @property
    def available(self) -> bool:
        return any(provider.healthy for provider in self.providers)

    @property
    def healthy(self) -> bool:
        return bool(self.providers) and all(provider.healthy for provider in self.providers)


@dataclass(frozen=True)
class _Provider:
    provider_id: str
    endpoint: str


class MainnetReadOnlyRpcPool:
    """Read-only Mainnet JSON-RPC with explicit, identity-checked failover."""

    def __init__(
        self,
        *,
        network_key: MainnetRpcNetwork,
        endpoints: tuple[str, ...],
        timeout_seconds: float = 10.0,
        max_retries: int = 2,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if network_key not in {"ethereum", "bsc", "polygon", "solana"}:
            raise ValueError("Unsupported Mainnet JSON-RPC network")
        if not endpoints or len(endpoints) > 2:
            raise ValueError("Configure one or two explicit Mainnet RPC providers")
        if not 0.5 <= timeout_seconds <= 30:
            raise ValueError("Mainnet RPC timeout must be between 0.5 and 30 seconds")
        if type(max_retries) is not int or not 0 <= max_retries <= 3:
            raise ValueError("Mainnet RPC retries must be between 0 and 3")

        providers: list[_Provider] = []
        seen_hosts: set[str] = set()
        for endpoint in endpoints:
            if not isinstance(endpoint, str):
                raise ValueError("Mainnet RPC endpoints must be HTTPS URLs")
            try:
                parsed = urlsplit(endpoint.strip())
                port = parsed.port
            except ValueError as exc:
                raise ValueError("Mainnet RPC endpoints must be HTTPS URLs") from exc
            host = parsed.hostname.lower().rstrip(".") if parsed.hostname else None
            if (
                parsed.scheme.lower() != "https"
                or not host
                or port not in (None, 443)
                or parsed.username is not None
                or parsed.password is not None
                or parsed.fragment
                or host in seen_hosts
            ):
                raise ValueError("Mainnet RPC endpoints must use distinct explicit HTTPS providers")
            seen_hosts.add(host)
            provider_id = "primary" if not providers else "secondary"
            providers.append(_Provider(provider_id, endpoint.strip()))

        if len(providers) == 2 and providers[0].endpoint == providers[1].endpoint:
            raise ValueError("Mainnet RPC providers must be distinct")

        self.network_key = network_key
        self.providers = tuple(providers)
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.transport = transport
        self.sleep = sleep
        self._request_ids = itertools.count(1)

    @classmethod
    def from_settings(
        cls,
        network_key: MainnetRpcNetwork,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> MainnetReadOnlyRpcPool:
        return cls(
            network_key=network_key,
            endpoints=settings.mainnet_rpc_urls_for(network_key),
            timeout_seconds=settings.mainnet_rpc_timeout_seconds,
            max_retries=settings.mainnet_rpc_max_retries,
            transport=transport,
            sleep=sleep,
        )

    async def call(
        self,
        method: str,
        params: list[object] | None = None,
    ) -> object:
        if not isinstance(method, str) or method not in self._allowed_methods:
            raise MainnetRpcError(self.network_key, "method_not_allowed")
        if params is not None and not isinstance(params, list):
            raise ValueError("JSON-RPC parameters must be a list")
        request_params = params or []
        failures: list[MainnetRpcError] = []
        for provider in self.providers:
            try:
                identity = await self._request(
                    provider,
                    self._identity_method,
                    self._identity_params,
                )
                self._validate_identity(provider, identity)
                if method == self._identity_method:
                    return identity
                return await self._request(provider, method, request_params)
            except MainnetRpcError as exc:
                if exc.category == "network_mismatch":
                    raise
                failures.append(exc)
        if len(failures) == 1:
            raise failures[0]
        raise MainnetRpcError(self.network_key, "all_providers_failed")

    async def call_consistent(
        self,
        method: str,
        params: list[object] | None = None,
    ) -> object:
        if not isinstance(method, str) or method not in self._allowed_methods:
            raise MainnetRpcError(self.network_key, "method_not_allowed")
        if params is not None and not isinstance(params, list):
            raise ValueError("JSON-RPC parameters must be a list")
        request_params = params or []
        results: list[object] = []
        for provider in self.providers:
            identity = await self._request(
                provider,
                self._identity_method,
                self._identity_params,
            )
            self._validate_identity(provider, identity)
            results.append(await self._request(provider, method, request_params))
        if len(results) > 1:
            normalized = []
            for result in results:
                comparable = result
                if (
                    self.network_key == "solana"
                    and method == "getTokenAccountsByOwner"
                    and isinstance(result, Mapping)
                ):
                    comparable = dict(result)
                    comparable.pop("context", None)
                    accounts = comparable.get("value")
                    if isinstance(accounts, list):
                        comparable["value"] = sorted(
                            accounts,
                            key=lambda item: (
                                item.get("pubkey", "") if isinstance(item, Mapping) else ""
                            ),
                        )
                normalized.append(json.dumps(comparable, sort_keys=True, separators=(",", ":")))
            if any(result != normalized[0] for result in normalized[1:]):
                raise MainnetRpcError(self.network_key, "provider_disagreement")
        return results[0]

    async def health_check(self) -> MainnetRpcHealth:
        results: list[MainnetRpcProviderHealth] = []
        for provider in self.providers:
            try:
                identity = await self._request(
                    provider,
                    self._identity_method,
                    self._identity_params,
                )
                chain_identity = self._validate_identity(provider, identity)
                head_result = await self._request(
                    provider,
                    self._head_method,
                    self._head_params,
                )
                head = self._parse_head(provider, head_result)
            except MainnetRpcError as exc:
                results.append(
                    MainnetRpcProviderHealth(
                        provider_id=provider.provider_id,
                        healthy=False,
                        chain_identity=None,
                        head=None,
                        error_category=exc.category,
                    )
                )
            else:
                results.append(
                    MainnetRpcProviderHealth(
                        provider_id=provider.provider_id,
                        healthy=True,
                        chain_identity=chain_identity,
                        head=head,
                        error_category=None,
                    )
                )
        return MainnetRpcHealth(self.network_key, tuple(results))

    @property
    def _identity_method(self) -> str:
        return "getGenesisHash" if self.network_key == "solana" else "eth_chainId"

    @property
    def _identity_params(self) -> list[object]:
        return []

    @property
    def _head_method(self) -> str:
        return "getSlot" if self.network_key == "solana" else "eth_blockNumber"

    @property
    def _head_params(self) -> list[object]:
        return [{"commitment": "confirmed"}] if self.network_key == "solana" else []

    @property
    def _allowed_methods(self) -> frozenset[str]:
        if self.network_key == "solana":
            return _SOLANA_READ_ONLY_METHODS
        return _EVM_READ_ONLY_METHODS

    async def _request(
        self,
        provider: _Provider,
        method: str,
        params: list[object],
    ) -> object:
        request_id = next(self._request_ids)
        body = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params,
        }
        for attempt in range(self.max_retries + 1):
            try:
                async with httpx.AsyncClient(
                    timeout=self.timeout_seconds,
                    follow_redirects=False,
                    transport=self.transport,
                ) as client:
                    response = await client.post(provider.endpoint, json=body)
            except httpx.RequestError:
                if attempt < self.max_retries:
                    await self.sleep(self._backoff(attempt))
                    continue
                raise MainnetRpcError(
                    self.network_key,
                    "transport_failure",
                    provider_id=provider.provider_id,
                ) from None

            if response.status_code in {408, 429} or response.status_code >= 500:
                if attempt < self.max_retries:
                    delay = (
                        self._retry_after(response.headers.get("Retry-After"))
                        if response.status_code == 429
                        else None
                    )
                    await self.sleep(delay if delay is not None else self._backoff(attempt))
                    continue
                category = "rate_limited" if response.status_code == 429 else "upstream_unavailable"
                raise MainnetRpcError(
                    self.network_key,
                    category,
                    provider_id=provider.provider_id,
                )
            if not response.is_success:
                raise MainnetRpcError(
                    self.network_key,
                    "http_rejected",
                    provider_id=provider.provider_id,
                )
            try:
                data = response.json()
            except ValueError:
                raise MainnetRpcError(
                    self.network_key,
                    "invalid_response",
                    provider_id=provider.provider_id,
                ) from None
            if (
                not isinstance(data, dict)
                or data.get("jsonrpc") != "2.0"
                or data.get("id") != request_id
            ):
                raise MainnetRpcError(
                    self.network_key,
                    "invalid_response",
                    provider_id=provider.provider_id,
                )
            if "error" in data:
                rpc_error = data["error"]
                if not isinstance(rpc_error, Mapping):
                    raise MainnetRpcError(
                        self.network_key,
                        "invalid_response",
                        provider_id=provider.provider_id,
                    )
                code = rpc_error.get("code")
                message = rpc_error.get("message")
                if type(code) is not int or not isinstance(message, str):
                    raise MainnetRpcError(
                        self.network_key,
                        "invalid_response",
                        provider_id=provider.provider_id,
                    )
                lower_message = message.lower()
                retryable = any(indicator in lower_message for indicator in _RETRYABLE_RPC_MESSAGES)
                if retryable and attempt < self.max_retries:
                    await self.sleep(self._backoff(attempt))
                    continue
                category = "upstream_unavailable" if retryable else "rpc_rejected"
                raise MainnetRpcError(
                    self.network_key,
                    category,
                    provider_id=provider.provider_id,
                )
            if "result" not in data:
                raise MainnetRpcError(
                    self.network_key,
                    "invalid_response",
                    provider_id=provider.provider_id,
                )
            return data["result"]
        raise MainnetRpcError(
            self.network_key,
            "request_retries_exhausted",
            provider_id=provider.provider_id,
        )

    def _validate_identity(self, provider: _Provider, result: object) -> str:
        if self.network_key == "solana":
            if result != SOLANA_MAINNET_GENESIS_HASH:
                raise MainnetRpcError(
                    self.network_key,
                    "network_mismatch",
                    provider_id=provider.provider_id,
                )
            return SOLANA_MAINNET_GENESIS_HASH
        if not isinstance(result, str) or not result.startswith("0x") or len(result) < 3:
            raise MainnetRpcError(
                self.network_key,
                "invalid_response",
                provider_id=provider.provider_id,
            )
        try:
            chain_id = int(result, 16)
        except ValueError:
            raise MainnetRpcError(
                self.network_key,
                "invalid_response",
                provider_id=provider.provider_id,
            ) from None
        expected_chain_id = EVM_MAINNET_CHAIN_IDS[self.network_key]
        if chain_id != expected_chain_id:
            raise MainnetRpcError(
                self.network_key,
                "network_mismatch",
                provider_id=provider.provider_id,
            )
        return str(expected_chain_id)

    def _parse_head(self, provider: _Provider, result: object) -> int:
        if self.network_key == "solana":
            if type(result) is int and result >= 0:
                return result
        elif isinstance(result, str) and result.startswith("0x") and len(result) > 2:
            try:
                head = int(result, 16)
            except ValueError:
                pass
            else:
                if head >= 0:
                    return head
        raise MainnetRpcError(
            self.network_key,
            "invalid_response",
            provider_id=provider.provider_id,
        )

    def _backoff(self, attempt: int) -> float:
        return min(0.1 * (2**attempt), 1.0)

    @staticmethod
    def _retry_after(value: str | None) -> float | None:
        if value is None:
            return None
        try:
            seconds = float(value)
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(value)
            except (TypeError, ValueError, OverflowError):
                return None
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=UTC)
            return min(max((retry_at - datetime.now(UTC)).total_seconds(), 0.0), 2.0)
        if not math.isfinite(seconds):
            return None
        return min(max(seconds, 0.0), 2.0)
