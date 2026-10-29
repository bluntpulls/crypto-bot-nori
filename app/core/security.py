"""Encryption helpers for custodial key vault."""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import Settings


class KeyVault:
    """Encrypts/decrypts private keys at rest. Plaintext never leaves memory intentionally."""

    def __init__(self, settings: Settings) -> None:
        if not settings.encryption_key:
            raise RuntimeError(
                "ENCRYPTION_KEY is required when custodial mode is enabled. "
                'Generate with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"'
            )
        self._fernet = Fernet(settings.encryption_key.encode())

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode()).decode()

    def decrypt(self, ciphertext: str) -> str:
        try:
            return self._fernet.decrypt(ciphertext.encode()).decode()
        except InvalidToken as exc:
            raise RuntimeError("Failed to decrypt wallet material") from exc


def generate_encryption_key() -> str:
    return Fernet.generate_key().decode()
