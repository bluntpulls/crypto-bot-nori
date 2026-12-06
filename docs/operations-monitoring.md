# Operations monitoring and incident response

## Worker instances and leases

Worker health is recorded per process instance. Instance IDs are generated once
per worker type in each process; a process restart creates a new ID. Each
instance records its host/container label, process ID, start time, application
version, heartbeat, last successful run, and sanitized failure category.
Lifecycle/failure events are append-only and retained for audit history.
Instances with no recent heartbeat are reported stale; gracefully exiting
instances remain visible as stopped rather than being deleted.

The health endpoint reports both each instance and an aggregate worker-type
status. One healthy instance does not hide a stale sibling. All monitored worker
types can run concurrently except `telegram_bot_process` and
`telegram_polling_bot`, which have separate database leases. The former owns the
background watcher; the latter owns Telegram long polling. Each lease is acquired
atomically, renewed while its process runs, and expires after 60 seconds if the
process crashes. Compose health checks the polling bot's own lease and heartbeat.
An expired lease can be recovered; a live, unexpired lease cannot be taken over.
Lease loss causes the associated process to stop its work loop. Other worker types
use their existing database row locks, `SKIP LOCKED` claims, idempotency, or
outbox leases, so separate instances remain independently observable.

Migration `0044_worker_instance_monitoring` adds instance, lifecycle-event, and
lease tables. Downgrade refuses to remove any instance, lease, or lifecycle
evidence. Operational history must be archived according to the deployment's
retention policy before an operator considers a schema rollback. and incident response

## Status and access

The sanitized operational report is available at `GET /admin/operations/health`.
It uses the existing operator Bearer-token authorization on the admin router.
It reports infrastructure health separately from execution authorization;
`execution_permitted` remains false and a healthy report does not authorize
signing, broadcasting, withdrawals, payouts, or funds movement.

Worker heartbeats are stored in PostgreSQL with worker identity, version,
last attempt, last success, current state, consecutive failures, and a
sanitized error category. The report treats an enabled worker with no heartbeat,
a stopped worker, or a stale heartbeat as unavailable. A process restart
updates the start time while preserving the previous successful-run time. A
worker that disappears without a shutdown update becomes unavailable after its
configured staleness threshold.

Redis is optional to the monitoring report. When `REDIS_URL` is empty it is
reported as `configuration_missing` and does not degrade overall health; the
Telegram bot itself requires Redis for its existing middleware and handlers.
The TRON provider
component reports configuration and the timestamp/agreement of previously
verified evidence; the readiness request does not make live RPC calls. KMS
connectivity and signer identity are not probed, and the AWS KMS signer adapter
is still unimplemented.

## Telegram alerting

Alerts are disabled by default. To opt in, set
`OPERATIONS_ALERTS_ENABLED=true`, configure positive administrator Telegram IDs
in `ADMIN_IDS`, then run the separate monitor process:

```powershell
python -m app.workers.operations_monitoring
```

The dispatcher sends only to those configured administrator IDs. Alert records
are persisted and deduplicated in PostgreSQL, with a configurable per-alert
rate limit. Messages contain only an alert type and severity; they never
include customer data, transaction payloads, credentials, or exception text.
Alerts trigger no financial or reservation changes.

During a database outage, the database cannot persist a new alert. The monitor
can send a rate-limited, sanitized transient database/migration alert when
Telegram is available, but this delivery cannot be made durable until the
database recovers. Use an external uptime monitor for independent database
outage detection. Alert records in PostgreSQL are not a replacement for
off-host audit retention.

## Shutdown and incident procedures

### Emergency global shutdown

1. Disable the deployment-level financial execution authorization and keep
   `NETWORK_MODE=testnet`.
2. Keep signer, broadcaster, payout processing, outbox release, and all
   financial workers disabled.
3. Stop worker processes through the deployment supervisor; do not delete
   heartbeat or alert rows.
4. Preserve transaction, approval, reservation, and audit evidence. Do not
   cancel payouts or release reservations as part of shutdown.
5. Verify the admin health report shows execution disabled and workers either
   intentionally disabled or stopped/stale.

### Suspected duplicate transaction or uncertain broadcast

1. Disable payout processing and broadcaster authorization immediately.
2. Do not rebroadcast. Preserve the persisted transaction identity and all
   broadcast-attempt evidence.
3. Reconcile only through the approved transaction lookup and solidified-chain
   proof workflow; escalate unresolved cases for manual review.
4. Do not settle a payout or release its reservation based only on an alert.

### Provider disagreement or liquidity mismatch

1. Disable approvals and payout release.
2. Preserve both providers' evidence references and the latest verified
   liquidity records.
3. Do not substitute caller-supplied balances or a single provider response.
4. Resume only after the configured independent providers agree on network,
   wallet, token, solidified block, and balances.

### Database outage

1. Stop workers that require PostgreSQL; do not run recovery against another
   database or reuse a user database for tests.
2. Preserve logs and external alert-delivery records. PostgreSQL-backed
   heartbeats and alerts cannot be written while it is unavailable.
3. Restore the same isolated production database from the approved recovery
   procedure and verify the migration head before restarting workers.

### Worker restart or repeated failures

1. Record the worker identity, version, last attempt, last success, and safe
   error category from the admin health report.
2. Stop only the affected worker through the deployment supervisor; preserve
   database state and financial reservations.
3. Correct the underlying dependency or configuration, then restart one
   instance and verify a fresh heartbeat and successful run before restoring
   any operational role.

### Failed migration

1. Stop application and worker deployment.
2. Preserve the database and migration logs; do not mark a migration complete
   manually or downgrade through operational alert/heartbeat records.
3. Restore from the approved backup or apply a reviewed forward repair, then
   verify `alembic_version` and schema invariants before restart.

### Compromised credentials

1. Disable affected integrations and financial execution.
2. Revoke and rotate the credential at its source using the secret-management
   procedure; do not paste it into logs, tickets, or alert messages.
3. Review access and audit records from a clean administrative session.
4. Do not delete operational evidence or release financial reservations during
   credential rotation.

This monitoring stage does not make the application production-ready and does
not enable Mainnet, USDT, signing, broadcasting, withdrawals, or payouts.
