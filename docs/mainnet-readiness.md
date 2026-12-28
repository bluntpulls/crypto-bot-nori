# Mainnet infrastructure readiness

## Safety status

Mainnet financial execution remains disabled. `FINANCIAL_EXECUTION_ENABLED` is still hard-coded
to `False`. `NETWORK_MODE=mainnet` permits read-only Mainnet observation and reviewed ledger
reservations only; testnet financial execution cannot be enabled in Mainnet mode. The Mainnet RPC
clients are read-only and do not provide a broadcast method.

The EVM and Solana read-only RPC pools accept one primary endpoint and an optional secondary
endpoint. Configure them through the secret manager or environment using:

- `ETHEREUM_MAINNET_RPC_URL` and `ETHEREUM_MAINNET_SECONDARY_RPC_URL`
- `BSC_MAINNET_RPC_URL` and `BSC_MAINNET_SECONDARY_RPC_URL`
- `POLYGON_MAINNET_RPC_URL` and `POLYGON_MAINNET_SECONDARY_RPC_URL`
- `SOLANA_MAINNET_RPC_URL` and `SOLANA_MAINNET_SECONDARY_RPC_URL`
- `SOLANA_MAINNET_USDT_MINT` and `SOLANA_MAINNET_USDT_DECIMALS`
- Optional `SOLANA_MAINNET_USDC_MINT` and `SOLANA_MAINNET_USDC_DECIMALS`
- `MAINNET_RPC_TIMEOUT_SECONDS` and `MAINNET_RPC_MAX_RETRIES`
- `ETHEREUM_MAINNET_USDT_CONTRACT` (fixed to the verified Tether contract
  `0xdac17f958d2ee523a2206206994597c13d831ec7`) and `ETHEREUM_MAINNET_USDC_CONTRACT`

RPC URL settings are `SecretStr` values. Endpoints must use HTTPS. The optional secondary must
use a different hostname. Each request checks the configured Mainnet identity before forwarding
the requested read-only method. Transient transport failures, HTTP 408/429/5xx responses, and
recognized rate-limit RPC errors receive bounded retries; failover is only to the explicitly
configured secondary. Identity mismatches fail immediately. Request URLs and provider response
bodies are not included in raised error messages.

The Ethereum provider exposes chain identity and health checks, ETH/ERC-20 balances, transaction,
receipt, and block lookups, gas estimation, and EIP-1559 fee estimates with legacy gas-price
fallback. Token balances and transfer-fee estimates require the verified Ethereum USDT contract
or an explicitly configured USDC contract, non-empty on-chain code, and the expected six decimals.
The Ethereum USDT identity is fixed to the verified Tether contract and is not inferred from
another network. These read-only operations do not enable deposit credits or withdrawals.

Migration `0063_ethereum_mainnet` seeds an inactive Ethereum Mainnet network and inactive ETH,
USDT, and USDC asset records. Migration `0073_ethereum_mainnet_usdt_identity` sets the verified
USDT contract while preserving the inactive network and asset flags. Confirmation policy remains
unset. The existing
deposit watcher now recognizes only the `ethereum_mainnet` / chain ID `1` identity, persists
detected native and explicitly configured ERC-20 events, and rechecks successful receipts against
the exact recipient, amount, token contract, event index, and canonical block before confirming.
Persisted observations are rechecked after restarts, and pending Mainnet deposits are checked for
reorganizations. A missing/zero confirmation threshold cannot confirm a deposit. This is still
observation and confirmation only: the ledger-credit worker intentionally remains testnet-only,
so no Ethereum Mainnet deposit becomes available or withdrawable from this stage.

The shared `BalanceService` can append live Ethereum Mainnet balance lines when an Ethereum Mainnet
RPC endpoint is configured. It accepts addresses attached to the `ethereum_mainnet` chain-ID-1
record as well as compatible Ethereum EVM wallet-address records, and validates their network
identity before querying. Those lines use the distinct `ethereum_mainnet` key and represent on-chain
balances only; they are not ledger available balances and cannot be used as withdrawable funds.
Telegram, Mini App, and API callers continue to consume the same balance service.

