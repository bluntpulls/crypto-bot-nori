# BACKUP_RESTORE

Back up PostgreSQL and the encryption key separately. A database dump without `ENCRYPTION_KEY` cannot spend funds; a key without the dump cannot reconstruct wallets.

## Backup

```bash
mkdir -p /var/backups/nori
docker compose exec -T postgres pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB" \
  | gzip > "/var/backups/nori/wallet_bot-$(date +%F).sql.gz"
```

Store `ENCRYPTION_KEY` in the host secret manager or an offline sealed copy. Do not put it in the SQL dump directory.

Also keep:

- `.env` in a root-only path
- Redis is cache/rate-limit state and can be rebuilt

## Restore

```bash
docker compose up -d postgres
gunzip -c /var/backups/nori/wallet_bot-YYYY-MM-DD.sql.gz \
  | docker compose exec -T postgres psql -U "$POSTGRES_USER" "$POSTGRES_DB"
docker compose run --rm api python -m alembic upgrade head
docker compose up -d api bot
```

Restore the same `ENCRYPTION_KEY` that encrypted the wallet rows. If you rotated keys, also restore `ENCRYPTION_KEY_PREVIOUS` until every row is re-encrypted.

## Verify

1. `/health` returns ok.
2. An approved user can open **Кошельки** and see the same addresses.
3. Balances come from RPC, not from a fabricated zero after an RPC error.
