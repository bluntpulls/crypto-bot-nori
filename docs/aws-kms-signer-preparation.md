# AWS KMS signer preparation

This stage adds offline signature-format utilities and configuration/readiness fields only.
There is **no AWS KMS signer adapter**, no KMS connectivity check, and no production signer
approval. `TreasuryProductionSigner` remains an interface-backed adapter contract. Signing,
broadcasting, Mainnet/USDT operations, and financial execution remain disabled.

## Candidate AWS KMS requirements

For a future adapter, use an asymmetric signing key with:

- Key specification `ECC_SECG_P256K1`.
- Key usage `SIGN_VERIFY`.
- Signing algorithm `ECDSA_SHA_256`.
- `MessageType=DIGEST` for the already-computed 32-byte TRON transaction ID (Keccak-256).

Before enabling an adapter, verify these settings and the exact behavior against an isolated
AWS test key. The adapter must confirm the returned `KeyId` is the pinned key ARN and the
returned signing algorithm is the requested algorithm. AWS KMS returns ECDSA signatures in
DER format, while TRON expects a 65-byte recoverable signature (`r || s || recovery_id`).
Parse DER strictly, check scalar ranges, normalize high `s` to low `s`, and determine the
recovery ID by recovering the public key and comparing it with the pinned KMS public key.
Reject unsupported recovery IDs rather than guessing.

Retrieve the public key with `GetPublicKey`, require `ECC_SECG_P256K1` and `SIGN_VERIFY`,
decode the SubjectPublicKeyInfo DER, and derive the TRON address from the uncompressed
secp256k1 point. Compare that address to the configured Treasury identity before signing.
After signing, recover the key from the exact transaction digest and verify the recovered
address again. The offline helpers in `app/services/tron_kms_signature.py` implement only
DER parsing, signature normalization/recovery, and address checks; they do not call AWS or
sign transactions.

AWS KMS does not provide an application idempotency key for `Sign`. A timeout is therefore
ambiguous: do not automatically repeat the signing request. Preserve the existing durable
signing authorization and route unresolved attempts to the established recovery/manual-review
path. No retry may bypass the approval fingerprint or authorization checks.

## Key identity, rotation, and errors

Pin a full KMS key ARN and region in reviewed configuration; do not resolve a mutable alias at
signing time. The key must be enabled and match the pinned public-key fingerprint and Treasury
address. Reject wrong key ID, key specification, usage, algorithm, public-key/address mismatch,
malformed DER, invalid `r`/`s`, signature recovery mismatch, timeout, throttling, and provider
errors. Do not log request bytes, signatures, credentials, or key material. Signing retries
remain zero.

Rotate by provisioning and reviewing a separate key, verifying its public key and derived
address, updating the pinned ARN, and incrementing `TREASURY_INFRASTRUCTURE_VERSION`. Re-approve
affected intents after the infrastructure fingerprint changes. Retain the former key only as
long as required for audit and verification; never reuse an old approval for a new key.

## Optional SDK

The base application does not import boto3. The optional SDK is declared in
`requirements-aws-kms.txt` and may be installed with:

```powershell
python -m pip install -r requirements.txt -r requirements-aws-kms.txt
```

The SDK loader in `app/services/aws_kms_support.py` imports boto3 only when explicitly called.
If boto3 is missing, it raises `AwsKmsOptionalDependencyUnavailable`; it does not fall back to
local keys or another signer. This loader creates no client and makes no AWS request. No
application code calls it until a real adapter is implemented.

## Future isolated test environment checklist

- [ ] Use a separate AWS test account and a dedicated test region; do not reuse production
  accounts, roles, keys, or credentials.
- [ ] Create a test-only `ECC_SECG_P256K1`, `SIGN_VERIFY` key. Do not grant the application role
  key-creation or key-administration permissions.
- [ ] Give a dedicated workload role only the required key-scoped `kms:DescribeKey`,
  `kms:GetPublicKey`, and `kms:Sign` permissions.
- [ ] Pin the exact key ARN and region. Confirm key spec, key usage, signing algorithms, public
  key fingerprint, and derived TRON address before testing a sign request.
- [ ] Run the offline vectors first, then an explicitly approved non-production KMS test using
  a non-value-bearing transaction fixture. Verify the returned signature locally and record
  sanitized audit metadata only.
- [ ] Verify timeout, throttling, malformed-response, wrong-key, and wrong-address cases fail
  closed. Confirm no automatic retry after an ambiguous signing result.
- [ ] Revoke the test workload role/session and permissions after testing; disable the test key
  and schedule its deletion under the test account's retention policy.

No test account, credentials, key ARN, or live KMS validation is supplied or assumed by this
stage. Readiness reports KMS connectivity and signer identity as unknown, and production signer
approval as false.
