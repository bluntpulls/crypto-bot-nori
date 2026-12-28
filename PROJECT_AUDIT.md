# PROJECT_AUDIT — NØRI / NoriX

Date: 2026-12-28

## Repository reconciliation

`main` is only the original first commit (migrations `0001`–`0003`). The real application lives on later integration branches. The newest remote branch is `origin/integration/nori-tron-custodial-wallet` at migration `0074_withdrawal_pin_security`.

The uploaded snapshot `nori-final-production` (2026-12-09) is newer in a few places and older in others:

| Source | Head | Notes |
|---|---|---|
| `main` | `0003` | Stale public default branch |
| Remote integration branches | `0072`–`0074` | Full Solana mainnet, PIN, treasury, tests |
| Uploaded snapshot | `0079` | Adds `0075`/`0077`/`0078`/`0079`, 4-digit PIN, TRON activation flags |

Reconciliation used the remote `0074` tree as the base so Solana mainnet adapters, customer asset policy, and PIN-gated TRON confirmation were not lost. Snapshot-only work was then imported:

- migrations `0075`, `0077`, `0078`, `0079` (`0076` does not exist in the snapshot)
- `scripts/grant_application_role.py`
- 4-digit PIN, PIN row locks, PIN message deletion, PIN reset timeout

Snapshot regressions that were **not** imported:

- removal of Solana mainnet models/adapters
- removal of PIN confirmation from TRON withdrawal confirm
- machine-specific external Docker volumes
- CRLF line endings

## Implemented and working

- Private Telegram access: request, approve, block, admin bypass
- Multi-wallet create, list, select, rename, archive
- Encrypted custodial keys (Fernet) for EVM, Solana, TRON
- Testnet adapters: Ethereum Sepolia, Arbitrum Sepolia, Base Sepolia, BSC testnet, Polygon Amoy, Solana Devnet, TRON Shasta
- Mainnet read-only / gated adapters for Ethereum, BSC, Polygon, Solana, TRON
- Receive cards with address copy and QR
- Address book with per-user isolation
- Transaction history with pagination
- PBKDF2 PIN hashing, 5-attempt / 15-minute lockout
- Reviewed withdrawal quotes, idempotency keys, uncertain-broadcast handling
- Operator panel with Telegram initData or loopback local login
- Background watcher and optional TRON workers
- Large existing pytest suite, including PostgreSQL integration tests in CI

## Partial

- Testnet send/receive credit works only when `TESTNET_FINANCIAL_EXECUTION_ENABLED=true`, `DEPLOYMENT_ENV=development`, `CUSTODIAL_ENABLED=true`, and `TESTNET_EXECUTION_NETWORKS` is set
- Token contracts for many testnet USDT/USDC rows are still unset in seed data
- Ledger status names differ by subsystem (`pending`/`confirming` vs `SUBMITTED`/`COMPLETED`)
- TRON Shasta send remains more gated than EVM receive
- Mini App, checks, and invoices still exist in code; they are no longer on the primary private-wallet menu
- Admin network on/off and live test-mode toggle remain environment-driven

## Broken or missing before this change

- PIN UI was unreachable (`menu:security` had no menu entry)
- PIN setup had no confirmation step and PIN messages were not deleted
- Wallet unarchive/restore was missing
- Custodial key import had no Telegram flow
- Main menu labels did not match the requested private-wallet set
- `/docs` and `/openapi.json` were public
- Compose published API on `0.0.0.0:8000`
- `/webhooks/{network}` accepted unauthenticated posts
- Mini App static path check used a prefix match
- Check/PIN verifier accepted legacy plaintext values
- Operator HTTP approve/reject logged `actor="operator"`

## Critical launch blockers

1. Real `TELEGRAM_BOT_TOKEN`, `ENCRYPTION_KEY`, database, Redis, and admin IDs must be supplied outside git.
2. Testnet RPC URLs must be reachable; a failed RPC must not be treated as a zero balance.
3. Testnet broadcasting stays off until the operator explicitly enables the development execution flags.
4. Mainnet broadcast remains disabled. Do not set mainnet withdrawal flags for first launch.
5. PostgreSQL must be migrated to `0080_ledger_status_nonce_lock`.

## Fixes applied in this branch

See `FINAL_REPORT.md`. Canonical ledger statuses, EVM nonce reservations, official Circle USDC testnet contracts, and skippable live testnet modules were added after the first audit pass.
