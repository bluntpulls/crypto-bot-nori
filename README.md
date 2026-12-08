# EVM Telegram Wallet Bot

Production-oriented Telegram wallet over **real** EVM blockchains (not a simulated balance ledger).

Only the approved testnet RPC endpoints are supported. `NETWORK_MODE=mainnet` and custom RPC
endpoints are rejected by settings and adapters. Mainnet execution remains disabled in application
code. The separate testnet execution path is development-only and requires explicit opt-in.

## What it does

1. Creates a real EVM address per user (encrypted custodial vault when `CUSTODIAL_ENABLED=true`).
2. Shows receive address + QR for a selected network/asset.
3. Reads balances from RPC (cached briefly in Redis).
4. Worker watches native + ERC-20 transfers and notifies on deposits.
5. Transfer quotes use read-only testnet estimation; withdrawal execution and financial settlement
   are disabled.
6. FastAPI exposes health/admin/read APIs (no admin balance mutation).

## Architecture

```
Telegram (aiogram 3)
   → Services (wallet / tx / balance / price / notify)
   → PostgreSQL + Redis
   → Blockchain adapters (web3.py)
   → RPC providers
```

Workers run separately from bot handlers (no blocking scan loops in chat handlers).

## Components

| Service | Role |
|---|---|
| `bot` | Telegram UX |
| `api` | FastAPI + admin stats |
| `worker` | Deposit watcher + confirmation updates |
| `tron-deposit-worker` | Opt-in, read-only TRON Mainnet deposit observation |
| `postgres` | Users, wallets, txs, audit |
| `redis` | Balance cache, rate limits |

## Wallet security model

**Custodial (encrypted)** — available for wallet provisioning and read-only quoting:

- HD/random key created server-side
- Private key encrypted with `ENCRYPTION_KEY` (Fernet)
- Key never sent to Telegram and never written to logs
- Financial execution is disabled; custodial keys are not used to sign or broadcast transactions

**Watch-only** — import address; execution is disabled for all wallet modes.

`CUSTODIAL_ENABLED` does not enable transaction execution.

## Private Telegram access

Non-administrator users must request access with `/start`. The bot does not create a
wallet or activate an account while access is pending. Configured `ADMIN_IDS` can use
`/pending`, `/approve <telegram_user_id>`, and `/block <telegram_user_id>` to manage
access. Approval provisions or reactivates the existing user record; blocking denies
Telegram, API, and Mini App wallet access. Each approval and block is recorded with
the target Telegram ID, acting administrator ID, action, and timestamp.

Existing users without an approval record are denied by default after migration
`0045_telegram_user_access` and must request approval. The migration does not approve,
delete, or modify existing user or wallet data.

## Networks (phase 1)

- Ethereum / BSC / Polygon / Arbitrum / Base
- Testnet: Sepolia, BSC testnet, Amoy, Arb Sepolia, Base Sepolia
- Tokens: native + USDT/USDC (testnet ERC-20 contracts optional via DB)

Solana uses the approved Devnet RPC endpoint and verifies its genesis hash before RPC operations.
Solana address provisioning remains testnet-only. TRON's operational adapter is restricted to
Shasta testnet. Its background watcher observes native TRX transfers, while adapter-level TRC-20
balance, event-scan, and transfer methods are not exposed as supported generic wallet routes.
The Shasta watcher does not credit the internal financial ledger; ledger credit and withdrawal
execution remain disabled. A separate TRON Mainnet provider is read-only and supplies observation
evidence only; it does not sign, broadcast, or settle transactions.
TRON transactions use `tronpy[offline]==0.8.0` with an explicit Shasta HTTPS endpoint.
Native transfer fees are estimated from current account Bandwidth resources and Shasta chain
parameters. `TRON_MAX_FEE_SUN` limits that estimate only; native `TransferContract` transactions
have no chain-enforced fee cap. Shasta withdrawal quotes and sends are therefore fail-closed in
the application until an enforceable fee ceiling is available. TRX transfers do not invoke
contracts, so they consume no Energy.

EVM fee quotes inspect the latest block: they use EIP-1559 fields when `baseFeePerGas` is
available and legacy `gasPrice` otherwise. Solana Devnet fee quotes build the unsigned message
and use `getFeeForMessage`; SPL estimates include the associated-token-account creation
instruction when the destination account is absent. Solana rent-exemption deposits and optional
priority fees are not included in that estimate. These are testnet quote mechanisms, not
production fee policies, and do not enable signing or broadcasting.

The generic Receive and Send pickers expose only EVM and Solana assets with an active
native-asset or configured-token implementation. Contractless USDT/USDC catalog rows
are not selectable. TRON Shasta address provisioning is testnet-only and is not
presented in the generic Mini App deposit/withdrawal pickers. Its wallet-specific card is
for test-only native TRX deposits; ledger credit and sending remain disabled. TRON Mainnet
USDT remains an inactive, preview-only path.

