"""Mock-only isolated Treasury signing providers.

No real provider credentials, private keys, RPC, or broadcasts are used.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Protocol

from eth_account import Account
from eth_account.datastructures import HexBytes
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from solders.signature import Signature


@dataclass(frozen=True)
class MockSignature:
    signature: bytes
    signature_format: str
    public_key: bytes
    public_key_fingerprint: str


class MockTreasurySigner(Protocol):
    provider_type: str

    async def sign(self, payload: bytes) -> MockSignature:
        ...


class MockEvmSecp256k1Signer:
    provider_type = "mock_evm"

    def __init__(self, test_private_key_hex: str) -> None:
        key = test_private_key_hex.removeprefix("0x")
        if len(key) != 64:
            raise ValueError("Mock EVM test key must be 32 bytes")
        self._account = Account.from_key("0x" + key)
        self.public_key = bytes(self._account._key_obj.public_key.to_bytes())
        self.public_key_fingerprint = hashlib.sha256(self.public_key).hexdigest()
        self.address = self._account.address

    async def sign(self, payload: bytes) -> MockSignature:
        if len(payload) != 32:
            raise ValueError("Mock EVM provider requires a 32-byte digest")
        signed = self._account.unsafe_sign_hash(payload)
        signature = bytes(signed.signature)
        return MockSignature(
            signature=signature,
            signature_format="raw-rsv-65",
            public_key=self.public_key,
            public_key_fingerprint=self.public_key_fingerprint,
        )

    def verify(self, payload: bytes, signature: MockSignature) -> str:
        if len(signature.signature) != 65:
            raise ValueError("Invalid mock EVM signature length")
        r = int.from_bytes(signature.signature[:32], "big")
        s = int.from_bytes(signature.signature[32:64], "big")
        recovery_id = signature.signature[64]
        if r <= 0 or s <= 0 or recovery_id not in (0, 1, 27, 28):
            raise ValueError("Invalid mock EVM signature")
        normalized = r.to_bytes(32, "big") + s.to_bytes(32, "big") + bytes(
            [recovery_id + 27 if recovery_id < 2 else recovery_id]
        )
        try:
            recovered = Account._recover_hash(
                HexBytes(payload),
                signature=HexBytes(normalized),
            )
        except Exception as exc:
            raise ValueError("Invalid mock EVM signature") from exc
        if recovered.lower() != self.address.lower():
            raise ValueError("Mock EVM signature does not match registered address")
        return recovered


class MockSolanaEd25519Signer:
    provider_type = "mock_solana"

    def __init__(self, test_seed: bytes) -> None:
        if len(test_seed) != 32:
            raise ValueError("Mock Solana test seed must be 32 bytes")
        self._keypair = Keypair.from_seed(test_seed)
        self.public_key = bytes(self._keypair.pubkey())
        self.public_key_fingerprint = hashlib.sha256(self.public_key).hexdigest()

    async def sign(self, payload: bytes) -> MockSignature:
        if not payload:
            raise ValueError("Mock Solana provider requires a serialized message")
        signature = bytes(self._keypair.sign_message(payload))
        return MockSignature(
            signature=signature,
            signature_format="raw-ed25519-64",
            public_key=self.public_key,
            public_key_fingerprint=self.public_key_fingerprint,
        )

    def verify(self, payload: bytes, signature: MockSignature) -> None:
        if len(signature.signature) != 64:
            raise ValueError("Invalid mock Ed25519 signature length")
        if signature.signature == b"\x00" * 64:
            raise ValueError("Invalid mock Ed25519 signature")
        try:
            Signature.from_bytes(signature.signature).verify(
                Pubkey.from_bytes(signature.public_key),
                payload,
            )
        except Exception as exc:
            raise ValueError("Invalid mock Ed25519 signature") from exc
