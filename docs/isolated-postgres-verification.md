# Isolated PostgreSQL verification

Use this procedure only in a trusted Windows environment that permits connections to the isolated PostgreSQL server at `127.0.0.1:55434`. It does not start PostgreSQL. Do not load production `.env` files, use Stage13 data, connect to port `55432`, or enable financial execution.

## Prerequisites

- PostgreSQL 17, listening on loopback at port `55434`.
- The existing isolated test databases and test URLs in ignored `.env.test.local`:
  - `STAGE23_TEST_DATABASE_URL` → `stage23_test_nori_r2`
  - `STAGE22_TEST_DATABASE_URL` → `stage22_test`
  - `STAGE_3_3_TEST_DATABASE_URL` → `stage33_test_nori_r2`
  - `STAGE_2_5_LEDGER_TEST_DATABASE_URL` → `stage25_ledger_test`
  - `STAGE_2_8_FEE_TEST_DATABASE_URL` → `stage28_fee_test`
  - `STAGE_3_5_2_TEST_DATABASE_URL` → `stage352_test_nori_r2`
  - `STAGE21_TEST_DATABASE_URL` → `stage21_test_nori_r2`
  - `OPS_TEST_DATABASE_URL` → `operations_test_nori_r2`
  - `STAGE_2_6_2_TEST_DATABASE_URL` → a disposable database named `stage262_test_<unique-suffix>` when running treasury-intent tests.
- `norix_test_runner` must be a login role with `NOSUPERUSER NOCREATEDB NOCREATEROLE`, and own or have the required access to the listed test databases. Use the separate local admin URL only for provisioning disposable migration databases.
- The expected migration chain is:
  `0059_wallet_scan_bootstrap` → `0080_ledger_status_nonce_lock` (head). Stage 21, Stage 22, Stage 23, Stage 3.3, Stage 3.5.2, Stage 2.5, and Stage 2.8 test databases used by the full application suite must be migrated through this head. The Operations fixture retains its dedicated earlier revision.

Load only the ignored test configuration into the current PowerShell process. This does not print its values:

```powershell
function Import-LocalTestEnv([string]$Path) {
    foreach ($line in Get-Content -LiteralPath $Path) {
        $text = $line.Trim()
        if (-not $text -or $text.StartsWith('#') -or -not $text.Contains('=')) { continue }
        $key, $value = $text -split '=', 2
        $key = $key.Trim()
        $value = $value.Trim().Trim('"').Trim("'")
        if ($key -match '^[A-Za-z_][A-Za-z0-9_]*$') {
            [Environment]::SetEnvironmentVariable($key, $value, 'Process')
        }
    }
}

Import-LocalTestEnv '.env.test.local'
Import-LocalTestEnv '.env.test.admin.local'
$env:NORIX_TEST_DATABASE_PORT = '55434'
$env:NETWORK_MODE = 'testnet'
$env:DEPLOYMENT_ENV = 'development'
$env:CUSTODIAL_ENABLED = 'false'
$env:FINANCIAL_EXECUTION_ENABLED = 'false'
$env:TESTNET_FINANCIAL_EXECUTION_ENABLED = 'false'
$env:TESTNET_EXECUTION_NETWORKS = ''
$env:TRON_DEPOSIT_WORKER_ENABLED = 'false'
$env:TELEGRAM_BOT_TOKEN = '123456789:LOCAL_TEST_ONLY'
$Python = '.\.venv\Scripts\python.exe'
& $Python scripts\provision_isolated_test_databases.py --check-config
if ($LASTEXITCODE -ne 0) { throw 'Local test configuration guard failed.' }
```

`--check-config` checks configuration and URL isolation only; it does not connect to PostgreSQL. Do not run the provisioner's `--apply` against databases that already exist.

## Database-independent regression suites

Run these without granting test code database-creation or superuser privileges:

```powershell
& $Python -m pytest -q tests\test_financial_execution_policy.py
& $Python -m pytest -q tests\test_financial_controls.py tests\test_withdrawals.py
& $Python -m pytest -q tests\test_quote_review_flows.py tests\test_watcher_service.py
& $Python -m pytest -q tests\test_tron_withdrawal_execution.py tests\test_tron_execution_core.py
& $Python -m pytest -q tests\test_tron_adapter.py
& $Python -m pytest -q tests\test_treasury_outbox_processor.py tests\test_treasury_payout_approval.py
& $Python -m pytest -q tests\test_financial_integrity.py
& $Python -m pytest -q tests\test_isolated_postgres_bootstrap.py tests\test_isolated_test_database_provisioning.py tests\test_missing_test_database_provisioning.py
```

## PostgreSQL integration suites

Run each command with the test environment above loaded. These use only the named isolated test databases; do not point them at production:

```powershell
& $Python -m pytest -q tests\test_transfer_quote_service.py
& $Python -m pytest -q tests\test_miniapp_idempotency.py
& $Python -m pytest -q tests\test_tron_withdrawal_execution_postgres.py
& $Python -m pytest -q tests\test_financial_ledger_service.py
& $Python -m pytest -q tests\test_testnet_deposit_ledger_postgres.py
& $Python -m pytest -q tests\test_deposit_watcher_postgres.py
& $Python -m pytest -q tests\test_tron_deposit_observer.py
& $Python -m pytest -q tests\test_tron_deposit_worker.py
& $Python -m pytest -q tests\test_wallet_creation_scope_postgres.py
& $Python -m pytest -q tests\test_operational_monitoring_postgres.py
& $Python -m pytest -q tests\test_admin_transaction_status.py
& $Python -m pytest -q tests\test_treasury_authorization_concurrency.py
```

