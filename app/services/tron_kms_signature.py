from __future__ import annotations

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import (
    decode_dss_signature,
    encode_dss_signature,
)
from eth_keys.constants import SECPK1_N
from eth_keys.datatypes import PublicKey, Signature
from eth_keys.exceptions import BadSignature
from tronpy.keys import to_base58check_address

from app.services.tron_wallet import validate_tron_address

_SECP256K1_HALF_N = SECPK1_N // 2
_DIGEST_LENGTH_BYTES = 32
_SIGNATURE_LENGTH_BYTES = 65


class TronKmsSignatureError(ValueError):
    """KMS signature material is malformed or does not match the expected key."""


def parse_kms_der_ecdsa_signature(signature_der: bytes) -> tuple[int, int]:
    if not isinstance(signature_der, bytes) or not 8 <= len(signature_der) <= 72:
        raise TronKmsSignatureError("KMS returned malformed DER signature bytes")
    try:
        r, s = decode_dss_signature(signature_der)
    except (TypeError, ValueError) as exc:
        raise TronKmsSignatureError("KMS returned malformed DER signature bytes") from exc
    if (
        encode_dss_signature(r, s) != signature_der
        or not 1 <= r < SECPK1_N
        or not 1 <= s < SECPK1_N
    ):
        raise TronKmsSignatureError("KMS returned a noncanonical ECDSA signature")
    return r, s


def normalize_ecdsa_low_s(r: int, s: int) -> tuple[int, int, bool]:
    if type(r) is not int or type(s) is not int:
        raise TronKmsSignatureError("ECDSA signature scalars must be integers")
    if not 1 <= r < SECPK1_N or not 1 <= s < SECPK1_N:
        raise TronKmsSignatureError("ECDSA signature scalar is outside secp256k1 range")
    if s > _SECP256K1_HALF_N:
        return r, SECPK1_N - s, True
    return r, s, False


def tron_address_from_kms_public_key(public_key_der: bytes) -> str:
    if not isinstance(public_key_der, bytes) or not public_key_der:
        raise TronKmsSignatureError("KMS public key is missing")
    try:
        public_key = serialization.load_der_public_key(public_key_der)
    except (TypeError, ValueError, UnsupportedAlgorithm) as exc:
        raise TronKmsSignatureError("KMS public key is not valid DER") from exc
    if (
        not isinstance(public_key, ec.EllipticCurvePublicKey)
        or public_key.curve.name != "secp256k1"
    ):
        raise TronKmsSignatureError("KMS public key must use secp256k1")
    try:
        encoded_point = public_key.public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint,
        )
        key = PublicKey(encoded_point[1:])
    except (TypeError, ValueError) as exc:
        raise TronKmsSignatureError("KMS public key point is invalid") from exc
    return validate_tron_address(
        to_base58check_address(b"\x41" + key.to_canonical_address())
    )


def recover_tron_address(digest: bytes, signature: bytes) -> str:
    if not isinstance(digest, bytes) or len(digest) != _DIGEST_LENGTH_BYTES:
        raise TronKmsSignatureError("TRON transaction digest must be exactly 32 bytes")
    if not isinstance(signature, bytes) or len(signature) != _SIGNATURE_LENGTH_BYTES:
        raise TronKmsSignatureError("TRON signature must contain exactly 65 bytes")
    r = int.from_bytes(signature[:32], "big")
    s = int.from_bytes(signature[32:64], "big")
    recovery_id = signature[64]
    if (
        recovery_id not in (0, 1)
        or not 1 <= r < SECPK1_N
        or not 1 <= s <= _SECP256K1_HALF_N
    ):
        raise TronKmsSignatureError("TRON signature scalars or recovery ID are invalid")
    try:
        recovered = Signature(vrs=(recovery_id, r, s)).recover_public_key_from_msg_hash(
            digest
        )
    except (BadSignature, ValueError) as exc:
        raise TronKmsSignatureError("TRON signature could not recover a public key") from exc
    return validate_tron_address(
        to_base58check_address(b"\x41" + recovered.to_canonical_address())
    )


def kms_der_signature_to_tron_signature(
    *,
    signature_der: bytes,
    digest: bytes,
    public_key_der: bytes,
    expected_treasury_address: str,
) -> bytes:
    if not isinstance(digest, bytes) or len(digest) != _DIGEST_LENGTH_BYTES:
        raise TronKmsSignatureError("TRON transaction digest must be exactly 32 bytes")
    try:
        expected_address = validate_tron_address(expected_treasury_address)
    except ValueError as exc:
        raise TronKmsSignatureError("Expected Treasury address is invalid") from exc
    if tron_address_from_kms_public_key(public_key_der) != expected_address:
        raise TronKmsSignatureError("Pinned KMS public key does not match the Treasury address")

    r, s = parse_kms_der_ecdsa_signature(signature_der)
    r, s, _ = normalize_ecdsa_low_s(r, s)
    try:
        public_key = serialization.load_der_public_key(public_key_der)
    except (TypeError, ValueError, UnsupportedAlgorithm) as exc:
        raise TronKmsSignatureError("KMS public key is not valid DER") from exc
    if not isinstance(public_key, ec.EllipticCurvePublicKey):
        raise TronKmsSignatureError("KMS public key must be an elliptic-curve key")
    encoded_point = public_key.public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    expected_public_key = PublicKey(encoded_point[1:])

    for recovery_id in (0, 1):
        try:
            recovered = Signature(vrs=(recovery_id, r, s)).recover_public_key_from_msg_hash(
                digest
            )
        except (BadSignature, ValueError):
            continue
        if recovered == expected_public_key:
            recoverable = (
                r.to_bytes(32, "big")
                + s.to_bytes(32, "big")
                + bytes((recovery_id,))
            )
            if recover_tron_address(digest, recoverable) != expected_address:
                raise TronKmsSignatureError("Recovered signature address did not match Treasury")
            return recoverable
    raise TronKmsSignatureError("KMS signature does not match the pinned Treasury public key")
