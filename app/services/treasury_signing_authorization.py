"""Independent approval validation for Treasury signing requests.

This module is read-only and does not sign, broadcast or call RPC. It validates
database approval state and reconstructs signing authorization inputs.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import financial_execution
from app.core.treasury_crypto import (
    CanonicalSigningField,
    TlvType,
    canonical_signing_fingerprint,
)
from app.database.models import (
    SupportedNetwork,
    TreasuryApprovalPolicy,
    TreasurySettlementIntent,
    TreasurySignerIdentity,
    TreasurySigningAuthorization,
)
from app.services.treasury_intent_service import TreasuryIntentService


class TreasurySigningAuthorizationError(RuntimeError):
    pass


class TreasurySigningAuthorizationService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def consume(
        self,
        *,
        replay_key: str,
        intent_id: UUID,
        signing_request_fingerprint: bytes,
        signer_public_key_fingerprint: bytes,
        payload_hash: bytes,
    ) -> TreasurySigningAuthorization:
        replay_key = replay_key.strip()
        if not replay_key:
            raise ValueError("Replay key is required")
        authorization = await self.session.scalar(
            select(TreasurySigningAuthorization)
            .where(TreasurySigningAuthorization.replay_key == replay_key)
            .with_for_update()
        )
        if authorization is None:
            raise LookupError("Signing authorization was not found")
        if authorization.status != "active":
            raise TreasurySigningAuthorizationError(
                "Signing authorization is already consumed or revoked"
            )
        if (
            authorization.intent_id != intent_id
            or authorization.signing_request_fingerprint
            != signing_request_fingerprint.hex()
            or authorization.signer_public_key_fingerprint
            != signer_public_key_fingerprint.hex()
            or authorization.payload_hash != payload_hash.hex()
        ):
            raise TreasurySigningAuthorizationError(
                "Signing authorization parameters mismatch"
            )
        authorization.status = "consumed"
        authorization.consumed_at = datetime.now(UTC)
        await self.session.flush()
        return authorization

    async def validate(
        self,
        *,
        intent_id: UUID,
        signing_request_fingerprint: bytes,
        signer_id: str,
        signer_public_key_fingerprint: bytes,
        payload_hash: bytes,
        replay_key: str,
        canonical_payload: bytes,
    ) -> TreasurySettlementIntent:
        financial_execution.assert_financial_execution_allowed(
            "Treasury signing authorization"
        )
        if len(signing_request_fingerprint) != 32:
            raise ValueError("Signing request fingerprint must be SHA-256")
        if len(signer_public_key_fingerprint) != 32:
            raise ValueError("Signer public-key fingerprint must be SHA-256")
        if len(payload_hash) != 32:
            raise ValueError("Payload hash must be SHA-256")
        if not canonical_payload:
            raise ValueError("Canonical network payload is required")
        if hashlib.sha256(canonical_payload).digest() != payload_hash:
            raise TreasurySigningAuthorizationError(
                "Payload hash does not match canonical payload"
            )
        if not signer_id.strip():
            raise ValueError("Signer ID is required")
        if not replay_key.strip() or len(replay_key) > 128:
            raise ValueError("Replay key is required")

        intent = await self.session.scalar(
            select(TreasurySettlementIntent)
            .where(TreasurySettlementIntent.id == intent_id)
            .with_for_update()
        )
        if intent is None:
            raise LookupError("Treasury settlement intent was not found")
        if intent.status != "approved":
            raise TreasurySigningAuthorizationError(
                "Signing requires an approved intent"
            )
        if intent.expires_at <= datetime.now(UTC):
            raise TreasurySigningAuthorizationError("Settlement intent has expired")

        policy = await self.session.scalar(
            select(TreasuryApprovalPolicy).where(
                TreasuryApprovalPolicy.treasury_account_id
                == intent.treasury_account_id,
                TreasuryApprovalPolicy.status == "active",
            )
        )
        if policy is None:
            raise TreasurySigningAuthorizationError(
                "No active Treasury approval policy"
            )

        try:
            valid = await TreasuryIntentService(
                self.session
            ).require_current_approvals(intent, lock=True)
        except RuntimeError as exc:
            raise TreasurySigningAuthorizationError(str(exc)) from exc

        network = await self.session.get(SupportedNetwork, intent.network_id)
        if network is None:
            raise TreasurySigningAuthorizationError("Signing network was not found")
        if network.key not in {"ethereum", "solana"}:
            raise TreasurySigningAuthorizationError("Signing network is not supported")
        if network.key == "ethereum" and (
            network.chain_id != 11155111 or not network.is_testnet
        ):
            raise TreasurySigningAuthorizationError("Only Sepolia signing is allowed")
        if network.key == "solana" and (
            network.chain_id != 103 or not network.is_testnet
        ):
            raise TreasurySigningAuthorizationError("Only Solana Devnet signing is allowed")

        signer = await self.session.scalar(
            select(TreasurySignerIdentity).where(
                TreasurySignerIdentity.treasury_account_id
                == intent.treasury_account_id,
                TreasurySignerIdentity.external_signer_id == signer_id,
                TreasurySignerIdentity.status == "active",
            )
        )
        signer_key_hex = signer_public_key_fingerprint.hex()
        if signer is None:
            raise TreasurySigningAuthorizationError("Signer is not active")
        if signer.public_key_fingerprint != signer_key_hex:
            raise TreasurySigningAuthorizationError(
                "Signer public-key fingerprint mismatch"
            )

        fee_decimal = Decimal(intent.estimated_network_fee)
        fee_scaled = fee_decimal * Decimal(10**18)
        if fee_scaled != fee_scaled.to_integral_value():
            raise TreasurySigningAuthorizationError(
                "Estimated network fee has invalid precision"
            )
        fee_base_units = int(fee_scaled)

        approval_fingerprints = b"".join(
            sorted(
                bytes.fromhex(approval.intent_fingerprint)
                for approval in valid
                if len(approval.intent_fingerprint) == 64
            )
        )
        network_name = "evm" if network.key == "ethereum" else "solana"
        canonical_fields = (
            CanonicalSigningField(1, TlvType.UUID, intent.id),
            CanonicalSigningField(2, TlvType.STRING, intent.policy_version),
            CanonicalSigningField(3, TlvType.STRING, intent.owner_identity),
            CanonicalSigningField(
                4,
                TlvType.ADDRESS,
                (intent.destination_address, network_name),
            ),
            CanonicalSigningField(
                5,
                TlvType.UINT256,
                int(intent.amount_base_units),
            ),
            CanonicalSigningField(6, TlvType.UINT256, fee_base_units),
            CanonicalSigningField(7, TlvType.STRING, network.key),
            CanonicalSigningField(8, TlvType.STRING, str(intent.asset_token_id)),
            CanonicalSigningField(9, TlvType.BYTES, payload_hash),
            CanonicalSigningField(10, TlvType.STRING, signer_id),
            CanonicalSigningField(11, TlvType.BYTES, approval_fingerprints),
            CanonicalSigningField(12, TlvType.STRING, replay_key),
            CanonicalSigningField(13, TlvType.BYTES, signer_public_key_fingerprint),
        )
        reconstructed = canonical_signing_fingerprint(canonical_fields)
        if reconstructed != signing_request_fingerprint:
            raise TreasurySigningAuthorizationError(
                "Signing request fingerprint mismatch"
            )

        request_hex = signing_request_fingerprint.hex()
        signer_key_hex = signer_public_key_fingerprint.hex()
        payload_hex = payload_hash.hex()
        existing = await self.session.scalar(
            select(TreasurySigningAuthorization).where(
                TreasurySigningAuthorization.replay_key == replay_key
            )
        )
        if existing is not None:
            if (
                existing.intent_id != intent.id
                or existing.signer_id != signer_id
                or existing.signing_request_fingerprint != request_hex
                or existing.signer_public_key_fingerprint != signer_key_hex
                or existing.payload_hash != payload_hex
            ):
                raise TreasurySigningAuthorizationError(
                    "Signing replay key is bound to different parameters"
                )
            if existing.status != "active":
                raise TreasurySigningAuthorizationError(
                    "Signing replay key is already consumed or revoked"
                )
            return intent

        self.session.add(
            TreasurySigningAuthorization(
                intent_id=intent.id,
                signer_id=signer_id,
                signer_public_key_fingerprint=signer_key_hex,
                signing_request_fingerprint=request_hex,
                payload_hash=payload_hex,
                replay_key=replay_key,
                status="active",
            )
        )
        await self.session.flush()
        return intent
