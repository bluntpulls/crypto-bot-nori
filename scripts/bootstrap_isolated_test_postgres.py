from __future__ import annotations

import argparse
import os
import secrets
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PROJECT_PYTHON = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
POSTGRES_PORT_ENV = "NORIX_TEST_DATABASE_PORT"
DEFAULT_POSTGRES_PORT = 55433
_port_value = os.environ.get(POSTGRES_PORT_ENV, str(DEFAULT_POSTGRES_PORT))
try:
    POSTGRES_PORT = int(_port_value)
except ValueError:
    raise ValueError(f"{POSTGRES_PORT_ENV} must be 55433 or 55434.") from None
if POSTGRES_PORT not in {55433, 55434}:
    raise ValueError(f"{POSTGRES_PORT_ENV} must be 55433 or 55434.")
ADMIN_ROLE = "nori_test_admin"
ADMIN_URL_ENV = "NORIX_TEST_ADMIN_DATABASE_URL"
RUNNER_CONFIG_FILE = PROJECT_ROOT / ".env.test.local"
ADMIN_CONFIG_FILE = PROJECT_ROOT / ".env.test.admin.local"
LOOP_PROBE_SECONDS = 8


@dataclass(frozen=True)
class BootstrapPaths:
    base_dir: Path
    data_dir: Path
    bin_dir: Path
    admin_config_file: Path
    runner_config_file: Path

    @property
    def initdb(self) -> Path:
        return self.bin_dir / "initdb.exe"

    @property
    def pg_ctl(self) -> Path:
        return self.bin_dir / "pg_ctl.exe"

    @property
    def psql(self) -> Path:
        return self.bin_dir / "psql.exe"


def resolve_paths() -> BootstrapPaths:
    user_profile = os.environ.get("USERPROFILE")
    if not user_profile:
        raise RuntimeError("USERPROFILE is not available.")
    local_root = Path(user_profile) / "AppData" / "Local"
    return BootstrapPaths(
        base_dir=local_root / "NORI_Test_PostgreSQL17",
        data_dir=local_root / "NORI_Test_PostgreSQL17" / "data",
        bin_dir=local_root / "Stage13Verification" / "PostgreSQL17" / "bin",
        admin_config_file=ADMIN_CONFIG_FILE,
        runner_config_file=RUNNER_CONFIG_FILE,
    )


