param(
    [ValidateRange(1, 65535)]
    [int]$Port = 8000
)

$ErrorActionPreference = "Stop"
$Root = $PSScriptRoot
$Python = Join-Path $Root ".venv\Scripts\python.exe"
$EnvFile = Join-Path $Root ".env"
$LogDirectory = Join-Path $env:LOCALAPPDATA "Nori\logs"
$PanelUrl = "http://127.0.0.1:$Port/panel/"

if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw "Project virtual environment is missing: $Python"
}
if (-not (Test-Path -LiteralPath $EnvFile -PathType Leaf)) {
    throw "Existing .env file is missing; no configuration was changed."
}

$settingsProbe = @'
import json
from urllib.parse import urlsplit
from app.core.config import get_settings
from app.core.financial_execution import FINANCIAL_EXECUTION_ENABLED

settings = get_settings()
database = urlsplit(settings.database_url)
redis = urlsplit(settings.redis_url)
print(json.dumps({
    "network_mode": settings.network_mode,
    "deployment_environment": settings.deployment_environment,
    "database_host": database.hostname,
    "database_name": database.path.lstrip("/"),
    "redis_host": redis.hostname,
    "financial_execution_enabled": FINANCIAL_EXECUTION_ENABLED,
    "testnet_financial_execution_enabled": settings.testnet_financial_execution_enabled,
    "testnet_execution_networks": sorted(settings.testnet_execution_network_set),
}))
'@
$settingsJson = $settingsProbe | & $Python -
if ($LASTEXITCODE -ne 0) {
    throw "Could not safely validate the existing configuration."
}
$settings = $settingsJson | ConvertFrom-Json
if (
    $settings.network_mode -ne "testnet" -or
    $settings.deployment_environment -eq "production" -or
    $settings.database_host -notin @("127.0.0.1", "localhost") -or
    $settings.redis_host -notin @("127.0.0.1", "localhost") -or
    $settings.financial_execution_enabled -or
    $settings.testnet_financial_execution_enabled
) {
    throw "Refusing local startup: configuration is not local testnet with financial execution disabled."
}

$seedProbe = @'
import asyncio
import json
from sqlalchemy import select, text
from app.core.config import get_settings
from app.database.models import SupportedNetwork, SupportedToken
from app.database.seed import TESTNET_NETWORKS
from app.database.session import SessionLocal

settings = get_settings()

async def main():
    async with SessionLocal() as session:
        revision = (await session.execute(
            text("SELECT version_num FROM alembic_version")
        )).scalar_one_or_none()
        networks = list((await session.scalars(select(SupportedNetwork))).all())
        tokens = list((await session.scalars(select(SupportedToken))).all())

    networks_by_key = {row.key: row for row in networks}
    network_differences = []
    token_differences = []
    network_fields = (
        "name", "network_family", "chain_id", "is_testnet",
        "native_symbol", "explorer_url", "is_active",
    )
    for item in TESTNET_NETWORKS:
        network = networks_by_key.get(item["key"])
        if network is None:
            network_differences.append(item["key"] + ":missing")
            continue
        for field in network_fields:
            expected = item.get(
                field,
                settings.is_testnet if field == "is_testnet" else None,
            )
            if expected is not None and getattr(network, field) != expected:
                network_differences.append(item["key"] + ":" + field)
        for token_data in item["tokens"]:
            token = next(
                (
                    row for row in tokens
                    if row.network_id == network.id
                    and row.symbol == token_data["symbol"]
                ),
                None,
            )
            if token is None:
                token_differences.append(
                    item["key"] + ":" + token_data["symbol"] + ":missing"
                )
                continue
            for field in (
                "kind", "decimals", "contract_address",
                "coingecko_id", "is_active",
            ):
                expected = token_data.get(
                    field,
                    True if field == "is_active" else None,
                )
                if expected is not None and getattr(token, field) != expected:
                    token_differences.append(
                        item["key"] + ":" + token_data["symbol"] + ":" + field
                    )

    print(json.dumps({
        "revision": revision,
        "network_differences": network_differences,
        "token_differences": token_differences,
    }))

asyncio.run(main())
'@
$seedJson = $seedProbe | & $Python -
if ($LASTEXITCODE -ne 0) {
    throw "Read-only database preflight failed; no application process was started."
}
$seedState = $seedJson | ConvertFrom-Json
if ($seedState.network_differences.Count -gt 0 -or $seedState.token_differences.Count -gt 0) {
    throw "Startup seeding would alter network/catalog records; refusing to start."
}

$headOutput = & $Python -m alembic heads 2>$null
if ($LASTEXITCODE -ne 0) {
    throw "Could not determine the Alembic head; refusing to start."
}
$headLines = @($headOutput | Select-String "\s\(head\)")
if ($headLines.Count -ne 1) {
    throw "Expected exactly one Alembic head; refusing to start."
}
$headRevision = $headLines[0].Line.Split(" ")[0]
if ($seedState.revision -ne $headRevision) {
    throw "Database revision $($seedState.revision) is behind $headRevision; apply migrations explicitly before startup. No migrations were applied."
}

