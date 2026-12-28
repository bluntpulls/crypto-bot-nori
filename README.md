# NØRI / NoriX

Private multi-currency Telegram wallet for a small trusted group. Telegram is the primary interface.

This is not a public exchange and not a public custodial platform.

## What it does

- Approve a short whitelist of users
- Create, import, rename, archive, and restore multiple wallets
- Receive on Mainnet with address copy and QR
- Quote and confirm sends and Checks with a personal 4-digit PIN
- Show balances from RPC and history per user or wallet
- Broadcast Mainnet sends when `FINANCIAL_EXECUTION_ENABLED` and `MAINNET_BROADCAST_ENABLED` are true

Supported Mainnet networks:

- Ethereum
- Arbitrum One
- Base
- BNB Smart Chain
- Polygon PoS
- Solana
- TRON (TRX and official TRC-20 USDT)

Testnet modules remain available when `NETWORK_MODE=testnet`. User menus follow the active mode, so Mainnet mode hides testnets.

## Quick start

```bash
cp .env.example .env
# set TELEGRAM_BOT_TOKEN, ADMIN_IDS, ENCRYPTION_KEY, API tokens
docker compose up -d postgres redis
docker compose run --rm api python -m alembic upgrade head
docker compose up -d api bot worker
```

Open the bot, send `/start`, approve the user from an admin account, create a PIN under **Настройки → Безопасность**, then create a wallet.

Mainnet defaults:

```bash
NETWORK_MODE=mainnet
CUSTODIAL_ENABLED=true
FINANCIAL_EXECUTION_ENABLED=true
MAINNET_BROADCAST_ENABLED=true
```

Set the Mainnet RPC URLs from `.env.example` before starting the bot.

## Security defaults

- Keys encrypted at rest with Fernet
- PIN hashed with PBKDF2
- API bound to localhost in Compose
- Production OpenAPI docs disabled
- Mainnet broadcast is controlled by `FINANCIAL_EXECUTION_ENABLED` and `MAINNET_BROADCAST_ENABLED`
- Sends and Checks require the 4-digit PIN

See `SECURITY_AUDIT.md`, `DEPLOYMENT.md`, and `BACKUP_RESTORE.md`.

## Tests

```bash
python -m pytest -q
```

PostgreSQL integration tests need the isolated databases described in `docs/isolated-postgres-verification.md`. Unit tests that do not need those databases still run.

## Upgrade

Migrate to head, then restart `api`, `bot`, and workers. Current head: `0081_mainnet_wallet_networks`.
