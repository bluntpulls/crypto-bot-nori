from __future__ import annotations

from types import ModuleType

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from eth_keys.constants import SECPK1_N
from eth_keys.datatypes import PrivateKey

from app.services.aws_kms_support import (
    AwsKmsOptionalDependencyUnavailable,
    load_boto3,
)
from app.services.tron_kms_signature import (
    TronKmsSignatureError,
    kms_der_signature_to_tron_signature,
    normalize_ecdsa_low_s,
    parse_kms_der_ecdsa_signature,
    recover_tron_address,
    tron_address_from_kms_public_key,
)
from app.services.tron_wallet import tron_address_from_private_key

# Test-only key material. Never use this key or its address outside offline tests.
_TEST_ONLY_PRIVATE_KEY = bytes.fromhex("00" * 31 + "01")
_TEST_ONLY_DIGEST = bytes.fromhex("11" * 32)


def _test_public_key_der(private_key: PrivateKey) -> bytes:
    point = b"\x04" + private_key.public_key.to_bytes()
    public_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256K1(), point)
    return public_key.public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )


def _test_signature() -> tuple[PrivateKey, bytes, int, int]:
    private_key = PrivateKey(_TEST_ONLY_PRIVATE_KEY)
    signature = private_key.sign_msg_hash(_TEST_ONLY_DIGEST)
    return (
        private_key,
        encode_dss_signature(signature.r, signature.s),
        signature.r,
        signature.s,
    )


def test_parses_der_signature_and_rejects_malformed_or_out_of_range_values() -> None:
    _, signature_der, expected_r, expected_s = _test_signature()

    assert parse_kms_der_ecdsa_signature(signature_der) == (expected_r, expected_s)
    for malformed in (b"", b"\x30\x00", encode_dss_signature(0, 1)):
        with pytest.raises(TronKmsSignatureError):
            parse_kms_der_ecdsa_signature(malformed)


def test_normalizes_high_s_before_recoverable_signature_construction() -> None:
    private_key, signature_der, r, s = _test_signature()
    high_s = SECPK1_N - s
    high_s_der = encode_dss_signature(r, high_s)
    treasury_address = tron_address_from_private_key(_TEST_ONLY_PRIVATE_KEY.hex())

    assert normalize_ecdsa_low_s(r, high_s) == (r, s, True)
    recoverable = kms_der_signature_to_tron_signature(
        signature_der=high_s_der,
        digest=_TEST_ONLY_DIGEST,
        public_key_der=_test_public_key_der(private_key),
        expected_treasury_address=treasury_address,
    )

    assert len(recoverable) == 65
    assert int.from_bytes(recoverable[32:64], "big") == s
    assert recover_tron_address(_TEST_ONLY_DIGEST, recoverable) == treasury_address


def test_der_signature_recovers_test_key_and_derives_tron_address() -> None:
    private_key, signature_der, _, _ = _test_signature()
    public_key_der = _test_public_key_der(private_key)
    expected_address = tron_address_from_private_key(_TEST_ONLY_PRIVATE_KEY.hex())

    assert tron_address_from_kms_public_key(public_key_der) == expected_address
    recoverable = kms_der_signature_to_tron_signature(
        signature_der=signature_der,
        digest=_TEST_ONLY_DIGEST,
        public_key_der=public_key_der,
        expected_treasury_address=expected_address,
    )
    assert recover_tron_address(_TEST_ONLY_DIGEST, recoverable) == expected_address


def test_rejects_wrong_digest_and_public_key_address_mismatch() -> None:
    private_key, signature_der, _, _ = _test_signature()
    public_key_der = _test_public_key_der(private_key)
    expected_address = tron_address_from_private_key(_TEST_ONLY_PRIVATE_KEY.hex())

    with pytest.raises(TronKmsSignatureError, match="does not match"):
        kms_der_signature_to_tron_signature(
            signature_der=signature_der,
            digest=bytes.fromhex("22" * 32),
            public_key_der=public_key_der,
            expected_treasury_address=expected_address,
        )

    other_private_key = PrivateKey((2).to_bytes(32, "big"))
    with pytest.raises(TronKmsSignatureError, match="does not match"):
        kms_der_signature_to_tron_signature(
            signature_der=signature_der,
            digest=_TEST_ONLY_DIGEST,
            public_key_der=_test_public_key_der(other_private_key),
            expected_treasury_address=expected_address,
        )


def test_rejects_non_secp256k1_kms_public_key() -> None:
    other_key = ec.generate_private_key(ec.SECP256R1())
    public_key_der = other_key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )

    with pytest.raises(TronKmsSignatureError, match="secp256k1"):
        tron_address_from_kms_public_key(public_key_der)


def test_missing_optional_boto3_fails_closed_without_a_client_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.services.aws_kms_support as support

    def missing_sdk(name: str) -> ModuleType:
        raise ModuleNotFoundError("test-only missing optional SDK", name=name)

    monkeypatch.setattr(support.importlib, "import_module", missing_sdk)
    with pytest.raises(AwsKmsOptionalDependencyUnavailable, match="optional boto3"):
        load_boto3()
