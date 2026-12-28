# Treasury infrastructure readiness

This configuration validates interfaces for eventual TRON Mainnet USDT operations. It does not
enable Mainnet, USDT, signing, broadcasting, Treasury outbox release, or financial execution.
`FINANCIAL_EXECUTION_ENABLED` remains a hard-coded `False`; configuration validity is not
authorization to execute.

## Required configuration

The strict validator is applied when `DEPLOYMENT_ENV=production`. It requires:

- `TRON_MAINNET_RPC_URL` on the official `api.trongrid.io` HTTPS host and a separately operated
  `TRON_MAINNET_SECONDARY_RPC_URL` on a different HTTPS hostname.
- A distinct, reviewed provider identity for each RPC endpoint and a credential for each provider.
- `TREASURY_TRON_MAINNET_ADDRESS`, the fixed `tron_mainnet` network identity, the official
  `TRON_MAINNET_USDT_CONTRACT`, and six USDT decimals.
- A versioned infrastructure configuration, signer identity/provider, HTTPS signer endpoint,
  signer audience, and secret-manager reference.
- A broadcaster identity/provider, HTTPS endpoint, and secret-manager reference.
- Bounded RPC, signer, broadcaster, health, evidence-freshness, retry, and fee-cap settings.

Signing and broadcasting must have zero automatic retries. Signer or broadcaster credentials are
references such as `vault://...`, `aws-sm://...`, `gcp-sm://...`, or `env://...`, not credential
values. RPC keys are `SecretStr` settings loaded from the deployment secret manager/environment;
they are excluded from readiness output and infrastructure fingerprints. Rotate credentials only
through the secret manager and increment `TREASURY_INFRASTRUCTURE_VERSION` so existing approvals
cannot silently survive an untracked credential change.

The code checks endpoint syntax, the known primary TronGrid host, different provider IDs/hosts,
and agreement of read responses. Those checks cannot establish operator, ASN, ownership, or
failure-domain independence. Security review must verify those facts out of band. Do not configure
Shasta/Nile endpoints as Mainnet providers.

All execution and Treasury release/recovery switches must remain `false`. The global financial
execution gate is independent of every environment setting and cannot be enabled by this
validator.

## Signer boundary

`TreasuryProductionSigner` defines a typed transport contract. Requests bind the network, Treasury
address, approved intent fingerprint, exact unsigned transaction fingerprint, fee ceiling, and
idempotency key. A response must echo the request identity and contain signed transaction bytes;
the shared execution core independently validates those bytes against the exact approved call
before persisting them. The interface contains no private-key or decrypted-key return path.

No live signer transport is implemented or configured. A signer service/HSM/KMS must be deployed
separately, use workload identity or a secret-manager reference, enforce idempotency, and emit
auditable request/result metadata. A timeout is uncertain and must not trigger another signing
request. AWS KMS-specific preparation, offline secp256k1 signature vectors, optional SDK
installation, and the isolated test-account checklist are documented in
[aws-kms-signer-preparation.md](./aws-kms-signer-preparation.md). The preparation does not add
an AWS signer adapter or mark KMS available.

## Broadcaster boundary and recovery

`TreasuryProductionBroadcaster` defines a transport contract with explicit `accepted`, `rejected`,
and `uncertain` outcomes, the Mainnet network identity, transaction ID, idempotency key, and
payload fingerprint. The shared core persists the transaction ID and one-attempt record before
calling the transport. Transport retries are prohibited. The contract does not include a live
HTTP/RPC broadcasting implementation.

After a timeout, malformed response, rejection, or uncertain result:

1. Keep the worker stopped or leave it in its existing fail-closed recovery state.
2. Do not resubmit the signed transaction or clear a reservation.
3. Use the existing read-only reconciliation path to look up the persisted transaction ID through
   independent providers and require solidified-chain proof.
4. Route missing, contradictory, or unresolved evidence to manual review; preserve audit records
   and reservations until an authorized resolution.
5. Resume only after the incident/configuration change is reviewed and any required approval is
   recreated.

The execution approval stores a SHA-256 fingerprint of the non-secret infrastructure settings.
The database prevents changing that fingerprint after approval. Signing/broadcast authorization
rejects an absent or changed fingerprint. Re-approvals after a material infrastructure change
must use a newly reviewed payout intent.

## Readiness and shutdown

`GET /health/treasury-readiness` requires operator bearer authentication and returns configuration
validity, whether both RPC endpoints are configured, last persisted provider-agreement state,
liquidity-evidence freshness, signer and broadcaster configuration presence, Mainnet activation
state, and the financial-execution kill-switch state. It never returns addresses, provider URLs,
credentials, or key material.

The report uses only persisted evidence and performs no RPC request. Provider agreement is
`unknown` if no paired liquidity evidence is stored; stale or contradictory stored evidence
degrades the report. An `inactive` Mainnet state and a valid configuration still result in
`execution_permitted=false`. A report is an operational diagnostic, not an execution-readiness
certificate.

For shutdown, disable the relevant worker switches, stop the Treasury workers and deployment
processes, retain PostgreSQL/audit data, and inspect any in-flight or uncertain execution before
restarting. Never manually reset a broadcast attempt, release an uncertain reservation, or enable
Mainnet/USDT as part of routine shutdown.

Migration `0042_treasury_infra` adds the approval-bound configuration fingerprint and records
rejected broadcast outcomes. Downgrade is refused if it would discard either kind of evidence.
