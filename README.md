# EVM Telegram Wallet Bot

Production-oriented Telegram wallet over **real** EVM blockchains (not a simulated balance ledger).

Default network mode is **testnet**. Mainnet is never used unless you set `NETWORK_MODE=mainnet`.

## What it does

1. Creates a real EVM address per user (encrypted custodial vault when `CUSTODIAL_ENABLED=true`).
2. Shows receive address + QR for a selected network/asset.
3. Reads balances from RPC (cached briefly in Redis).
4. Worker watches native + ERC-20 transfers and notifies on deposits.
5. Send flow estimates real EIP-1559 fees and broadcasts a real transaction.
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
| `postgres` | Users, wallets, txs, audit |
| `redis` | Balance cache, rate limits |

## Wallet security model

**Custodial (encrypted)** — default for Send UX when enabled:

- HD/random key created server-side
- Private key encrypted with `ENCRYPTION_KEY` (Fernet)
- Key never sent to Telegram and never written to logs
- Decrypt only in memory while signing

**Watch-only** — import address; Send disabled.

If `CUSTODIAL_ENABLED=false`, the bot will not pretend Send works.

## Networks (phase 1)

- Ethereum / BSC / Polygon / Arbitrum / Base
- Testnet: Sepolia, BSC testnet, Amoy, Arb Sepolia, Base Sepolia
- Tokens: native + USDT/USDC (mainnet contracts seeded; testnet ERC-20 contracts optional via DB)

Solana/TRON/Bitcoin: adapter slot only — not implemented in v1.

## Setup

### 1. Copy env

```bash
cp .env.example .env
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# paste into ENCRYPTION_KEY=
```

Set `BOT_TOKEN`, `API_AUTH_TOKEN`, RPC URLs.

### 2. Docker (recommended)

```bash
docker compose up --build -d postgres redis
pip install -r requirements.txt
python scripts/init_db.py
# or: alembic upgrade head
docker compose up --build bot api worker
```

### 3. Local without Docker app containers

```bash
docker compose up -d postgres redis
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python scripts/init_db.py
python -m app.bot.main          # terminal 1
python -m app.workers.main      # terminal 2
uvicorn app.api.main:app --reload --port 8000  # terminal 3
```

### Migrations

```bash
alembic upgrade head
# or create_all helper:
python scripts/init_db.py
```

## ENV

See [.env.example](.env.example).

Critical:

- `NETWORK_MODE=testnet|mainnet` (default testnet)
- `CUSTODIAL_ENABLED=true|false`
- `ENCRYPTION_KEY` (required for custodial)
- `RPC_*` per chain
- `DATABASE_URL`, `REDIS_URL`
- `BOT_TOKEN`, `ADMIN_IDS`, `API_AUTH_TOKEN`

## API

Auth: `Authorization: Bearer $API_AUTH_TOKEN`

- `GET /health`
- `GET /wallets`
- `GET /wallets/{id}/balance`
- `GET /transactions`
- `POST /withdrawals`
- `GET /admin/stats`

Admin cannot edit user balances.

## Tests

```bash
pytest
ruff check app tests
```

Unit tests mock RPC / DB. They never broadcast real transactions.

## Add a network

1. Add adapter class in `app/blockchain/adapters/evm.py` (or new module).
2. Register in `AdapterRegistry` (`app/blockchain/services/registry.py`).
3. Add RPC setting in `Settings`.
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
- Use testnet until you intentionally switch to mainnet
- Enable withdrawal limits and denylist before mainnet
- Treat this custodial vault as high-risk infrastructure (HSM/KMS recommended for production scale)

## License

Private / use at your own risk. You are responsible for keys, compliance, and funds.
