# NØRI / NoriX

Private multi-currency Telegram wallet for a small trusted group. Telegram is the primary interface.

This is not a public exchange and not a public custodial platform.

## What it does

- Approve a short whitelist of users
- Create, import, rename, archive, and restore multiple wallets
- Receive on testnets with address copy and QR
- Quote and confirm sends with a personal 4-digit PIN
- Show balances from RPC and history per user or wallet
- Keep mainnet broadcasting disabled

Supported first-stage networks:

- Ethereum Sepolia
- Arbitrum Sepolia
- Base Sepolia
- BNB Smart Chain testnet
- Polygon Amoy
- Solana Devnet
- TRON Shasta

Mainnet adapters remain in the tree for later use. First launch stays on testnet.

## Quick start

```bash
cp .env.example .env
# set TELEGRAM_BOT_TOKEN, ADMIN_IDS, ENCRYPTION_KEY, API tokens
docker compose up -d postgres redis
docker compose run --rm api python -m alembic upgrade head
docker compose up -d api bot worker
```

Open the bot, send `/start`, approve the user from an admin account, create a PIN under **Настройки → Безопасность**, then create a wallet.

To enable testnet send/receive crediting in development only:

```bash
TESTNET_FINANCIAL_EXECUTION_ENABLED=true
TESTNET_EXECUTION_NETWORKS=ethereum,bsc,polygon,arbitrum,base,solana,tron_shasta
DEPLOYMENT_ENV=development
NETWORK_MODE=testnet
CUSTODIAL_ENABLED=true
```

## Security defaults

- Keys encrypted at rest with Fernet
- PIN hashed with PBKDF2
- API bound to localhost in Compose
- Production OpenAPI docs disabled
- Mainnet broadcast disabled

See `SECURITY_AUDIT.md`, `DEPLOYMENT.md`, and `BACKUP_RESTORE.md`.

## Tests

```bash
python -m pytest -q
```

PostgreSQL integration tests need the isolated databases described in `docs/isolated-postgres-verification.md`. Unit tests that do not need those databases still run.

## Upgrade

Migrate to head, then restart `api`, `bot`, and workers. Current head: `0080_ledger_status_nonce_lock`.