The Solana Mainnet watcher verifies finalized transaction and SPL transfer evidence through the
configured provider pair. It persists token-account ownership and lifecycle observations across
restarts, including account-close events, and credits only deposits matching the configured USDT
mint. Reorganizations use the canonical block identity to create an idempotent reversal; if the
customer no longer has sufficient balance, the deposit is flagged for review rather than silently
reversed. Solana withdrawal quotes, reservations, and administrator decisions are durable, but
approval does not create or broadcast a transaction.

TRON continues to use its existing `TronMainnetProviderPair`, which rejects Shasta/Nile endpoints
and requires independent configured providers for cross-checks. It is not replaced by the EVM/
Solana JSON-RPC pool.

`build_mainnet_readiness_report` returns a structured status for each network and registered
asset. It does not make RPC requests or expose provider URLs; callers may supply already-observed
RPC health results. A healthy RPC result alone cannot make a route production-ready.

## Network and asset status

| Network | RPC and identity | Assets in registry | Signing / broadcasting / confirmations / recovery | Production status |
|---|---|---|---|---|
| Ethereum Mainnet | Read-only JSON-RPC; verifies chain ID `1`; configurable primary/secondary | ETH; USDT/USDC require explicit contract configuration and on-chain code/decimal verification | Deposit observations, receipt/canonical-block confirmation, and pending-deposit reorg checks are wired; Mainnet ledger credit/reversal, signer, broadcaster, and withdrawal recovery are unavailable | **Not ready; disabled** |
| BNB Smart Chain Mainnet | Read-only JSON-RPC; verifies chain ID `56`; configurable primary/secondary | BNB only; no token addresses are registered | Mainnet signer and broadcaster are unavailable; no Mainnet withdrawal or restart-recovery lifecycle | **Not ready; disabled** |
| Polygon Mainnet | Read-only JSON-RPC; verifies chain ID `137`; configurable primary/secondary | POL only; no token addresses are registered | Mainnet signer and broadcaster are unavailable; no Mainnet withdrawal or restart-recovery lifecycle | **Not ready; disabled** |
| TRON Mainnet | Existing paired read-only provider; validates Mainnet-only endpoints and cross-checks provider evidence | Existing configured Mainnet USDT identity; TRX transfers are not implemented | Reviewed-withdrawal reservation checks, external signer/broadcaster HTTP transports, persisted signed payloads, solidified confirmation, settlement, and restart reconciliation are wired for USDT; external services and credentials are not configured | **Not ready; disabled** |
| Solana Mainnet | Read-only JSON-RPC; verifies Mainnet genesis hash and cross-checks configured primary/secondary providers | SOL and the verified USDT SPL mint; every route remains disabled | Finalized deposit observation, ledger credit/reversal, token-account recovery, and durable reviewed-withdrawal reservations are wired; signer and broadcaster are unavailable | **Not ready; disabled** |

Every registered asset route is explicitly disabled. No minimum deposit, minimum withdrawal,
fee policy, or confirmation threshold has been invented; those fields remain unset and therefore
block production readiness. Native assets have no contract/mint address. Ethereum token routes
remain unconfigured unless their explicit contract settings are supplied; the registry does not
hardcode or guess USDT/USDC addresses. Solana USDT configuration must match the verified Tether
mint and six decimals. TRON retains its existing Mainnet USDT identity.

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

Mocked unit tests cover JSON-RPC identity checks, wrong-network rejection, read-only method
allowlisting, health checks, bounded retry-after handling, explicit-provider failover, Ethereum
balance and fee parsing, token code/decimal checks, transaction receipt identity, deposit
confirmation thresholds, and receipt-verified native/token observations. CI runs against
disposable PostgreSQL; no live Mainnet provider was configured or health-checked here. No
production database was modified.
