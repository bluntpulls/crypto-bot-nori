"""Provider-neutral interfaces for isolated Treasury signing.

Implementations must keep private key material outside application memory.
This module deliberately contains no key generation or signing implementation.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class TreasurySignerIdentity:
    external_signer_id: str
    public_key_fingerprint: str
    custody_mode: str
    custody_provider: str


@dataclass(frozen=True)
class TreasurySigningAuthorization:
    signer_id: str
    audience: str
    intent_id: str
    network_key: str
    asset_id: str
    recipient: str
    amount_base_units: str


class TreasurySigningClient(Protocol):
    async def identity(
        self,
        *,
        authorization: TreasurySigningAuthorization,
    ) -> TreasurySignerIdentity:
        """Return the externally verified signer identity."""

    async def rotate(
        self,
        *,
        authorization: TreasurySigningAuthorization,
    ) -> TreasurySignerIdentity:
        """Request provider-side key rotation without returning private key material."""