def _probe_default_asyncio_loop() -> bool:
    probe = "import asyncio; asyncio.run(asyncio.sleep(0))"
    try:
        result = subprocess.run(
            [str(PROJECT_PYTHON), "-c", probe],
            capture_output=True,
            text=True,
            check=False,
            timeout=LOOP_PROBE_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return False
    return result.returncode == 0


def _assert_free_loopback_port() -> None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", POSTGRES_PORT))
    except OSError:
        raise RuntimeError(
            f"127.0.0.1:{POSTGRES_PORT} is unavailable; no setup was performed."
        ) from None


def check_preconditions(
    paths: BootstrapPaths,
    *,
    loop_probe: Callable[[], bool] = _probe_default_asyncio_loop,
    port_probe: Callable[[], None] = _assert_free_loopback_port,
) -> None:
    if os.name != "nt":
        raise RuntimeError("This bootstrap script is Windows-only.")
    if paths.base_dir.exists() or paths.data_dir.exists():
        raise RuntimeError(
            "The isolated test directory already exists; refusing to overwrite it."
        )
    for config_path in (paths.admin_config_file, paths.runner_config_file):
        if config_path.exists():
            raise RuntimeError(
                f"{config_path.name} already exists; refusing to overwrite it."
            )
    for executable in (paths.initdb, paths.pg_ctl, paths.psql):
        if not executable.is_file():
            raise RuntimeError(f"Required PostgreSQL utility is missing: {executable.name}.")
    if not PROJECT_PYTHON.is_file():
        raise RuntimeError("The project virtual-environment Python interpreter is missing.")

    port_probe()
    if not loop_probe():
        raise RuntimeError(
            "asyncio loop initialization did not complete; the existing guarded "
            "provisioner cannot run safely in this process environment."
        )


def _clean_postgres_environment() -> dict[str, str]:
    environment = os.environ.copy()
    for key in tuple(environment):
        if key.startswith("PG"):
            environment.pop(key)
    return environment


def _run_checked(
    command: list[str],
    *,
    description: str,
    environment: dict[str, str] | None = None,
    timeout: int = 180,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        command,
        cwd=PROJECT_ROOT,
        env=environment if environment is not None else _clean_postgres_environment(),
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )
    if result.returncode:
        detail = (result.stdout + result.stderr).strip()
        raise RuntimeError(
            f"{description} failed with exit code {result.returncode}.\n{detail}"
        )
    return result


def _write_admin_config(path: Path, password: str) -> str:
    encoded_password = quote(password, safe="")
    admin_url = (
        f"postgresql://{ADMIN_ROLE}:{encoded_password}"
        f"@127.0.0.1:{POSTGRES_PORT}/postgres"
    )
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(f"{ADMIN_URL_ENV}={admin_url}\n")
    return admin_url


def _verify_server(paths: BootstrapPaths, password: str) -> None:
    environment = _clean_postgres_environment()
    environment.update(
        {
            "PGPASSWORD": password,
            "PGCONNECT_TIMEOUT": "3",
            "PGAPPNAME": "nori_isolated_bootstrap_verify",
        }
    )
    query = (
        "SELECT current_database(), current_user, "
        "current_setting('port'), current_setting('data_directory');"
    )
    result = _run_checked(
        [
            str(paths.psql),
            "-X",
            "-A",
            "-t",
            "-F",
            "\t",
            "-v",
            "ON_ERROR_STOP=1",
            "-h",
            "127.0.0.1",
            "-p",
            str(POSTGRES_PORT),
            "-U",
            ADMIN_ROLE,
            "-d",
            "postgres",
            "-c",
            query,
        ],
        description="Isolated PostgreSQL identity verification",
        environment=environment,
        timeout=5,
    )
    values = result.stdout.strip().split("\t")
    if len(values) != 4:
        raise RuntimeError("Isolated PostgreSQL returned an unexpected identity response.")
    database, role, port, data_directory = values
    expected_data = os.path.normcase(os.path.normpath(str(paths.data_dir)))
    actual_data = os.path.normcase(os.path.normpath(data_directory))
    if (
        database != "postgres"
        or role != ADMIN_ROLE
        or port != str(POSTGRES_PORT)
        or actual_data != expected_data
    ):
        raise RuntimeError("PostgreSQL identity does not match the isolated test cluster.")


def _start_server(paths: BootstrapPaths, log_path: Path) -> None:
    result = subprocess.run(
        [
            str(paths.pg_ctl),
            "-D",
            str(paths.data_dir),
            "-l",
            str(log_path),
            "-o",
            f"-h 127.0.0.1 -p {POSTGRES_PORT}",
            "start",
        ],
        cwd=PROJECT_ROOT,
        env=_clean_postgres_environment(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        timeout=60,
    )
    if result.returncode:
        raise RuntimeError(
            f"pg_ctl could not start the isolated cluster (exit {result.returncode})."
        )


def _wait_for_server(paths: BootstrapPaths, password: str) -> None:
    deadline = time.monotonic() + 30
    last_error: RuntimeError | None = None
    while time.monotonic() < deadline:
        try:
            _verify_server(paths, password)
            return
        except RuntimeError as exc:
            last_error = exc
            time.sleep(0.5)
    raise RuntimeError(
        f"The isolated server did not become verifiable on 127.0.0.1:{POSTGRES_PORT}."
    ) from last_error


def bootstrap(paths: BootstrapPaths) -> None:
    paths.base_dir.mkdir(parents=False, exist_ok=False)
    password = secrets.token_urlsafe(48)
    password_file = paths.base_dir / "initdb-password.tmp"
    with password_file.open("x", encoding="ascii", newline="\n") as stream:
        stream.write(password + "\n")

    try:
        _run_checked(
            [
                str(paths.initdb),
                "-D",
                str(paths.data_dir),
                "--username",
                ADMIN_ROLE,
                "--pwfile",
                str(password_file),
                "--auth-local",
                "scram-sha-256",
                "--auth-host",
                "scram-sha-256",
                "--encoding",
                "UTF8",
                "--no-locale",
            ],
            description="Initializing the new isolated PostgreSQL cluster",
        )
    finally:
        password_file.unlink(missing_ok=True)

    config_path = paths.data_dir / "postgresql.conf"
    with config_path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(
            "\nlisten_addresses = '127.0.0.1'\n"
            f"port = {POSTGRES_PORT}\n"
            "password_encryption = 'scram-sha-256'\n"
        )

    admin_url = _write_admin_config(paths.admin_config_file, password)
    log_path = paths.base_dir / "postgresql.log"
    _start_server(paths, log_path)
    _wait_for_server(paths, password)

    environment = _clean_postgres_environment()
    for name in (
        "DATABASE_URL",
        "WORKER_DATABASE_URL",
        "NORIX_TEST_RUNNER_PASSWORD",
        "STAGE23_TEST_DATABASE_URL",
        "STAGE22_TEST_DATABASE_URL",
        "STAGE_3_3_TEST_DATABASE_URL",
    ):
        environment.pop(name, None)
    environment[ADMIN_URL_ENV] = admin_url
    provisioner = PROJECT_ROOT / "scripts" / "provision_isolated_test_databases.py"
    result = _run_checked(
        [str(PROJECT_PYTHON), str(provisioner), "--apply"],
        description="Running the guarded NORI test database provisioner",
        environment=environment,
        timeout=900,
    )
    print(result.stdout.strip())
    print(
        f"Isolated cluster verified at 127.0.0.1:{POSTGRES_PORT}; "
        "admin credentials are stored in the ignored local test config."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Safely bootstrap a separate local NORI PostgreSQL test cluster."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Create and start the isolated cluster, then run the guarded provisioner.",
    )
    args = parser.parse_args(argv)
    try:
        paths = resolve_paths()
        check_preconditions(paths)
        if not args.apply:
            print("Preflight passed; no directories, credentials, or databases were created.")
            return 0
        bootstrap(paths)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Bootstrap stopped: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
