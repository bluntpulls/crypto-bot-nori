from __future__ import annotations

from uuid import uuid4

import pytest
from eth_account import Account

from app.blockchain.adapters.ethereum_mainnet_withdrawal import (
    EthereumMainnetWithdrawalAdapter,
)
from app.core.config import Settings
from app.services.ethereum_signing_provider import RemoteEthereumSigningProvider


def test_external_signer_is_absent_without_production_configuration() -> None:
    settings = Settings(_env_file=None, TELEGRAM_BOT_TOKEN="123456789:test")
    assert RemoteEthereumSigningProvider.from_settings(settings) is None


@pytest.mark.asyncio
async def test_external_signer_rejects_malformed_signature_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Response:
        status_code = 200
        is_success = True

        @staticmethod
        def json() -> dict[str, str]:
            return {"raw_transaction": "not-hex", "signer_id": "test-key"}

    class Client:
        async def __aenter__(self) -> Client:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def post(self, *_args: object, **_kwargs: object) -> Response:
            return Response()

    import app.services.ethereum_signing_provider as provider_module

    monkeypatch.setattr(provider_module.httpx, "AsyncClient", lambda **_kwargs: Client())
    provider = RemoteEthereumSigningProvider(
        service_url="https://signer.example",
        bearer_token="test-token",
        timeout_seconds=1,
    )

    with pytest.raises(RuntimeError, match="invalid signature"):
        await provider.sign_transaction(
            operation_id=uuid4(),
            sender="0x" + "1" * 40,
            transaction={"chainId": 1, "nonce": 0},
        )


@pytest.mark.asyncio
async def test_external_signer_sends_only_persisted_transaction_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = Account.create()
    transaction = {
        "chainId": 1,
        "nonce": 0,
        "to": "0x" + "2" * 40,
        "value": 10,
        "gas": 21_000,
        "maxPriorityFeePerGas": 1_000_000_000,
        "maxFeePerGas": 2_000_000_000,
        "data": b"",
    }
    signed = Account.sign_transaction(transaction, account.key)
    operation_id = uuid4()
    captured: dict[str, object] = {}

    class Response:
        status_code = 200
        is_success = True

        @staticmethod
        def json() -> dict[str, str]:
            return {
                "raw_transaction": "0x" + signed.raw_transaction.hex(),
                "signer_id": "test-key-hsm",
            }

    class Client:
        async def __aenter__(self) -> Client:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def post(self, url: str, **kwargs: object) -> Response:
            captured["url"] = url
            captured.update(kwargs)
            return Response()

    import app.services.ethereum_signing_provider as provider_module

    monkeypatch.setattr(provider_module.httpx, "AsyncClient", lambda **_kwargs: Client())
    provider = RemoteEthereumSigningProvider(
        service_url="https://signer.example",
        bearer_token="test-token",
        timeout_seconds=1,
    )
    result = await provider.sign_transaction(
        operation_id=operation_id,
        sender=account.address,
        transaction=transaction,
    )

    payload = captured["json"]
    assert isinstance(payload, dict)
    assert payload == {
        "operation_id": str(operation_id),
        "sender": account.address.lower(),
        "transaction": {
            **transaction,
            "data": "0x",
        },
    }
    assert captured["url"] == "https://signer.example/v1/ethereum/sign"
    assert captured["headers"] == {"Authorization": "Bearer test-token"}
    assert account.key.hex() not in repr(payload)
    assert result.raw_transaction == signed.raw_transaction
    assert result.signer_id == "test-key-hsm"


