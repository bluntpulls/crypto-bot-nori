# FINAL_REPORT — NØRI / NoriX

## What was found

- `main` was the original stub commit. The working application was on `integration/nori-tron-custodial-wallet` at migration `0074`.
- The uploaded `nori-final-production` snapshot added migrations through `0079` and a 4-digit PIN, but also dropped Solana mainnet pieces and weakened TRON PIN confirmation.
- The combined tree already had multi-wallet, testnet adapters, encrypted keys, address book, history, operator panel, and a large test suite.
- Launch gaps were PIN reachability, unarchive/import, API exposure, menu completeness, and documentation.

## What was fixed or added

- Reconciled snapshot migrations `0075`–`0079` onto the `0074` git history without rewriting applied revisions.
- 4-digit PIN with confirmation, lockout, row locks, and chat deletion.
- PIN UI reachable from Settings and Cabinet.
- Wallet import, archive list, unarchive, and per-wallet history.
- Main menu: Кошельки, Балансы, Получить, Отправить, История, Мой кабинет, Настройки, Помощь.
- Checks restored to the primary menu as **Чеки**.
- Telegram admin panel: users, pending, stats, networks, tx statuses, mode readout, `/revoke`.
- API docs disabled in production, Compose bind `127.0.0.1:8000`, webhook stub disabled, login-local rejects forwarded headers, Mini App path check hardened.
- Plaintext PIN/password fallback removed.
- Fernet previous-key decrypt support.
- RPC balance failures show an error instead of a silent empty success path.
- Canonical ledger statuses `CREATED/PENDING/SIGNED/BROADCASTED/CONFIRMED/FAILED/CANCELLED` are stored additively and exposed as `ledger_status`. Legacy `confirming` maps to `BROADCASTED`.
- EVM testnet sends reserve nonces with a Redis lock plus a PostgreSQL row lock.
- Official Circle USDC testnet contracts are seeded, with env overrides. Unofficial USDT testnet addresses are not seeded.
- Per-network live testnet modules live under `tests/integration/` and skip unless `NORI_LIVE_TESTNET=1`.
- CI now upgrades the 0072 identity fixture through head before `alembic check`.

## Files changed

Application, tests, Compose, CI head references, and the required markdown deliverables. See the pull request diff.

## Migrations created

Imported, not rewritten:

- `0075_tron_pin_authorized_withdrawals`
- `0077_withdrawal_pin_security`
- `0078_tron_pin_authorized_withdrawals`
- `0079_tron_deposit_activation`

Created in this branch:

- `0080_ledger_status_nonce_lock`
- `0081_mainnet_wallet_networks`

`0076` was absent from the snapshot and was not invented.

## Tests

Local run on this environment, without the isolated PostgreSQL 17 CI databases:

- **875 passed**
- **227 skipped**
- **64 errors**: PostgreSQL integration fixtures refuse to run unless `STAGE*_TEST_DATABASE_URL` points at the dedicated CI databases
- **0 failed**

These integration errors are environment provisioning gaps, not disabled tests. CI is expected to provision PostgreSQL 17 and migrate to `0081_mainnet_wallet_networks`. Live testnet modules skip unless `NORI_LIVE_TESTNET=1`.

Unit/mock coverage added in `tests/test_private_wallet_readiness.py`. Real testnet broadcasts were not executed here because no funded testnet keys or live bot token were provided.

## Real networks vs mock

| Area | Status |
|---|---|
| Address validation / adapters | Existing unit tests, mocked RPC |
| Live testnet send/receive | Not executed in this environment |
| Mainnet broadcast | Enabled by `FINANCIAL_EXECUTION_ENABLED` and `MAINNET_BROADCAST_ENABLED` |
| PIN / menu / security gates | Unit tested |

## Token contracts

Official Circle USDC testnet addresses, source: https://developers.circle.com/stablecoins/usdc-contract-addresses

| Network | Asset | Address |
|---|---|---|
| Ethereum Sepolia | USDC | `0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238` |
| Arbitrum Sepolia | USDC | `0x75faf114eafb1BDbe2F0316DF893fd58CE46AA4d` |
| Base Sepolia | USDC | `0x036CbD53842c5426634e7929541eC2318f3dCF7e` |
| Polygon Amoy | USDC | `0x41E94Eb019C0762f9Bfcf9Fb1E58725BfB0e7582` |
| Solana Devnet | USDC | `4zMMC9srt5Ri5X14GAgXhaHii3GnPAEERYPJgZJDncDU` |

Tether does not publish official USDT contracts for Sepolia, BSC testnet, Amoy, Arbitrum Sepolia, Base Sepolia, Solana Devnet, or Shasta. Those remain env-only and empty by default.

## Mainnet configuration

Default runtime mode is Mainnet. Required variables: `TELEGRAM_BOT_TOKEN`, `ADMIN_IDS`, `ENCRYPTION_KEY`, `DATABASE_URL`, `REDIS_URL`, and the Mainnet RPC URLs in `.env.example`. Official token identities:

| Network | Asset | Address |
|---|---|---|
| Ethereum | USDT | `0xdac17f958d2ee523a2206206994597c13d831ec7` |
| Ethereum | USDC | `0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48` |
| Arbitrum One | USDT | `0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9` |
| Arbitrum One | USDC | `0xaf88d065e77c8cC2239327C5EDb3A432268e5831` |
| Base | USDC | `0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913` |
| BNB Smart Chain | USDT | `0x55d398326f99059fF775485246999027B3197955` |
| Polygon PoS | USDT | `0xc2132D05D31c914a87C6611C10748AEb04B58e8F` |
| Polygon PoS | USDC | `0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359` |
| Solana | USDT | `Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB` |
| Solana | USDC | `EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v` |
| TRON | USDT | `TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t` |

Base USDT and BSC USDC stay empty until an official issuer address is configured.

## Remaining gaps

- Live funded broadcasts were not executed in this environment
- PostgreSQL 17 was not available in this VM (PostgreSQL 16 only)
- TRON/Solana withdrawal intent vocabularies remain subsystem-specific; the transaction ledger now exposes the canonical set

## Required environment

See `.env.example`. Minimum: `TELEGRAM_BOT_TOKEN`, `ADMIN_IDS`, `ENCRYPTION_KEY`, `DATABASE_URL`, `REDIS_URL`, API tokens, testnet RPC URLs.

## Run from scratch

Follow `README.md` and `DEPLOYMENT.md`.

## Upgrade

Backup, `alembic upgrade head`, restart services.

## Verification checklist

### Wallets

1. Approve a user.
2. Create two wallets; confirm unique addresses and immediate list update.
3. Switch active wallet, rename, archive, restore from archive.
4. Import a testnet key; confirm the chat message disappears and the key is never shown.

### Receive / send testnet

1. Open Получить, copy address, request QR.
2. Fund from a faucet.
3. Confirm balance comes from RPC.
4. Enable development testnet execution flags only when ready.
5. Send a small amount, confirm PIN, save tx hash, wait for confirmation.

### Security

1. Wrong PIN five times locks the account.
2. PIN messages are deleted.
3. `/docs` is unavailable when `DEPLOYMENT_ENV=production`.
4. API is not published on a public interface.
5. Admin screens never show private keys.
