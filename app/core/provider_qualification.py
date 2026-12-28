"""Read-only provider capability metadata for Stage 2.6.3.1."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ProviderCurveResult:
    provider: str
    curve: str
    key_spec: str
    signing_algorithm: str
    protection_level: str
    message_semantics: str
    signature_format: str
    region_status: str
    live_verified: bool


PROVIDER_RESULTS = (
    ProviderCurveResult(
        provider="AWS KMS",
        curve="secp256k1",
        key_spec="ECC_SECG_P256K1",
        signing_algorithm="ECDSA_SHA_256",
        protection_level="AWS KMS HSM; exact custom-store tier must be verified",
        message_semantics="DIGEST for an already-computed SHA-256 digest",
        signature_format="DER X9.62",
        region_status="Region availability must be tested per account",
        live_verified=False,
    ),
    ProviderCurveResult(
        provider="AWS KMS",
        curve="Ed25519",
        key_spec="ECC_NIST_EDWARDS25519",
        signing_algorithm="ED25519_SHA_512 or ED25519_PH_SHA_512",
        protection_level="AWS KMS HSM; exact custom-store tier must be verified",
        message_semantics="RAW for ED25519_SHA_512; DIGEST for prehash variant",
        signature_format="64-byte Ed25519 signature",
        region_status="Region availability must be tested per account",
        live_verified=False,
    ),
    ProviderCurveResult(
        provider="Google Cloud KMS",
        curve="secp256k1",
        key_spec="Vendor verification required",
        signing_algorithm="Vendor verification required",
        protection_level="HSM or HSM_SINGLE_TENANT when available",
        message_semantics="asymmetricSign digest or data only; exact mode verification required",
        signature_format="Provider-native or DER; verify exact output",
        region_status="Region and algorithm pair must be tested",
        live_verified=False,
    ),
    ProviderCurveResult(
        provider="Google Cloud KMS",
        curve="Ed25519",
        key_spec="Vendor verification required",
        signing_algorithm="Vendor verification required",
        protection_level="HSM or HSM_SINGLE_TENANT when available",
        message_semantics="exact data/digest semantics must be verified",
        signature_format="64-byte Ed25519 signature",
        region_status="Region and algorithm pair must be tested",
        live_verified=False,
    ),
)
