# Mainnet infrastructure readiness

## Safety status

Mainnet financial execution remains disabled. `FINANCIAL_EXECUTION_ENABLED` is still hard-coded
to `False`, and application settings continue to require `NETWORK_MODE=testnet`. The Mainnet RPC
clients in this change are read-only and do not provide a broadcast method.

The EVM and Solana read-only RPC pools accept one primary endpoint and an optional secondary
endpoint. Configure them through the secret manager or environment using:

- `ETHEREUM_MAINNET_RPC_URL` and `ETHEREUM_MAINNET_SECONDARY_RPC_URL`
- `BSC_MAINNET_RPC_URL` and `BSC_MAINNET_SECONDARY_RPC_URL`
- `POLYGON_MAINNET_RPC_URL` and `POLYGON_MAINNET_SECONDARY_RPC_URL`
- `SOLANA_MAINNET_RPC_URL` and `SOLANA_MAINNET_SECONDARY_RPC_URL`
- `MAINNET_RPC_TIMEOUT_SECONDS` and `MAINNET_RPC_MAX_RETRIES`

RPC URL settings are `SecretStr` values. Endpoints must use HTTPS. The optional secondary must
use a different hostname. Each request checks the configured Mainnet identity before forwarding
the requested read-only method. Transient transport failures, HTTP 408/429/5xx responses, and
recognized rate-limit RPC errors receive bounded retries; failover is only to the explicitly
configured secondary. Identity mismatches fail immediately. Request URLs and provider response
bodies are not included in raised error messages.

TRON continues to use its existing `TronMainnetProviderPair`, which rejects Shasta/Nile endpoints
and requires independent configured providers for cross-checks. It is not replaced by the EVM/
Solana JSON-RPC pool.

`build_mainnet_readiness_report` returns a structured status for each network and registered
asset. It does not make RPC requests or expose provider URLs; callers may supply already-observed
RPC health results. A healthy RPC result alone cannot make a route production-ready.

## Network and asset status

| Network | RPC and identity | Assets in registry | Signing / broadcasting / confirmations / recovery | Production status |
|---|---|---|---|---|
| Ethereum Mainnet | Read-only JSON-RPC; verifies chain ID `1`; configurable primary/secondary | ETH only; no token addresses are registered | Mainnet signer and broadcaster are unavailable; no Mainnet withdrawal or restart-recovery lifecycle | **Not ready; disabled** |
| BNB Smart Chain Mainnet | Read-only JSON-RPC; verifies chain ID `56`; configurable primary/secondary | BNB only; no token addresses are registered | Mainnet signer and broadcaster are unavailable; no Mainnet withdrawal or restart-recovery lifecycle | **Not ready; disabled** |
| Polygon Mainnet | Read-only JSON-RPC; verifies chain ID `137`; configurable primary/secondary | POL only; no token addresses are registered | Mainnet signer and broadcaster are unavailable; no Mainnet withdrawal or restart-recovery lifecycle | **Not ready; disabled** |
| TRON Mainnet | Existing paired read-only provider; validates Mainnet-only endpoints and cross-checks provider evidence | Existing configured Mainnet USDT identity; TRX transfers are not implemented | Reviewed-withdrawal reservation checks, external signer/broadcaster HTTP transports, persisted signed payloads, solidified confirmation, settlement, and restart reconciliation are wired for USDT; external services and credentials are not configured | **Not ready; disabled** |
| Solana Mainnet | Read-only JSON-RPC; verifies Mainnet genesis hash; configurable primary/secondary | SOL only; no SPL mint addresses are registered | Mainnet signer and broadcaster are unavailable; no Mainnet withdrawal or restart-recovery lifecycle | **Not ready; disabled** |

Every registered asset route is explicitly disabled. No minimum deposit, minimum withdrawal,
fee policy, or confirmation threshold has been invented; those fields remain unset and therefore
block production readiness. Native assets have no contract/mint address. The only token entry is
the existing TRON Mainnet USDT constant; no new token contract or mint was added.

## Signing and execution blockers

- The current application `KeyVault` is an encryption/decryption facility, not an isolated
  transaction signer. Wallet signing paths can expose decrypted key material to application code,
  and there is no key-versioned, authenticated, network-specific signer service for these
  Mainnet routes. Do not use it to enable Mainnet signing.
- TRON signing and broadcasting now have authenticated, single-attempt HTTPS transports. They
  use explicit `env://NAME` credential references; other accepted secret-manager schemes need an
  injected resolver. The signer/broadcaster services must implement the documented versioned
  request/response contract and are not configured in this environment.
- The TRON customer withdrawal broadcaster still requires its persisted approved intent, exact
  signed-transaction identity, and valid ledger reservation before contacting the transport.
  Submission uncertainty is persisted and must be reconciled using the independent solidified
  provider pair; there are no automatic broadcast retries.
- The global financial execution gate continues to reject signing and broadcasting. No Mainnet
  transaction was submitted. EVM and Solana still have no production signing/broadcast lifecycle.
- TRX native transfers are not implemented. Mainnet deposit observation, confirmation accounting,
  reservation settlement, and restart recovery must be verified as one lifecycle before any route
  can be enabled.

The TRON signer and broadcaster endpoints are configured as HTTPS origins. Each call is a single
POST with a bearer credential resolved from the configured secret reference, an
`Idempotency-Key`, and `X-NORI-Protocol-Version: 1`. The signer request uses schema
`nori.tron.sign-request.v1` and returns the request identity plus the signed transaction hex and
its SHA-256 fingerprint. The broadcaster request uses schema
`nori.tron.broadcast-request.v1` and returns the matching provider/network/transaction identity,
an `accepted`, `rejected`, or `uncertain` outcome, and a 64-character response fingerprint.
Timeouts, non-success HTTP responses, and malformed replies are treated as uncertain; transports
never retry signing or broadcasting. The surrounding withdrawal service verifies the returned
signature and records broadcast attempts before the transport call.
- Mainnet deposit observation, confirmation accounting, reservation settlement, and restart
  recovery must be verified as one lifecycle before any route can be enabled.
- Mainnet token routes require authoritative contract/mint configuration, decimals, limits,
  fee policy, and confirmation thresholds. Missing values keep routes disabled.

The unit tests added for the JSON-RPC pool cover identity checks, wrong-network rejection,
read-only method allowlisting, health checks, bounded retry-after handling, explicit-provider
failover, and secret masking. They could not be executed in this environment because starting
`python.exe` was denied by the OS sandbox. Pylance diagnostics for the changed Python files
reported no diagnostics. No live Mainnet provider was configured or health-checked here. No
database or migration was modified or run.