## Telegram wallet UX

The primary menu links to Receive, Send, My Wallets, Address Book, History, and Settings.
Receive selects an asset, its network when ambiguous, and then one of the user's wallets.
Send selects an asset, an explicit network, a source wallet, and a recipient before creating
the existing read-only quote review; external withdrawals remain disabled and are not
broadcast.

The persistent Address Book stores a user's recipient name, address, asset, and network
separately from owned wallets. Migration `0046_saved_recipients` adds an owner-scoped table;
the service validates addresses for the selected network and rejects duplicate names within
the same user's asset/network. Address Book entries are available to Send only when their
asset and network match the active selection.

The fee-payout stage includes an offline-only unsigned TRC-20 transaction builder and validator.
It accepts explicit Shasta, payout, destination-version, resource-estimate, and fee-policy
snapshots; a trusted server-side loader must source them from current database records and policy.
The validator itself does not authenticate those snapshots or read the database. It does not call
RPC, sign, broadcast, or release the blocked payout outbox. Its validation result is never
execution-eligible, and neither Shasta identity, USDT contract identity, nor BingX destination
ownership is independently verified by this offline layer. No verified Shasta USDT contract is
configured by this stage. Resource estimates remain caller-supplied; the validator checks the
configured signature count's envelope size and requires separate Energy and non-Energy ceilings
to fit within the total fee ceiling. It does not create signatures or independently authenticate
resource-estimator output; a future signer must enforce the same limits against fresh,
authenticated policy and resource evidence.

The database catalog includes a disabled TRON Mainnet/USDT identity using Tether's documented
Mainnet contract address. Its network and token remain inactive. Stage 3.2 adds an opt-in,
read-only worker that compares two configured providers, persists observations and confirmations,
and does not credit balances or execute transfers. Provider agreement is not cryptographic proof
of network identity.

Stage 3.5.1 adds a Mainnet withdrawal quote preview, dual-provider TRC-20 resource estimation,
strict unsigned/signed transaction validation, encrypted signed-payload persistence, a one-attempt
broadcast service, and solidification/event reconciliation code. The quote preview is not permission
to operate Mainnet. No production external TRON signer or broadcast client is configured; their
interfaces fail closed by default. The global financial execution gate remains a hard-coded
`False`, so confirmation, reservation, signing, broadcasting, settlement, and reservation release
cannot execute. Reconciliation has a standalone, opt-in worker entry point and is not started with
the bot; its setting defaults to `false`. Tests use mocks and must not be pointed at live providers.
Mock tests do not establish Mainnet provider identity or prove blockchain execution. Mainnet
withdrawal execution and Mainnet deposit crediting remain unavailable; fee-payout accounting only
creates blocked payout intents.

Stage 2.6.5.3.1 adds a PostgreSQL-backed, read-only payout evidence loader and a
two-administrator BingX destination workflow. Destination proposals and reviews require distinct
Telegram IDs from `ADMIN_IDS`, both explicitly confirm USDT on TRON Shasta, and expire after 24
hours. New payout intents require two current approvals; a pending rotation blocks queuing, and
revocation or dispute suspends the destination. Existing destination versions are not rewritten
when a new version is approved.

The loader requires a caller-owned `READ COMMITTED` transaction and locks the operation,
assessment, payout, outbox, network/token/destination, approvals, and Treasury records before
building a canonical payout fingerprint and validator snapshot. It verifies successful accrual,
the $40 minimum, the exact 20 USDT amount and approved policy, a posted non-reversed accrual
journal, the blocked outbox, destination approvals, and matching Treasury account/custody/signer/
address-verification/allowlist/policy records. Approval evidence is human-attested; hashing an
evidence reference does not prove that BingX issued the address. The loader deliberately returns
`offline_validator_ready=false` and `execution_eligible=false`: Shasta network and USDT contract
provenance and fresh resource/reference-block evidence are not independently verified. It does
not invoke the offline transaction validator, RPC, signing, broadcasting, or the payout outbox.

Stage 3.6.1 preserves existing Shasta approvals and adds separately versioned, network-bound
destination approvals for TRON Mainnet USDT. Each destination version requires two distinct
administrators and expires after 24 hours; the supplied BingX address remains owner-provided
evidence, not independently verified exchange ownership. Successful eligible fee accrual attempts
to create one exact-amount payout intent per assessment and a blocked outbox record atomically.
Accrued assessments without an eligible destination are recoverable by the accounting worker;
reversals are checked before queueing. Intent fingerprints bind the assessment, policy, and
destination version. The worker does not release the Treasury outbox. BingX deposit-history
status 6 is represented only as `CHAIN_CONFIRMED`, not exchange credit, and live exchange access
remains disabled. Mainnet, signing, broadcasting, and financial execution remain disabled.

