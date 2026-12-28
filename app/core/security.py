"""Encryption helpers for custodial key vault."""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from app.core.config import Settings


class KeyVault:
    """Encrypts/decrypts private keys at rest. Plaintext never leaves memory intentionally."""

    def __init__(self, settings: Settings) -> None:
        current = (settings.encryption_key or "").strip()
        if not current:
            raise RuntimeError(
                "ENCRYPTION_KEY is required when custodial mode is enabled. "
                "Generate with: python -c "
                '"from cryptography.fernet import Fernet; '
                'print(Fernet.generate_key().decode())"'
            )
        fernets = [Fernet(current.encode())]
        previous = (getattr(settings, "encryption_key_previous", "") or "").strip()
        if previous and previous != current:
            fernets.append(Fernet(previous.encode()))
        self._fernet = MultiFernet(fernets)

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode()).decode()

    def decrypt(self, ciphertext: str) -> str:
        try:
            return self._fernet.decrypt(ciphertext.encode()).decode()
        except InvalidToken as exc:
            raise RuntimeError("Failed to decrypt wallet material") from exc


def generate_encryption_key() -> str:
    return Fernet.generate_key().decode()