@pytest.mark.asyncio
@pytest.mark.parametrize(("network_key", "chain_id"), (("bsc", 56), ("polygon", 137)))
async def test_evm_signer_uses_shared_endpoint_with_explicit_network(
    monkeypatch: pytest.MonkeyPatch,
    network_key: str,
    chain_id: int,
) -> None:
    account = Account.create()
    transaction = {
        "chainId": chain_id,
        "nonce": 4,
        "to": "0x" + "2" * 40,
        "value": 10,
        "gas": 21_000,
        "gasPrice": 1_000_000_000,
        "data": b"",
    }
    signed = Account.sign_transaction(transaction, account.key)
    captured: dict[str, object] = {}

    class Response:
        status_code = 200
        is_success = True

        @staticmethod
        def json() -> dict[str, str]:
            return {
                "raw_transaction": "0x" + signed.raw_transaction.hex(),
                "signer_id": "test-key-hsm",
            }

    class Client:
        async def __aenter__(self) -> Client:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def post(self, url: str, **kwargs: object) -> Response:
            captured["url"] = url
            captured.update(kwargs)
            return Response()

    import app.services.ethereum_signing_provider as provider_module

    monkeypatch.setattr(provider_module.httpx, "AsyncClient", lambda **_kwargs: Client())
    provider = RemoteEthereumSigningProvider(
        service_url="https://signer.example",
        bearer_token="test-token",
        timeout_seconds=1,
        network_key=network_key,
    )
    operation_id = uuid4()
    await provider.sign_transaction(
        operation_id=operation_id,
        sender=account.address,
        transaction=transaction,
    )

    payload = captured["json"]
    assert isinstance(payload, dict)
    assert payload["operation_id"] == str(operation_id)
    assert payload["network_key"] == network_key
    assert payload["transaction"]["chainId"] == chain_id
    assert captured["url"] == "https://signer.example/v1/evm/sign"


@pytest.mark.parametrize("token_transfer", [False, True])
def test_signer_validation_accepts_native_and_erc20_withdrawals(
    token_transfer: bool,
) -> None:
    recipient = "0x" + "2" * 40
    contract = "0x" + "3" * 40
    if token_transfer:
        data = (
            bytes.fromhex("a9059cbb")
            + b"\x00" * 12
            + bytes.fromhex(recipient[2:])
            + (5_000_000).to_bytes(32, "big")
        )
        destination = contract
        value = 0
    else:
        data = b""
        destination = recipient
        value = 1_000_000_000_000_000
    transaction: dict[str, object] = {
        "chainId": 1,
        "nonce": 3,
        "to": destination,
        "value": value,
        "gas": 60_000 if token_transfer else 21_000,
        "maxPriorityFeePerGas": 1_000_000_000,
        "maxFeePerGas": 2_000_000_000,
        "data": data,
    }
    account = Account.create()
    transaction["from"] = account.address
    signed = Account.sign_transaction(transaction, account.key)
    expected = dict(transaction)
    expected.pop("from")

    EthereumMainnetWithdrawalAdapter._validate_signed_transaction(
        signed.raw_transaction,
        expected_transaction=expected,
        expected_sender=account.address,
    )


def test_signer_validation_rejects_wrong_chain_and_recipient() -> None:
    account = Account.create()
    expected_transaction: dict[str, object] = {
        "chainId": 1,
        "nonce": 3,
        "to": "0x" + "2" * 40,
        "value": 10,
        "gas": 21_000,
        "maxPriorityFeePerGas": 1_000_000_000,
        "maxFeePerGas": 2_000_000_000,
        "data": b"",
    }
    wrong_chain = dict(expected_transaction, chainId=5)
    wrong_chain_signed = Account.sign_transaction(wrong_chain, account.key)
    with pytest.raises(ValueError, match="failed validation"):
        EthereumMainnetWithdrawalAdapter._validate_signed_transaction(
            wrong_chain_signed.raw_transaction,
            expected_transaction=expected_transaction,
            expected_sender=account.address,
        )

    valid_signed = Account.sign_transaction(expected_transaction, account.key)
    wrong_recipient = dict(expected_transaction, to="0x" + "4" * 40)
    with pytest.raises(ValueError, match="failed validation"):
        EthereumMainnetWithdrawalAdapter._validate_signed_transaction(
            valid_signed.raw_transaction,
            expected_transaction=wrong_recipient,
            expected_sender=account.address,
        )
