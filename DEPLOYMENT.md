# DEPLOYMENT — Ubuntu 24.04 VPS

## Requirements

- Ubuntu 24.04
- Docker Engine and Compose plugin
- A Telegram bot token
- PostgreSQL and Redis (Compose is the supported path)

## First start

1. Copy `.env.example` to `.env` and fill secrets. Never commit `.env`.
2. Generate `ENCRYPTION_KEY` with Fernet.
3. Set `ADMIN_IDS` to the trusted Telegram IDs.
4. Set Mainnet mode and the required secrets:
   - `NETWORK_MODE=mainnet`
   - `FINANCIAL_EXECUTION_ENABLED=true`
   - `MAINNET_BROADCAST_ENABLED=true`
   - `TELEGRAM_BOT_TOKEN`, `ADMIN_IDS`, `ENCRYPTION_KEY`
   - `DATABASE_URL`, `REDIS_URL`
   - Mainnet RPC URLs for Ethereum, Arbitrum, Base, BSC, Polygon, Solana, and TRON
5. Start infrastructure and migrate:

```bash
docker compose up -d postgres redis
docker compose run --rm api python -m alembic upgrade head
docker compose up -d api bot
```

The API is published only on `127.0.0.1:8000`.

## Process model

| Service | Command | Restart |
|---|---|---|
| `api` | `uvicorn app.api.main:app` | unless stopped by Compose |
| `bot` | `python -m app.bot.main` | `unless-stopped` |
| `worker` | `python -m app.workers.main` | profile `background-worker` |
| `tron-deposit-worker` | opt-in profile | default off |

## systemd example

```ini
[Unit]
Description=NORI wallet Compose stack
After=docker.service
Requires=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
WorkingDirectory=/opt/nori
ExecStart=/usr/bin/docker compose up -d
ExecStop=/usr/bin/docker compose down
TimeoutStartSec=0

[Install]
WantedBy=multi-user.target
```

## Health checks

- API: `curl -fsS http://127.0.0.1:8000/health`
- Bot: Compose healthcheck `python -m app.bot.main --healthcheck`
- Confirm Alembic head is `0081_mainnet_wallet_networks`

## Logs

Use Docker json-file rotation:

```json
{
  "log-driver": "json-file",
  "log-opts": { "max-size": "10m", "max-file": "5" }
}
```

Do not log `.env`, PIN codes, or private keys.

## Upgrade

1. Backup the database (`BACKUP_RESTORE.md`).
2. Pull the new revision.
3. `docker compose run --rm api python -m alembic upgrade head`
4. Recreate `api`, `bot`, and workers.
5. Recheck `/health` and a Mainnet receive address.

## Mainnet micro-amount smoke test

1. Confirm `.env` has `NETWORK_MODE=mainnet`, bot token, admin IDs, encryption key, database, Redis, and Mainnet RPC URLs.
2. Start the stack and open `/start`. Approve the user if access control is on.
3. Create a PIN, then create one wallet. Confirm the network list shows only Mainnet networks.
4. Open **Получить**, copy the address, and show the QR for one native asset.
5. Check **Балансы**. An RPC failure must show an error, not a fake zero success.
6. Send a dust amount to an address you control. Confirm with the PIN and verify the hash on the explorer.
7. Create a small Check, claim it from a second approved user, and confirm the password message is deleted from chat.
8. Keep the first live amounts tiny until deposit credit and withdrawal confirmation both appear in **История**.
