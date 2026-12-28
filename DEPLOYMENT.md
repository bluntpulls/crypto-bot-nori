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
4. Keep:
   - `NETWORK_MODE=testnet`
   - `TESTNET_FINANCIAL_EXECUTION_ENABLED=false` until you are ready to send testnet funds
   - all `TRON_MAINNET_*` activation flags `false`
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
- Confirm Alembic head is `0080_ledger_status_nonce_lock`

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
5. Recheck `/health` and a testnet receive address.
