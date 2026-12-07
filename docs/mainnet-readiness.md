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
| TRON Mainnet | Existing read-only paired provider; validates Mainnet-only endpoints and cross-checks provider evidence | TRX and existing configured Mainnet USDT identity | Typed signing, broadcasting, and reconciliation contracts exist, but no live signer or broadcaster transport is configured; fee ceilings and full accounting/recovery lifecycle are not verified for activation | **Not ready; disabled** |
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
- The TRON Treasury signer and broadcaster define validated transport contracts, but no live
  transports are implemented or configured. EVM and Solana do not have equivalent production
  Mainnet signer/broadcaster integrations.
- No Mainnet broadcast path is added. Existing reviewed withdrawal and ledger controls remain
  testnet-only, and the global financial execution gate continues to reject execution.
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