The partial Stage 3.6.2 approval slice adds a durable Treasury payout source linked to an existing
blocked fee payout and immutable Treasury settlement intent. Source creation requires an explicit,
finite, non-negative network-fee estimate and binds it into the intent fingerprint; approval
windows are limited to 24 hours. Every payout requires two distinct configured Telegram
administrators even when the general Treasury policy is weaker, while the general policy's
owner/self-approval restriction remains in force. Rejection and expiry are terminal for approval
and signing eligibility; an unreleased payout can be cancelled from awaiting, approved, rejected,
or expired states, but cannot be reopened through this slice. The existing Treasury policy guard
allows only inactive official Mainnet USDT policy metadata for this approval-only record; other
Mainnet custody remains prohibited. The outbox remains blocked.

The shared TRC-20 transfer builder accepts a canonical source fingerprint, but the
customer-specific signed-transaction store, signer authorization, broadcaster, reconciliation
worker, and customer-ledger settlement are not yet safely generalized to Treasury payout sources.
There is no Treasury payout signing, broadcasting, confirmation, settlement, worker, or outbox
release path; no production signer or broadcaster is available. Stage 3.6.2 is not complete.
The financial-execution hard stop remains hard-coded false, and all Mainnet/USDT records remain
inactive.

## Setup

### 1. Copy env

