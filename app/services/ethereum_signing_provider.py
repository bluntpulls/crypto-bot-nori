from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

import httpx
from eth_account import Account

from app.core.config import Settings

_RAW_TRANSACTION = re.compile(r"0x(?:[0-9a-fA-F]{2})+\Z")


@dataclass(frozen=True)
class SignedEthereumTransaction:
    raw_transaction: bytes
    signer_id: str


class EthereumSigningProvider(Protocol):
    async def sign_transaction(
        self,
        *,
        operation_id: UUID,
        sender: str,
        transaction: Mapping[str, object],
    ) -> SignedEthereumTransaction: ...


class LocalCustodialSigningProvider:
    """Sign with the encrypted custodial wallet key for a private deployment."""

    def __init__(self, private_key: str) -> None:
        if not private_key:
            raise ValueError("Custodial signing key is missing")
        self._private_key = private_key

    async def sign_transaction(
        self,
        *,
        operation_id: UUID,
        sender: str,
        transaction: Mapping[str, object],
    ) -> SignedEthereumTransaction:
        del operation_id
        signed = Account.sign_transaction(dict(transaction), self._private_key)
        recovered = Account.recover_transaction(signed.raw_transaction)
        if recovered.lower() != sender.lower():
            raise RuntimeError("Custodial signature does not match the wallet address")
        return SignedEthereumTransaction(
            raw_transaction=bytes(signed.raw_transaction),
            signer_id="custodial-local",
        )


class RemoteEthereumSigningProvider:
    """Request transaction signatures from an isolated KMS/HSM-backed signer."""

    def __init__(
        self,
        *,
        service_url: str,
        bearer_token: str,
        timeout_seconds: float,
        network_key: str = "ethereum",
    ) -> None:
        if not service_url.startswith("https://") or not bearer_token.strip():
            raise ValueError("External EVM signing service is not configured")
        if network_key not in {"ethereum", "bsc", "polygon", "arbitrum", "base"}:
            raise ValueError("External EVM signing service network is unsupported")
        self.service_url = service_url.rstrip("/")
        self._bearer_token = bearer_token
        self.timeout_seconds = timeout_seconds
        self.network_key = network_key

    async def sign_transaction(
        self,
        *,
        operation_id: UUID,
        sender: str,
        transaction: Mapping[str, object],
    ) -> SignedEthereumTransaction:
        payload = {
            "operation_id": str(operation_id),
            "sender": sender.lower(),
            "transaction": self._json_value(transaction),
        }
        endpoint = "/v1/ethereum/sign"
        if self.network_key != "ethereum":
            payload["network_key"] = self.network_key
            endpoint = "/v1/evm/sign"
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout_seconds,
                follow_redirects=False,
            ) as client:
                response = await client.post(
                    f"{self.service_url}{endpoint}",
                    headers={"Authorization": f"Bearer {self._bearer_token}"},
                    json=payload,
                )
        except httpx.RequestError:
            raise RuntimeError(
                "External EVM signing service could not be reached"
            ) from None
        if not response.is_success:
            raise RuntimeError(
                f"External EVM signing service returned HTTP {response.status_code}"
            )
        try:
            result = response.json()
        except ValueError:
            raise RuntimeError(
                "External EVM signing service returned invalid JSON"
            ) from None
        if not isinstance(result, dict):
            raise RuntimeError(
                "External EVM signing service returned an invalid response"
            )
        raw_transaction = result.get("raw_transaction")
        signer_id = result.get("signer_id")
        if (
            not isinstance(raw_transaction, str)
            or not _RAW_TRANSACTION.fullmatch(raw_transaction)
            or not isinstance(signer_id, str)
            or not signer_id.strip()
            or len(signer_id) > 128
        ):
            raise RuntimeError(
                "External EVM signing service returned an invalid signature"
            )
        return SignedEthereumTransaction(
            raw_transaction=bytes.fromhex(raw_transaction[2:]),
            signer_id=signer_id.strip(),
        )

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
    ) -> RemoteEthereumSigningProvider | None:
        service_url = settings.ethereum_signing_service_url.strip()
        token = settings.ethereum_signing_service_token.get_secret_value().strip()
        if not service_url and not token:
            return None
        return cls(
            service_url=service_url,
            bearer_token=token,
            timeout_seconds=settings.ethereum_signing_service_timeout_seconds,
        )

    @classmethod
    def from_evm_settings(
        cls,
        settings: Settings,
        network_key: str,
    ) -> RemoteEthereumSigningProvider | None:
        service_url = settings.evm_mainnet_signing_service_url.strip()
        token = settings.evm_mainnet_signing_service_token.get_secret_value().strip()
        if not service_url and not token:
            return None
        return cls(
            service_url=service_url,
            bearer_token=token,
            timeout_seconds=settings.evm_mainnet_signing_service_timeout_seconds,
            network_key=network_key,
        )

    @classmethod
    def _json_value(cls, value: object) -> object:
        if isinstance(value, bytes):
            return "0x" + value.hex()
        if isinstance(value, Mapping):
            return {
                str(key): cls._json_value(item)
                for key, item in value.items()
            }
        if isinstance(value, (tuple, list)):
            return [cls._json_value(item) for item in value]
        if value is None or isinstance(value, (bool, int, str)):
            return value
        raise TypeError("Ethereum signing request contains an unsupported value")
