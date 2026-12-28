"""Offline mock-only Treasury signing pipeline.

This pipeline requests signatures only from mock providers. It does not create
keys, call RPC, use real provider credentials, broadcast, or execute settlement.
"""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.mock_treasury_signers import (
    MockEvmSecp256k1Signer,
    MockSolanaEd25519Signer,
)
from app.core.treasury_crypto import (
    CanonicalSigningField,
    EvmTreasuryTransaction,
    SolanaTreasuryTransaction,
    TlvType,
    canonical_signing_fingerprint,
    validate_evm_transaction,
    validate_solana_transaction,
)
from app.database.models import (
    SupportedNetwork,
    TreasuryApprovalPolicy,
    TreasurySettlementApproval,
    TreasurySettlementAuditEvent,
    TreasurySettlementIntent,
    TreasurySignatureRecord,
    TreasurySignerIdentity,
    TreasurySigningAuthorization,
)


class MockSigningPipelineError(RuntimeError):
    pass


class MockTreasurySigningPipeline:
    def __init__(
        self,
        session: AsyncSession,
        *,
        evm_provider: MockEvmSecp256k1Signer | None = None,
        solana_provider: MockSolanaEd25519Signer | None = None,
        timeout_seconds: float = 5.0,
    ) -> None:
        self.session = session
        self.evm_provider = evm_provider
        self.solana_provider = solana_provider
        self.timeout_seconds = timeout_seconds

    async def run(
        self,
        *,
        intent_id: UUID,
        signer_id: str,
        replay_key: str,
        signing_request_fingerprint: bytes,
        canonical_payload: bytes,
        evm_transaction: EvmTreasuryTransaction | None = None,
        solana_transaction: SolanaTreasuryTransaction | None = None,
    ) -> TreasurySignatureRecord:
        if len(signing_request_fingerprint) != 32:
            raise ValueError("Signing request fingerprint must be SHA-256")
        if not canonical_payload:
            raise ValueError("Canonical payload is required")
        payload_hash = hashlib.sha256(canonical_payload).digest()

        async with self.session.begin_nested():
            intent = await self.session.scalar(
                select(TreasurySettlementIntent)
                .where(TreasurySettlementIntent.id == intent_id)
                .with_for_update()
            )
            if intent is None:
                raise LookupError("Treasury settlement intent was not found")
            if intent.status != "approved":
                raise MockSigningPipelineError("Intent is not approved")
            if intent.expires_at <= datetime.now(UTC):
                raise MockSigningPipelineError("Intent has expired")

            network = await self.session.get(SupportedNetwork, intent.network_id)
            if network is None:
                raise MockSigningPipelineError("Network was not found")
            if network.key not in {"ethereum", "solana"}:
                raise MockSigningPipelineError("Unsupported mock network")
            if network.key == "ethereum" and (
                network.chain_id != 11155111 or not network.is_testnet
            ):
                raise MockSigningPipelineError("Only Sepolia is allowed")
            if network.key == "solana" and (
                network.chain_id != 103 or not network.is_testnet
            ):
                raise MockSigningPipelineError("Only Solana Devnet is allowed")

            signer = await self.session.scalar(
                select(TreasurySignerIdentity).where(
                    TreasurySignerIdentity.treasury_account_id
                    == intent.treasury_account_id,
                    TreasurySignerIdentity.external_signer_id == signer_id,
                    TreasurySignerIdentity.status == "active",
                )
            )
            if signer is None:
                raise MockSigningPipelineError("Signer is inactive or unknown")

            policy = await self.session.scalar(
                select(TreasuryApprovalPolicy).where(
                    TreasuryApprovalPolicy.treasury_account_id
                    == intent.treasury_account_id,
                    TreasuryApprovalPolicy.status == "active",
                )
            )
            if policy is None:
                raise MockSigningPipelineError("Approval policy is inactive")

            approvals = list(
                (
                    await self.session.scalars(
                        select(TreasurySettlementApproval).where(
                            TreasurySettlementApproval.intent_id == intent.id
                        )
                    )
                ).all()
            )
            now = datetime.now(UTC)
            valid = []
            for approval in approvals:
                if approval.status != "granted":
                    continue
                if approval.revoked_at is not None:
                    continue
                if (
                    approval.approval_expires_at is None
                    or approval.approval_expires_at <= now
                ):
                    continue
                if approval.intent_fingerprint != intent.intent_fingerprint:
                    raise MockSigningPipelineError("Approval fingerprint mismatch")
                valid.append(approval)

            required = 2 if policy.requires_two_approvers else 1
            if len(valid) < required:
                raise MockSigningPipelineError("Missing required approvals")
            if policy.requires_two_approvers:
                actors = {approval.actor_identity for approval in valid}
                if len(valid) != len(actors):
                    raise MockSigningPipelineError("Duplicate approver identity")
                if intent.owner_identity in actors:
                    raise MockSigningPipelineError("Owner self-approval prohibited")

            authorization = await self.session.scalar(
                select(TreasurySigningAuthorization).where(
                    TreasurySigningAuthorization.replay_key == replay_key,
                    TreasurySigningAuthorization.status == "active",
                )
            )
            if authorization is None:
                raise MockSigningPipelineError("Active signing authorization not found")
            if authorization.intent_id != intent.id:
                raise MockSigningPipelineError("Authorization intent mismatch")
            if authorization.signer_id != signer_id:
                raise MockSigningPipelineError("Authorization signer mismatch")
            if (
                authorization.signing_request_fingerprint
                != signing_request_fingerprint.hex()
            ):
                raise MockSigningPipelineError("Signing request mismatch")
            if authorization.payload_hash != payload_hash.hex():
                raise MockSigningPipelineError("Payload substitution detected")

            approval_fingerprints = b"".join(
                sorted(bytes.fromhex(item.intent_fingerprint) for item in valid)
            )
            fee_base_units = int(intent.estimated_network_fee * 10**18)
            canonical_fields = (
                CanonicalSigningField(1, TlvType.UUID, intent.id),
                CanonicalSigningField(2, TlvType.STRING, intent.policy_version),
                CanonicalSigningField(3, TlvType.STRING, intent.owner_identity),
                CanonicalSigningField(
                    4,
                    TlvType.ADDRESS,
                    (
                        intent.destination_address,
                        "evm" if network.key == "ethereum" else "solana",
                    ),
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
                CanonicalSigningField(
                    13,
                    TlvType.BYTES,
                    bytes.fromhex(signer.public_key_fingerprint),
                ),
            )
            if (
                canonical_signing_fingerprint(canonical_fields)
                != signing_request_fingerprint
            ):
                raise MockSigningPipelineError("Canonical signing request mismatch")

            if network.key == "ethereum":
                if evm_transaction is None:
                    raise MockSigningPipelineError("EVM transaction is required")
                validate_evm_transaction(evm_transaction)
                if evm_transaction.transaction_digest != payload_hash:
                    raise MockSigningPipelineError("EVM payload digest mismatch")
                if self.evm_provider is None:
                    raise MockSigningPipelineError("Mock EVM provider is not configured")
                provider = self.evm_provider
                provider_type = "mock_evm"
                payload_to_sign = evm_transaction.transaction_digest
            else:
                if solana_transaction is None:
                    raise MockSigningPipelineError("Solana transaction is required")
                validate_solana_transaction(solana_transaction)
                if hashlib.sha256(solana_transaction.serialized_message).digest() != payload_hash:
                    raise MockSigningPipelineError("Solana payload hash mismatch")
                if self.solana_provider is None:
                    raise MockSigningPipelineError("Mock Solana provider is not configured")
                provider = self.solana_provider
                provider_type = "mock_solana"
                payload_to_sign = solana_transaction.serialized_message

            authorization.status = "consumed"
            authorization.consumed_at = datetime.now(UTC)
            await self.session.flush()

            try:
                mock_signature = await asyncio.wait_for(
                    provider.sign(payload_to_sign),
                    timeout=self.timeout_seconds,
                )
            except TimeoutError as exc:
                authorization.status = "active"
                authorization.consumed_at = None
                await self.session.flush()
                raise MockSigningPipelineError("Mock provider timeout") from exc
            except Exception as exc:
                authorization.status = "active"
                authorization.consumed_at = None
                await self.session.flush()
                raise MockSigningPipelineError(
                    "Mock provider signing failed"
                ) from exc

            if (
                mock_signature.public_key_fingerprint
                != signer.public_key_fingerprint
            ):
                raise MockSigningPipelineError("Mock signer public-key mismatch")

            if provider_type == "mock_evm":
                if not isinstance(provider, MockEvmSecp256k1Signer):
                    raise MockSigningPipelineError("Invalid mock EVM provider")
                provider.verify(payload_to_sign, mock_signature)
            else:
                if not isinstance(provider, MockSolanaEd25519Signer):
                    raise MockSigningPipelineError("Invalid mock Solana provider")
                provider.verify(payload_to_sign, mock_signature)

            signature_fingerprint = hashlib.sha256(
                mock_signature.signature
            ).hexdigest()
            record = TreasurySignatureRecord(
                intent_id=intent.id,
                authorization_id=authorization.id,
                provider_type=provider_type,
                signer_id=signer_id,
                public_key_fingerprint=mock_signature.public_key_fingerprint,
                payload_hash=payload_hash.hex(),
                signature_fingerprint=signature_fingerprint,
                signature_format=mock_signature.signature_format,
            )
            self.session.add(record)
            await self.session.flush()
            self.session.add(
                TreasurySettlementAuditEvent(
                    intent_id=intent.id,
                    actor_identity=signer_id,
                    event_type="mock_signature_verified",
                    event_details=str(
                        {
                            "provider_type": provider_type,
                            "signature_format": mock_signature.signature_format,
                            "signature_fingerprint": signature_fingerprint,
                            "payload_hash": payload_hash.hex(),
                        }
                    ),
                )
            )
            await self.session.flush()
            return record