$rootPrefix = [IO.Path]::GetFullPath($Root).TrimEnd("\") + "\"
$projectProcesses = @(
    Get-CimInstance Win32_Process | Where-Object {
        $command = [string]$_.CommandLine
        $executable = [string]$_.ExecutablePath
        $owned = $command.IndexOf($Root, [StringComparison]::OrdinalIgnoreCase) -ge 0 -or
            $executable.StartsWith($rootPrefix, [StringComparison]::OrdinalIgnoreCase)
        $isBot = $command -match "(?i)-m\s+app\.bot\.main"
        $isApi = $command -match "(?i)uvicorn\s+app\.api\.main:app"
        $owned -and ($isBot -or $isApi)
    }
)
if ($projectProcesses.Count -gt 0) {
    $ids = ($projectProcesses | ForEach-Object { $_.ProcessId }) -join ", "
    throw "Project bot/API processes already exist (PID $ids); refusing duplicate startup."
}

$listener = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue |
    Select-Object -First 1
if ($listener) {
    $owner = Get-Process -Id $listener.OwningProcess -ErrorAction SilentlyContinue
    throw "Port $Port is already used by PID $($listener.OwningProcess) ($($owner.ProcessName)); it was not stopped."
}

$leaseProbe = @'
import asyncio
import json
from datetime import UTC, datetime
from app.database.models import OperationalWorkerInstance, OperationalWorkerLease
from app.database.session import SessionLocal

async def main():
    async with SessionLocal() as session:
        lease = await session.get(OperationalWorkerLease, "telegram_polling_bot")
        instance = (
            await session.get(OperationalWorkerInstance, lease.instance_id)
            if lease is not None else None
        )
    active = (
        lease is not None
        and lease.released_at is None
        and lease.expires_at > datetime.now(UTC)
    )
    print(json.dumps({
        "active": active,
        "pid": instance.process_id if instance is not None else None,
        "state": instance.state if instance is not None else None,
    }))

asyncio.run(main())
'@
$leaseJson = $leaseProbe | & $Python -
if ($LASTEXITCODE -ne 0) {
    throw "Could not verify the polling lease; refusing to start a second bot."
}
$lease = $leaseJson | ConvertFrom-Json
if ($lease.active) {
    throw "A Telegram polling lease is active for PID $($lease.pid); refusing duplicate polling."
}

New-Item -ItemType Directory -Path $LogDirectory -Force | Out-Null
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$apiOut = Join-Path $LogDirectory "norix-api-$stamp.out.log"
$apiErr = Join-Path $LogDirectory "norix-api-$stamp.err.log"
$botOut = Join-Path $LogDirectory "nori-bot-$stamp.out.log"
$botErr = Join-Path $LogDirectory "nori-bot-$stamp.err.log"

$apiLauncher = Start-Process `
    -FilePath $Python `
    -ArgumentList @("-m", "uvicorn", "app.api.main:app", "--host", "127.0.0.1", "--port", "$Port") `
    -WorkingDirectory $Root `
    -RedirectStandardOutput $apiOut `
    -RedirectStandardError $apiErr `
    -WindowStyle Hidden `
    -PassThru

$apiReady = $false
for ($attempt = 0; $attempt -lt 30; $attempt++) {
    try {
        $health = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/health" -TimeoutSec 2
        if ($health.status -eq "ok" -and $health.network_mode -eq "testnet") {
            $apiReady = $true
            break
        }
    } catch {
        Start-Sleep -Seconds 1
    }
}
if (-not $apiReady) {
    throw "NoriX API did not become healthy. Logs: $apiOut and $apiErr"
}

$botLauncher = Start-Process `
    -FilePath $Python `
    -ArgumentList @("-m", "app.bot.main") `
    -WorkingDirectory $Root `
    -RedirectStandardOutput $botOut `
    -RedirectStandardError $botErr `
    -WindowStyle Hidden `
    -PassThru

$botReady = $false
$botPid = $null
for ($attempt = 0; $attempt -lt 90; $attempt++) {
    Start-Sleep -Seconds 2
    $leaseJson = $leaseProbe | & $Python - 2>$null
    if ($LASTEXITCODE -eq 0) {
        $lease = $leaseJson | ConvertFrom-Json
        if ($lease.active -and $lease.state -eq "healthy") {
            $botReady = $true
            $botPid = $lease.pid
            break
        }
    }
    $botProcess = Get-Process -Id $botLauncher.Id -ErrorAction SilentlyContinue
    if ($null -eq $botProcess) {
        break
    }
}
if (-not $botReady) {
    throw "Telegram bot did not acquire a healthy polling lease. Logs: $botOut and $botErr"
}

$apiListener = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction Stop |
    Select-Object -First 1
$apiPid = $apiListener.OwningProcess
$pidFile = Join-Path $LogDirectory "nori-local-pids.txt"
@(
    "bot_pid=$botPid"
    "api_pid=$apiPid"
    "started_at=$(Get-Date -Format o)"
) | Set-Content -LiteralPath $pidFile -Encoding ASCII

Write-Output "Telegram polling is healthy (PID $botPid)."
Write-Output "NoriX API is healthy (PID $apiPid)."
Write-Output "Panel URL: $PanelUrl"
Write-Output "Logs: $LogDirectory"
