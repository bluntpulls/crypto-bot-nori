# TRON custodial launch checklist

This document lists the operator configuration still required for controlled
TRON Mainnet launch. It does not enable Mainnet execution or disable the
application financial execution guard.

## Key custody

- Set `CUSTODIAL_ENABLED=true`.
- Set `ENCRYPTION_KEY` to a Fernet key kept outside PostgreSQL and the source
  repository.
- Protect the key in the deployment secret manager and document its rotation
  procedure.
- Keep `FINANCIAL_EXECUTION_ENABLED=False` until all independent Mainnet
  verification is complete.

TRON Mainnet private-key signing is fail-closed in application code. Mainnet
withdrawals require the existing external signer/broadcaster infrastructure.

## Mainnet infrastructure

Configure:

- `NETWORK_MODE=mainnet`
- `TRON_MAINNET_RPC_URL`
- `TRON_MAINNET_API_KEY`
- `TRON_MAINNET_SECONDARY_RPC_URL`
- `TRON_MAINNET_SECONDARY_API_KEY`
- `TRON_MAINNET_PRIMARY_PROVIDER_ID`
- `TRON_MAINNET_SECONDARY_PROVIDER_ID`
- `TREASURY_TRON_MAINNET_ADDRESS`
- `TREASURY_SIGNING_ENABLED=true`
- `TREASURY_SIGNING_MODE=external_signer`, `hsm`, or `kms`
- `TREASURY_SIGNING_AUTHORIZATION_AUDIENCE`
- `TREASURY_SIGNER_PROVIDER_ID`
- `TREASURY_SIGNER_ID`
- `TREASURY_SIGNER_ENDPOINT`
- `TREASURY_SIGNER_CREDENTIALS_REF`
- `TREASURY_BROADCASTER_PROVIDER_ID`
- `TREASURY_BROADCASTER_ENDPOINT`
- `TREASURY_BROADCASTER_CREDENTIALS_REF`
- `TREASURY_INFRASTRUCTURE_VERSION`

AWS KMS deployments also require `TREASURY_AWS_KMS_REGION` and
`TREASURY_AWS_KMS_KEY_ARN`.

## Activation

Activate the TRON Mainnet network and USDT token only after the external
configuration has been independently verified. The customer route remains
inactive by default.

Migration `0074_withdrawal_pin_security` adds encrypted-PIN security state:

- `withdrawal_pin_hash`
- `withdrawal_pin_failed_attempts`
- `withdrawal_pin_locked_until`
- `withdrawal_pin_updated_at`

## Launch validation

Before considering a controlled launch:

1. Run PostgreSQL migration 0074 and Alembic current/check.
2. Verify database, network, token, signer, RPC, and owner identities.
3. Run all TRON deposit and withdrawal regression tests.
4. Verify one authorized test deposit and one independently observed rejection.
5. Verify real signing and broadcast with explicitly approved test funds.
6. Confirm restart and reconciliation behavior.
7. Obtain operator authorization for the applicable legal requirements.