```bash
cp .env.example .env
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# paste into ENCRYPTION_KEY=
```

Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_WEBAPP_URL` (public HTTPS URL ending in `/miniapp/`)
and use the exact allowlisted testnet RPC URLs in `.env.example`. `BOT_USERNAME` is optional;
when set, startup verifies Telegram returned the expected username.
Keep development and production values in separate untracked files. For production, copy
`.env.example` to `.env.production`, set `DEPLOYMENT_ENV=production` and
`NORIX_ENV_FILE=.env.production`, then provide production values locally. Compose loads the
same selected file for interpolation and container environment; `.env.*` files are ignored by
Git except for `.env.example`.

### 2. Docker (recommended)

```bash
docker compose up --build -d postgres redis
pip install -r requirements.txt
python scripts/init_db.py
# or: alembic upgrade head
docker compose up --build -d api bot
```

For production, select the untracked file explicitly:

```bash
docker compose --env-file .env.production up --build -d api bot
```

Docker Compose is the sole supervisor for the polling bot. Do not start a second polling
process or add a competing systemd bot unit. The bot uses a PostgreSQL lease and heartbeat;
its container health check verifies a fresh heartbeat and the active lease. Configure
`TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBAPP_URL`, `ADMIN_IDS`, database, and Redis settings before
starting it. Production requires the Mini App URL to use HTTPS.

The general background worker is opt-in and is not included in the normal API/bot startup.
It can create fee-payout intents and scan testnet deposits; ledger credit remains guarded by
the explicit testnet execution settings. Before intentionally starting it, set
`WORKER_DATABASE_URL` to the approved database and verify its identity and side effects.
There is no default worker database URL, so the worker must not be pointed at `wallet_bot`
or a shared database for integration testing. Start it only after that review:

```bash
docker compose --profile background-worker up --build -d worker
```

#### Operator smoke test

1. Put the token in the local `.env` as `TELEGRAM_BOT_TOKEN`; never paste it into source,
   chat, or logs. Set the intended username in `BOT_USERNAME` if you want startup to enforce it.
2. Set `TELEGRAM_WEBAPP_URL` to the public HTTPS `/miniapp/` URL and set `ADMIN_IDS` to the
   explicitly authorized operator/test Telegram user ID.
3. Start only the Compose-managed bot: `docker compose up -d --build bot`; inspect
   `docker compose logs --tail=100 bot` and confirm startup reports a verified bot username
   without logging the token.
4. From the authorized test account, send `/start`, then verify the main menu, wallet display,
   help, and Mini App button. Open the Mini App and verify it authenticates through Telegram
   init data. Send `/admin` and confirm only the configured admin receives the `/panel/` Telegram
   Web App button. The panel requires both `OPERATOR_PANEL_TOKEN` and fresh signed Telegram
   Web App identity; never put the key in a URL.
5. From a separate non-admin test account, send `/admin` and confirm no admin panel link is
   returned. Current `/start` behavior self-registers users; there is no global user approval
   allowlist in this repository. Do not treat bot visibility or a direct link as admin access.
6. Restart with `docker compose restart bot` and repeat `/start`. Confirm the prior instance
   stops and a fresh heartbeat appears. Do not send broadcast messages or contact users other
   than the operator-authorized test account.

Automated tests mock Telegram; only this operator procedure can verify live Telegram
authentication, updates, and Mini App launch.

NoriX fee-rule editing is available through the authenticated panel API and is persisted with
old/new configuration audit records. Migration `0047_admin_fee_rules` must be applied before
using those endpoints. Rules are limited to explicitly configured compatible routes, are capped
at 2% and $25 USD per quote, and are applied only to newly created non-USDT withdrawal quotes.
The existing $20 USDT quote and settlement behavior and the separate Mini App fee path are
unchanged. Generic non-USDT quote execution and transaction service-fee accounting are not yet
implemented, so these rules do not make those withdrawals executable or chargeable.

The Stage 28 PostgreSQL quote integration tests require a dedicated local database named
`stage28_fee_test`, migrated through `0047_admin_fee_rules`, and configured only for the test
process using `STAGE_2_8_FEE_TEST_DATABASE_URL`. Do not point that variable at production or
other shared databases.

### Isolated wallet and deposit PostgreSQL tests

The wallet and deposit integration suites use only these loopback databases on port `55433`:
`stage23_test_nori_r2`, `stage22_test`, and `stage33_test_nori_r2`, all owned by
`norix_test_runner`. Do not use the older populated Stage23 database or `wallet_bot`.

For a new Windows test cluster, the bootstrap preflight uses the installed PostgreSQL 17
binaries, verifies the separate `%LOCALAPPDATA%\NORI_Test_PostgreSQL17\data` target and
loopback port, and checks that the provisioner's asyncio loop can start before writing anything.
It does not use the existing PostgreSQL service or its data directory. Run the preflight first;
`--apply` initializes the new cluster and then invokes the guarded database provisioner:

```powershell
python scripts/bootstrap_isolated_test_postgres.py
python scripts/bootstrap_isolated_test_postgres.py --apply
```

The bootstrap writes its generated administrator URL only to the ignored
`.env.test.admin.local`; do not copy credentials from `.env`.

Provisioning requires a locally authorized PostgreSQL admin URL targeting the `postgres`
database on port `55433`. Set `NORIX_TEST_ADMIN_DATABASE_URL` in the process environment or in
the ignored local file `.env.test.admin.local`; never put its credentials in chat or commit it.
If `norix_test_runner` already exists, also set `NORIX_TEST_RUNNER_PASSWORD` there; the
provisioner never resets an existing role password.
The local file accepts one `NAME=value` per line and is never written by the provisioner.
Run the local configuration diagnostic first; it checks only presence and isolation guards,
does not connect to PostgreSQL, and never prints URL or password values. The default command is
also read-only. Add `--apply` only when authorized to create the role and databases:

```powershell
python scripts/provision_isolated_test_databases.py --check-config
python scripts/provision_isolated_test_databases.py
python scripts/provision_isolated_test_databases.py --apply
```

The script refuses to alter any pre-existing target database, creates only when all required
names are free, migrates new databases to their configured fixture revisions, verifies ownership,
revision and distinct database identities, and runs `alembic check`. It writes the resulting
test URLs to the ignored `.env.test.local` without printing credentials. PostgreSQL test
fixtures independently require the exact database name, loopback port, and runner role.
Fixtures default to port 55433; `NORIX_TEST_DATABASE_PORT` selects another port for an
explicitly isolated temporary cluster.

The generated `.env.test.local` file is not loaded automatically. In the same PowerShell
session used to run tests, load only the generated test database URLs without echoing them:

```powershell
Get-Content .env.test.local | ForEach-Object {
    if ($_ -match '^(STAGE23_TEST_DATABASE_URL|STAGE22_TEST_DATABASE_URL|STAGE_3_3_TEST_DATABASE_URL)=(.*)$') {
        [Environment]::SetEnvironmentVariable($Matches[1], $Matches[2], 'Process')
    }
}
python -m pytest tests/test_wallet_creation_scope_postgres.py
```

The wallet integration fixture verifies the isolated database owner and migration revision
before running. It creates uniquely named fixture records and never connects to `wallet_bot`
or a Stage13 database.
Stage33 observer/worker suites use `TRUNCATE`; run them only against the newly provisioned
`stage33_test_nori_r2`.

The independent TRON observer is excluded from normal startup. After applying migrations and
intentionally configuring both independent Mainnet read-only providers, enable it explicitly:

```bash
TRON_DEPOSIT_WORKER_ENABLED=true docker compose --profile tron-deposit-observer up --build -d tron-deposit-worker
docker compose ps tron-deposit-worker
docker compose exec tron-deposit-worker python -m app.workers.tron_deposit_worker --healthcheck
```

The worker reads only registered addresses on the inactive Mainnet identity. Confirmed events are
durably queued for the financial ledger, but the global financial-execution policy remains
fail-closed, so credit posting is blocked until that policy is separately approved. The queue,
ledger journal and observation state are transactionally idempotent. Do not set the worker enable
flag until network and token provenance, provider independence, egress policy, deposit-address
inventory and scan starting point have been reviewed.

### 3. Local without Docker app containers

```bash
docker compose up -d postgres redis
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python scripts/init_db.py
python -m app.bot.main          # terminal 1
uvicorn app.api.main:app --reload --port 8000  # terminal 3
```

Do not run `python -m app.workers.main` directly unless `DATABASE_URL` is explicitly set
to the reviewed worker database and worker side effects are approved.

### TRON observer service (VPS/systemd)

The repository previously had Docker Compose deployment definitions but no systemd unit. New
unit templates are in `deploy/systemd/`; review any VPS-local units before installing and adapt
the service account, checkout path, virtualenv path, and environment-file path. Do not overwrite
an existing production unit without reviewing it.

The service expects `/opt/nori/venv`, a dedicated `nori` account, and a root-managed
`/etc/nori/nori.env` file readable by that account. The environment file must set
`TRON_DEPOSIT_WORKER_ENABLED=true`, the database URL, and both independent HTTPS provider URLs;
keep provider keys in that file or the deployment secret manager, never in the unit file.
`TRON_DEPOSIT_INITIAL_BLOCK=0` starts historical scanning at block zero. A nonzero value is an
explicit operator-selected history boundary for newly seen addresses; existing database cursors
always take precedence.

After confirming no conflicting unit exists, install the worker and health-check templates,
then enable them:

```bash
sudo systemd-analyze verify deploy/systemd/nori-tron-deposit-worker.service deploy/systemd/nori-tron-deposit-worker-health.service deploy/systemd/nori-tron-deposit-worker-health.timer
sudo install -D -o root -g root -m 0644 deploy/systemd/nori-tron-deposit-worker.service /etc/systemd/system/nori-tron-deposit-worker.service
sudo install -D -o root -g root -m 0644 deploy/systemd/nori-tron-deposit-worker-health.service /etc/systemd/system/nori-tron-deposit-worker-health.service
sudo install -D -o root -g root -m 0644 deploy/systemd/nori-tron-deposit-worker-health.timer /etc/systemd/system/nori-tron-deposit-worker-health.timer
sudo systemctl daemon-reload
sudo systemctl enable --now nori-tron-deposit-worker.service nori-tron-deposit-worker-health.timer
sudo systemctl status nori-tron-deposit-worker.service
```

The health timer runs `python -m app.workers.tron_deposit_worker --healthcheck` and fails when the
persisted heartbeat or last successful scan is stale or the worker is degraded. Check its result
and logs with `systemctl status nori-tron-deposit-worker-health.service` and
`journalctl -u nori-tron-deposit-worker.service`.

Worker controls (all bounded by settings validation):

- `TRON_DEPOSIT_WORKER_ENABLED` defaults to `false`.
- `TRON_DEPOSIT_POLL_INTERVAL_SECONDS` and `TRON_DEPOSIT_BACKOFF_{BASE,MAX}_SECONDS` control polling and retry delays.
- `TRON_DEPOSIT_INITIAL_BLOCK`, `TRON_DEPOSIT_SCAN_BATCH_BLOCKS`, `TRON_DEPOSIT_TRANSACTION_PAGE_SIZE`, and `TRON_DEPOSIT_MAX_BATCHES_PER_ADDRESS` bound historical work.
- `TRON_DEPOSIT_HEALTH_MAX_AGE_SECONDS` controls the health command's freshness threshold.

Each address cursor advances only in the same PostgreSQL transaction that persists the complete
configured block range. Failed or interrupted scans restart from the last committed range;
database uniqueness and row locks prevent duplicate event records or cursor advancement. Scan
gaps or checkpoint inconsistencies freeze that address for review. Confirmed events enter
`CREDIT_PENDING`; the existing financial ledger then posts balanced journal entries and marks
them `CREDITED` atomically. Pending credits recover after restart. Current disabled execution
policy leaves these entries pending and makes worker health degraded; this implementation does
not activate Mainnet/USDT or bypass that policy.

Migration 0029 adds the durable credit states, audit transitions and worker credit health counters.
The Mini App history and wallet balance responses expose deposit status and posted journal
balances; a deposit is only shown as credited after its journal commit.

### Migrations

```bash
alembic upgrade head
# or create_all helper:
python scripts/init_db.py
```

## ENV

See [.env.example](.env.example).

Critical:

- `NETWORK_MODE=testnet` (Mainnet is rejected)
- `CUSTODIAL_ENABLED=true|false`
- `ENCRYPTION_KEY` (required for custodial)
- `RPC_*` per chain
- RPC endpoints must exactly match the repository-approved testnet endpoints listed in
  `tests/conftest.py`, plus Solana Devnet and TRON Shasta
- `TRON_SHASTA_RPC_URL` must be the official Shasta endpoint; TRON adapter dispatch rejects
  other endpoints and is unavailable unless `NETWORK_MODE=testnet`
- `TRON_MAX_FEE_SUN` sets the maximum estimated native-transfer fee (default 5,000,000 Sun);
  it is not a chain-enforced limit, so Shasta withdrawal quotes and sends currently fail closed
- `TRON_MAINNET_RPC_URL`, `TRON_MAINNET_SECONDARY_RPC_URL`, and their optional API keys configure
  read-only provider cross-checking for the inactive quote preview; only HTTPS endpoints are accepted
- `TRON_WITHDRAWAL_MAX_FEE_SUN` defaults to `0`, so TRC-20 withdrawal resource estimates fail
  closed until an explicit fee cap is configured; this setting does not activate Mainnet.
- `TRON_WITHDRAWAL_RESOURCE_MAX_AGE_SECONDS` bounds resource-estimate freshness.
- `TRON_WITHDRAWAL_RECONCILIATION_ENABLED` defaults to `false`; the
  `tron-withdrawal-reconciliation` Compose profile runs the standalone durable reconciliation
  worker when explicitly enabled. Signed-state resumption is guarded by the global
  financial-execution gate and remains disabled while `FINANCIAL_EXECUTION_ENABLED=False`.
- `TRON_WITHDRAWAL_RECONCILIATION_POLL_INTERVAL_SECONDS` sets its polling interval.
- `TRON_DEPOSIT_*` settings configure the disabled-by-default observer worker and bounded scan
  behavior; the worker does not activate the network/token or credit balances
- `DATABASE_URL`, `REDIS_URL`
- `TELEGRAM_BOT_TOKEN`, `ADMIN_IDS`, `API_AUTH_TOKEN`

Quote creation may perform read-only pricing, fee-estimation, and balance requests against those
testnets; quote retrieval is database-only. TRON Mainnet quote preview requires two configured
read-only providers, current price data, an explicit nonzero maximum fee, and matching provider
resource responses. The quote remains short-lived and does not activate the network/token. Signing
and broadcast implementations are external dependencies and unavailable by default. These
application checks do not replace deployment-level egress controls; restrict outbound RPC traffic
at the network layer as defense in depth.

## API

Auth: `Authorization: Bearer $API_AUTH_TOKEN`

- `GET /health`
- `GET /wallets`
- `POST /wallets/{id}/provision/tron` — Telegram-authenticated, Shasta address only; no RPC call
- `GET /wallets/{id}/balance`
- `GET /transactions`
- `POST /withdrawals` — all custodial withdrawal execution is rejected before persistence or signing
- `POST /wallets/tron-withdrawal-quotes/{quote_id}/prepare` and
  `GET /wallets/tron-withdrawal-quotes/{quote_id}` — prepare/view an offline withdrawal intent
- `POST /wallets/tron-withdrawal-quotes/{quote_id}/confirm` — currently returns 503 while the
  default-deny execution gate is disabled
- `GET /admin/stats`
- `GET /admin/tron/legacy-unresolved` — lists legacy Shasta withdrawals without persisted expiration
- `POST /admin/tron/legacy-unresolved/{transaction_id}/mark-failed` — disabled (returns 503) until a verified-evidence, transaction-bound, dual-operator approval workflow is available

Admin cannot edit user balances.

## Transfer quote API (Stage 2.5.2)

- `POST /transfer-quotes` creates a quote for a withdrawal or internal ledger transfer.
- `GET /transfer-quotes/{quote_id}` retrieves a quote owned by the authenticated user.
- `POST /transfer-quotes/{quote_id}/confirm` accepts only the saved quote's
  idempotency key; user, wallet, recipient, amount, fee and status are reloaded
  and validated server-side. The endpoint remains blocked by the global financial
  execution policy unless that policy is separately approved.
- Quote requests accept `wallet_id`, `operation_type`, `network_key`, `symbol`,
  `amount`, and exactly one of `recipient_address` or `recipient_username`.
  Unknown request fields are rejected; clients cannot provide a fingerprint.
- Quotes are immutable snapshots. Server-side SHA-256 fingerprints bind the
  authenticated user, owned wallet, operation, network, asset, canonical recipient,
  precision-normalized amount, fee-policy version, price provenance, and fee values.
  Retrieval reconstructs and constant-time compares this fingerprint.
- Quote creation accepts an optional idempotency key for withdrawals and requires
  one for internal transfers, bound uniquely to that user and canonical request.
  Telegram keys are derived from user/chat/message identity;
  Mini App stores the quote ID, request and retry key locally and recovers the quote
  through the authenticated GET endpoint after reload.
- The quote policy is `stage2.5.2-usdt20-min40-v1`: a fixed **20.000000 USDT**
  platform fee (20,000,000 base units when that network's USDT has six decimals),
  and a **$40 USD-equivalent minimum principal transfer**. The fee's displayed USD
  value is 20 multiplied by the fresh USDT/USD price; it is not guaranteed to be
  exactly $20 if USDT depegs. The principal must independently meet the minimum.
- Fresh USD prices are sourced from the configured price API. The snapshot records
  its source identifier and retrieval time. Quote expiry is at most 300 seconds and
  is shortened so it cannot outlive the configured price-freshness window.
- Withdrawal network fees are estimated separately in the network's native asset
  and valued using its own fresh price. Internal ledger transfers have no network
  fee. Unsupported or stale prices, unverifiable balances, invalid fee estimates,
  and TRON withdrawals fail closed.
- Withdrawal fee availability is checked from configured wallet and ledger balances,
  less active payment-check reservations. Internal USDT transfer quotes use only
  posted financial-journal balances. Both checks are point-in-time, not reservations;
  confirmation rechecks funds while locking the accounts.
- Internal transfers are USDT-only. Confirmation locks the saved quote and wallets
  deterministically, validates the recipient's active wallet and ownership, and
  atomically posts the principal transfer, fixed-fee reservation/accrual, and durable
  operation status. PostgreSQL uniqueness and transactions prevent duplicate credits.
  No on-chain transaction is created. The legacy direct Mini App internal-transfer
  route rejects requests; clients must use the quote-confirmation path.
- Telegram and Mini App offer confirmation only for internal USDT quotes. Withdrawal
  quotes remain review-only. The global financial execution policy is still hard-coded
  fail-closed, so confirmation is rejected until separately approved; the UI reports
  that restriction. Do not treat quote retrieval or `status: quoted` as authorization
  to execute a transfer.

## Financial execution safety policy

Financial execution is unconditionally disabled in application code, independently
of `FEE_MODE` and `CUSTODIAL_ENABLED`. REST withdrawals, Telegram and Mini App sends,
check claims and hold changes, invoice payments, fee collection, and all EVM, Solana,
and TRON broadcasts fail closed. Check cancellation and expiry cleanup remain
available. Treasury payout execution remains gated and is not production-enabled.

The shared TRON execution core and typed Treasury adapter are integrated with an
opt-in outbox processor, but the Treasury completion stage is still in progress.
The standalone processor is `app.workers.treasury_outbox_recovery`; it is not
started by the bot or the general worker. Its configuration flags default to
false, and it refuses startup while the global financial execution gate remains
disabled. The production signer and broadcaster are unavailable by default.

The read-only BingX provider uses
`GET /openApi/api/v3/capital/deposit/hisrec`. Enable its provider and observer
separately with `BINGX_DEPOSIT_HISTORY_ENABLED` and
`TREASURY_BINGX_RECONCILIATION_ENABLED`, and supply an API key with Read
permission only. Both flags default to false. The observer records status 6 as
chain-confirmed only; it does not infer an exchange balance credit. Tests use
mock HTTP transports and make no BingX requests.

Do not treat the Treasury processor or fee evidence as production-ready. The
Stage 3.6.5 clearing records now preserve source and destination networks/assets,
the source accrual journal, destination payout/intent/execution, receivable/payable
and bridge-clearing accounts, backing reservation evidence, and append-only
reconciliation events. The independent worker is
`python -m app.workers.treasury_clearing_reconciliation` (or add `--once` for one
pass). It is disabled unless `TREASURY_CLEARING_RECONCILIATION_ENABLED=true`;
it never starts with Telegram polling and performs no chain or exchange requests.
The worker's last successful run and health state are stored in
`treasury_worker_status`.

The current approval check requires fresh verified TRON USDT and native TRX
balance evidence after subtracting existing reservations. It reserves the
configured `TRON_WITHDRAWAL_MAX_FEE_SUN` ceiling separately from USDT liquidity;
actual TRX expenditure settles against that reservation and marks the balance
position stale until refreshed. Source-fee reversals before broadcast cancel
eligible payouts and release only their unbroadcast reserves; reversals after
signing or broadcast retain reserves and enter manual review.

Do not enable Treasury execution: a production evidence feed for verified TRX
balances and isolated PostgreSQL validation of migration upgrade/downgrade,
concurrency, recovery, and reversal behavior are still required before Stage
3.6.5 can be considered complete.

Mainnet mode and non-allowlisted RPC URLs are rejected. Only the fixed testnet RPC
endpoints in `app/core/rpc_policy.py` are available to read-only quote estimation and
other permitted testnet reads. Quote retrieval uses the database only. Deployment
egress controls are still required to prevent Mainnet access by processes outside
this application.

Fee accruals use one original journal per operation. Reversals must fully and exactly
reverse a posted journal; an accrued fee already assigned to a treasury settlement
cannot be reversed by this schema. Partial adjustments or compensation after settlement
require a separate, explicitly authorized workflow and are not implemented here.

## Internal financial ledger accounting (Stage 2.5.4)

`FinancialLedgerService` provides an internal accounting foundation only. It is not
connected to quote confirmation, user-facing execution routes, `TransactionService`,
`LedgerService`, `FeeService`, workers, or blockchain adapters. It does not debit
real wallet balances, execute transfers, collect fees on-chain, or broadcast.

The service validates the Stage 2.5.2 quote policy and operation state required
for each accounting transition. Its supported accounting transitions are:

- Reservation: debit the customer-wallet ledger account and credit the
  customer-reserved ledger account.
- Accrual: debit customer-reserved and credit platform-fee-payable; only one
  original accrual is allowed for each assessment.
- Release: debit customer-reserved and credit customer-wallet for a failed or
  cancelled operation.
- Reversal: append an exact reversing journal for the original accrual; the
  original journal is not edited or deleted.
- Settlement queue: debit platform-fee-payable and credit the project-owned
  expected Treasury ledger account. Queueing is bookkeeping, not a payout.

Journal posting and account operations rely on PostgreSQL constraints and
serialization. Each journal balances within its network/asset. Treasury accounts
are project-owned and isolated by network and asset. Expected Treasury balance is
derived from posted ledger entries; it is not an on-chain wallet balance.
Reconciliation records currently validate and store supplied transaction evidence
and amount against the queued settlement. They do not independently verify chain
state; a separately authorized evidence-verification workflow is required before
relying on reconciliation as proof of receipt.

The ledger payout preparation adds migration `0024_fee_payout_accounting`.
It creates one idempotent payout intent per eligible fee assessment, immutable
destination versions, append-only audit events, and a transactional outbox.
Outbox entries remain blocked until Treasury funding reconciliation is separately
authorized and implemented. This migration adds no signing or execution path.
PostgreSQL ledger tests require `STAGE_2_5_LEDGER_TEST_DATABASE_URL` to point
to the dedicated local `stage25_ledger_test` database migrated through
`0024_fee_payout_accounting`. Never point this variable at a production or shared
database.

## Tests

```bash
pytest
ruff check app tests
```

Quote unit tests mock prices and adapters. PostgreSQL quote tests require the
dedicated local `stage25_quote_test` database at revision
`0024_fee_payout_accounting`;
they never broadcast real transactions.
Ledger accounting PostgreSQL tests require a separate dedicated local
`stage25_ledger_test` database at revision `0024_fee_payout_accounting`.

## Treasury custody foundation (Stage 2.6.1)

Migration `0020_treasury_custody_foundation` adds dedicated Treasury custody
identity records, signer metadata, address verification, and approval-policy
metadata. It does not generate keys, provision wallets, sign transactions,
broadcast, or settle Treasury fees.

The custody tables contain no plaintext private keys or customer wallet key
references. Signers are identified through provider-neutral external signer IDs
and public-key fingerprints. Provider and HSM/KMS integration remains outside
the application; `TREASURY_SIGNING_MODE` accepts only `disabled`,
`external_signer`, `hsm`, or `kms`, and Treasury signing is disabled by default.

Custody activation is restricted to Ethereum Sepolia and Solana Devnet and
requires a verified address with an active matching signer. Downgrade from
revision 0020 fails while any custody, signer, address-verification or approval
records exist.

## Treasury settlement intent foundation (Stage 2.6.2)

Migration `0021_treasury_intent_approval` adds immutable settlement intents,
destination allowlisting, approval records, approval policy limits and append-only
Treasury audit events. It does not create keys, sign, broadcast, settle funds,
debit customer balances or collect fees.

`TreasuryIntentService` reconstructs and validates intent fingerprints, serializes
creation and approval transitions on Treasury account intent rows, checks allowlists
and accounting limits transactionally, and supports optional two-person approval.
Approved intents remain non-executable records. The global financial execution
kill switch remains unchanged and active.

## Add a network

1. Add adapter class in `app/blockchain/adapters/evm.py` (or new module).
2. Register in `AdapterRegistry` (`app/blockchain/services/registry.py`).
3. Add an explicitly approved testnet endpoint to the immutable RPC allowlist and settings.
4. Add seed row in `app/database/seed.py`.
5. Re-run seed / migration data update.

## Add a token

1. Insert/update `supported_tokens` (symbol, decimals, contract_address, coingecko_id).
2. Prefer seed catalog in `app/database/seed.py` for reproducibility.
3. Worker picks up ERC-20 Transfer logs automatically when `contract_address` is set.

## Security notes

- Never commit `.env`
- Never log private keys / mnemonics
- Keep `ENCRYPTION_KEY` in a secret manager in production
- Use only the allowlisted testnet RPC endpoints
- Financial execution remains disabled until a separately approved application change
- Treat this custodial vault as high-risk infrastructure (HSM/KMS recommended for production scale)

## License

Private / use at your own risk. You are responsible for keys, compliance, and funds.
