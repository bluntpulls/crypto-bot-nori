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
- Checks/Mini App removed from the primary private-wallet menu; code retained.
- Telegram admin panel: users, pending, stats, networks, tx statuses, mode readout, `/revoke`.
- API docs disabled in production, Compose bind `127.0.0.1:8000`, webhook stub disabled, login-local rejects forwarded headers, Mini App path check hardened.
- Plaintext PIN/password fallback removed.
- Fernet previous-key decrypt support.
- RPC balance failures show an error instead of a silent empty success path.

## Files changed

Application, tests, Compose, CI head references, and the required markdown deliverables. See the pull request diff.

## Migrations created

Imported, not rewritten:

- `0075_tron_pin_authorized_withdrawals`
- `0077_withdrawal_pin_security`
- `0078_tron_pin_authorized_withdrawals`
- `0079_tron_deposit_activation`

`0076` was absent from the snapshot and was not invented.

## Tests

Local run on this environment, without the isolated PostgreSQL 17 CI databases:

- **873 passed**
- **220 skipped**
- **63 errors**: PostgreSQL integration fixtures refuse to run unless `STAGE*_TEST_DATABASE_URL` points at the dedicated CI databases
- **0 failed** after the 4-digit PIN test updates

These integration errors are environment provisioning gaps, not disabled tests. CI is expected to provision PostgreSQL 17 and migrate to `0079`.

Unit/mock coverage added in `tests/test_private_wallet_readiness.py`. Real testnet broadcasts were not executed here because no funded testnet keys or live bot token were provided.

## Real networks vs mock

| Area | Status |
|---|---|
| Address validation / adapters | Existing unit tests, mocked RPC |
| Live testnet send/receive | Not executed in this environment |
| Mainnet broadcast | Disabled |
| PIN / menu / security gates | Unit tested |

## Remaining gaps

- Testnet USDT/USDC contract addresses still need verified values in seed/config
- Unified ledger status vocabulary is still split across subsystems
- Testnet EVM nonce lock is still RPC-based
- Live testnet integration tests per network still need funded fixtures
- PostgreSQL 17 was not available in this VM (PostgreSQL 16 only)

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