## Migration upgrades from 0059, 0060, and 0061

Create four uniquely named disposable databases, owned by `norix_test_runner`. The following uses a timestamp suffix and prompts for the local admin password rather than putting it in the command line:

```powershell
$tag = Get-Date -Format 'yyyyMMddHHmmss'
$db59 = "nori_mig_0059_$tag"
$db60 = "nori_mig_0060_$tag"
$db61 = "nori_mig_0061_$tag"
$dbTreasury = "stage262_test_$tag"

psql -h 127.0.0.1 -p 55434 -U nori_test_admin -d postgres -c "CREATE DATABASE $db59 OWNER norix_test_runner TEMPLATE template0"
if ($LASTEXITCODE -ne 0) { throw 'Could not create the disposable 0059 database.' }
psql -h 127.0.0.1 -p 55434 -U nori_test_admin -d postgres -c "CREATE DATABASE $db60 OWNER norix_test_runner TEMPLATE template0"
if ($LASTEXITCODE -ne 0) { throw 'Could not create the disposable 0060 database.' }
psql -h 127.0.0.1 -p 55434 -U nori_test_admin -d postgres -c "CREATE DATABASE $db61 OWNER norix_test_runner TEMPLATE template0"
if ($LASTEXITCODE -ne 0) { throw 'Could not create the disposable 0061 database.' }
psql -h 127.0.0.1 -p 55434 -U nori_test_admin -d postgres -c "CREATE DATABASE $dbTreasury OWNER norix_test_runner TEMPLATE template0"
if ($LASTEXITCODE -ne 0) { throw 'Could not create the disposable treasury-intent database.' }
```

Use the existing test-runner URL as the credential source; the generated URL is captured into the process environment and is not printed:

```powershell
function Set-MigrationDatabase([string]$Database) {
    $env:NORI_MIGRATION_DATABASE = $Database
    $env:DATABASE_URL = & $Python -c "import os; from sqlalchemy.engine import make_url; print(make_url(os.environ['STAGE23_TEST_DATABASE_URL']).set(database=os.environ['NORI_MIGRATION_DATABASE']).render_as_string(hide_password=False))"
    if ($LASTEXITCODE -ne 0 -or -not $env:DATABASE_URL) { throw 'Could not prepare the disposable database URL.' }
}

function Invoke-Alembic([string[]]$Arguments) {
    & $Python -m alembic @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Alembic failed: $($Arguments -join ' ')" }
}

Set-MigrationDatabase $db59
Invoke-Alembic @('upgrade', '0059_wallet_scan_bootstrap')
Invoke-Alembic @('upgrade', '0065_ethereum_mainnet_deposit_guard')
Invoke-Alembic @('current')
Invoke-Alembic @('check')

Set-MigrationDatabase $db60
Invoke-Alembic @('upgrade', '0060_admin_withdrawal_review')
Invoke-Alembic @('upgrade', '0065_ethereum_mainnet_deposit_guard')
Invoke-Alembic @('current')
Invoke-Alembic @('check')

Set-MigrationDatabase $db61
Invoke-Alembic @('upgrade', '0061_review_guard')
Invoke-Alembic @('upgrade', '0065_ethereum_mainnet_deposit_guard')
Invoke-Alembic @('current')
Invoke-Alembic @('check')

Set-MigrationDatabase $dbTreasury
Invoke-Alembic @('upgrade', 'head')
$env:STAGE_2_6_2_TEST_DATABASE_URL = $env:DATABASE_URL
Invoke-Alembic @('current')
Invoke-Alembic @('check')
```

For each `current` result, confirm `0065_ethereum_mainnet_deposit_guard`. Do not test downgrades against databases containing financial history.

Run the treasury intent PostgreSQL suite against the disposable schema:

```powershell
& $Python -m pytest -q tests\test_treasury_intent_approval.py
```

## Cleanup

Close pytest, Alembic, and `psql` sessions first. Drop only the four timestamped databases created above, after verifying each exact name and owner in `psql`:

```powershell
psql -h 127.0.0.1 -p 55434 -U nori_test_admin -d postgres -c "\l"
# Confirm the exact generated names are owned by norix_test_runner, then:
psql -h 127.0.0.1 -p 55434 -U nori_test_admin -d postgres -c "DROP DATABASE $db59"
psql -h 127.0.0.1 -p 55434 -U nori_test_admin -d postgres -c "DROP DATABASE $db60"
psql -h 127.0.0.1 -p 55434 -U nori_test_admin -d postgres -c "DROP DATABASE $db61"
psql -h 127.0.0.1 -p 55434 -U nori_test_admin -d postgres -c "DROP DATABASE $dbTreasury"
```

Do not use `IF EXISTS`, wildcard cleanup, or drop any of the eight persistent test databases.

## Mini App

```powershell
npm.cmd run test:miniapp
```
