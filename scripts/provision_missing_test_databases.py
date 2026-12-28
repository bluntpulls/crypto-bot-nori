from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import asyncpg
from sqlalchemy.engine import URL

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import scripts.provision_isolated_test_databases as base


@dataclass(frozen=True)
class TestDatabaseTarget:
    variable: str
    database: str
    revision: str
    upgrade_from: str | None = None


BASELINE_REVISION = base.TARGET_REVISION
LATEST_REVISION = "0080_ledger_status_nonce_lock"
WITHDRAWAL_TEST_REVISION = LATEST_REVISION
LEGACY_WITHDRAWAL_REVISION = "0044_worker_instance_monitoring"
OPERATIONS_TEST_REVISION = "0067_tron_native_deposits"
TARGETS = (
    TestDatabaseTarget(
        "STAGE_2_5_LEDGER_TEST_DATABASE_URL",
        "stage25_ledger_test",
        LATEST_REVISION,
        upgrade_from=BASELINE_REVISION,
    ),
    TestDatabaseTarget(
        "STAGE_2_8_FEE_TEST_DATABASE_URL",
        "stage28_fee_test",
        LATEST_REVISION,
        upgrade_from=BASELINE_REVISION,
    ),
    TestDatabaseTarget(
        "STAGE_3_5_2_TEST_DATABASE_URL",
        "stage352_test_nori_r2",
        WITHDRAWAL_TEST_REVISION,
        upgrade_from=LEGACY_WITHDRAWAL_REVISION,
    ),
    TestDatabaseTarget(
        "STAGE21_TEST_DATABASE_URL",
        "stage21_test_nori_r2",
        LATEST_REVISION,
        upgrade_from=BASELINE_REVISION,
    ),
    TestDatabaseTarget(
        "OPS_TEST_DATABASE_URL",
        "operations_test_nori_r2",
        OPERATIONS_TEST_REVISION,
        upgrade_from=BASELINE_REVISION,
    ),
)
_TARGET_BY_VARIABLE = {target.variable: target for target in TARGETS}
_SAFE_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]*\Z")
_GITIGNORE_RULE = ".env.*"


def _database_marker(
    target: TestDatabaseTarget,
    revision: str | None = None,
) -> str:
    return f"nori_test_database:{target.variable}:{revision or target.revision}"


def _quoted_identifier(value: str) -> str:
    if not _SAFE_IDENTIFIER.fullmatch(value):
        raise ValueError("Database identifier is not in the fixed allowlist format.")
    return f'"{value}"'


def _expected_data_directory() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        raise RuntimeError("LOCALAPPDATA is required to verify the isolated cluster.")
    return Path(local_app_data) / "NORI_Test_PostgreSQL17" / "data"


def _runner_password() -> str:
    stage22_url = base._setting_from_file(
        base.ENV_FILE,
        "STAGE22_TEST_DATABASE_URL",
    )
    stage22 = base.parse_runner_database_url(
        stage22_url,
        base.DATABASES["STAGE22_TEST_DATABASE_URL"],
    )
    if not stage22.password:
        raise ValueError("The existing isolated Stage22 URL has no runner credential.")

    configured_password = base.local_secret_setting(base.RUNNER_PASSWORD_ENV)
    if configured_password and configured_password != stage22.password:
        raise ValueError(
            "The local runner password does not match the existing Stage22 test URL."
        )
    return configured_password or stage22.password


def _validate_local_configuration(
    targets: tuple[TestDatabaseTarget, ...],
) -> tuple[URL, str, dict[str, URL]]:
    config_path = base.ENV_FILE
    if config_path.is_symlink() or config_path.parent.resolve() != base.PROJECT_ROOT.resolve():
        raise ValueError("The ignored test config path is not a regular project-local file.")
    if not (base.PROJECT_ROOT / ".gitignore").is_file():
        raise ValueError("The project .gitignore file is required.")
    ignore_rules = (base.PROJECT_ROOT / ".gitignore").read_text(
        encoding="utf-8"
    ).splitlines()
    if _GITIGNORE_RULE not in ignore_rules:
        raise ValueError("The local test config is not covered by the Git ignore rules.")

    admin = base.parse_admin_url(base.local_secret_setting(base.ADMIN_URL_ENV))
    password = _runner_password()
    configured: dict[str, URL] = {}
    for target in targets:
        existing = base._setting_from_file(config_path, target.variable)
        if existing is None:
            continue
        parsed = base.parse_runner_database_url(existing, target.database)
        if parsed.password != password:
            raise ValueError(
                f"{target.variable} has a different runner credential in the ignored config."
            )
        configured[target.variable] = parsed
    return admin, password, configured


def check_config(targets: tuple[TestDatabaseTarget, ...]) -> int:
    try:
        _validate_local_configuration(targets)
    except (OSError, ValueError, RuntimeError) as exc:
        print(
            f"Configuration rejected: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1
    print(
        f"Configuration valid for {len(targets)} isolated test database target(s); "
        "credentials and URLs were not displayed."
    )
    print("No PostgreSQL connection or file/database changes were made.")
    return 0


async def _connect_admin(admin_url: URL) -> asyncpg.Connection:
    return await asyncpg.connect(
        host=admin_url.host,
        port=admin_url.port,
        user=admin_url.username,
        password=admin_url.password,
        database=admin_url.database,
        timeout=8,
        server_settings={"application_name": "nori_additional_test_db_provisioner"},
    )


async def _validate_server(
    connection: asyncpg.Connection,
) -> tuple[dict[str, bool], dict[str, bool]]:
    identity = await connection.fetchrow(
        """
        SELECT current_database() AS database,
               current_setting('port')::integer AS port,
               current_setting('data_directory') AS data_directory
        """
    )
    expected_directory = os.path.normcase(
        os.path.normpath(str(_expected_data_directory()))
    )
    actual_directory = os.path.normcase(
        os.path.normpath(identity["data_directory"])
    )
    if (
        identity["database"] != "postgres"
        or identity["port"] != base.POSTGRES_PORT
        or actual_directory != expected_directory
    ):
        raise RuntimeError(
            "Connected PostgreSQL identity does not match the isolated test cluster."
        )

    admin_role = await connection.fetchrow(
        """
        SELECT rolsuper, rolcreatedb, rolcreaterole
        FROM pg_roles WHERE rolname = current_user
        """
    )
    runner_role = await connection.fetchrow(
        """
        SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole,
               rolreplication, rolbypassrls
        FROM pg_roles WHERE rolname = $1
        """,
        base.RUNNER_ROLE,
    )
    if admin_role is None or runner_role is None:
        raise RuntimeError("Required isolated PostgreSQL roles could not be verified.")
    if not (admin_role["rolsuper"] or admin_role["rolcreatedb"]):
        raise PermissionError("The isolated admin role cannot create test databases.")
    if (
        not runner_role["rolcanlogin"]
        or runner_role["rolsuper"]
        or runner_role["rolcreatedb"]
        or runner_role["rolcreaterole"]
        or runner_role["rolreplication"]
        or runner_role["rolbypassrls"]
    ):
        raise RuntimeError("The existing test runner role has unexpected privileges.")
    return dict(admin_role), dict(runner_role)


async def _existing_target(
    connection: asyncpg.Connection,
    target: TestDatabaseTarget,
) -> asyncpg.Record | None:
    return await connection.fetchrow(
        """
        SELECT d.datname, pg_get_userbyid(d.datdba) AS owner,
               shobj_description(d.oid, 'pg_database') AS marker
        FROM pg_database AS d
        WHERE d.datname = $1
        """,
        target.database,
    )


async def _validate_existing_target(
    connection: asyncpg.Connection,
    target: TestDatabaseTarget,
) -> str | None:
    existing = await _existing_target(connection, target)
    if existing is None:
        return None
    accepted_markers = {_database_marker(target)}
    if target.upgrade_from is not None:
        accepted_markers.add(_database_marker(target, target.upgrade_from))
    if (
        existing["owner"] != base.RUNNER_ROLE
        or existing["marker"] not in accepted_markers
    ):
        raise RuntimeError(
            f"Target {target.database} already exists without this provisioner's "
            "isolation marker; it was not changed."
        )
    return existing["marker"]


async def _verify_database(
    admin: asyncpg.Connection,
    target: TestDatabaseTarget,
    runner_password: str,
    *,
    expected_revision: str | None = None,
    expected_marker: str | None = None,
) -> int:
    revision = expected_revision or target.revision
    marker_value = expected_marker or _database_marker(target)
    owner = await admin.fetchval(
        "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = $1",
        target.database,
    )
    marker = await admin.fetchval(
        "SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = $1",
        target.database,
    )
    if owner != base.RUNNER_ROLE or marker != marker_value:
        raise RuntimeError(f"Database ownership verification failed for {target.database}.")

    connection = await asyncpg.connect(
        host="127.0.0.1",
        port=base.POSTGRES_PORT,
        user=base.RUNNER_ROLE,
        password=runner_password,
        database=target.database,
        timeout=8,
        server_settings={"application_name": "nori_additional_test_db_verifier"},
    )
    try:
        row = await connection.fetchrow(
            """
            SELECT current_database() AS database, current_user AS role,
                   current_setting('port')::integer AS port,
                   (SELECT version_num FROM alembic_version) AS revision,
                   (SELECT oid FROM pg_database
                    WHERE datname = current_database()) AS oid
            """
        )
        if (
            row["database"] != target.database
            or row["role"] != base.RUNNER_ROLE
            or row["port"] != base.POSTGRES_PORT
            or row["revision"] != revision
        ):
            raise RuntimeError(
                f"Database identity or migration verification failed for {target.database}."
            )
        await base._verify_runner_owned_objects(connection, target.database)
        return row["oid"]
    finally:
        await connection.close()


def _append_urls(
    targets: tuple[TestDatabaseTarget, ...],
    runner_password: str,
) -> None:
    missing: list[str] = []
    for target in targets:
        current = base._setting_from_file(base.ENV_FILE, target.variable)
        if current is None:
            url = base.runner_database_url(target.database, runner_password)
            missing.append(f"{target.variable}={url}")
            continue
        parsed = base.parse_runner_database_url(current, target.database)
        if parsed.password != runner_password:
            raise ValueError(
                f"{target.variable} has a different runner credential; "
                "no config was written."
            )

    if not missing:
        return
    separator = ""
    if base.ENV_FILE.exists() and base.ENV_FILE.stat().st_size:
        with base.ENV_FILE.open("rb") as stream:
            stream.seek(-1, os.SEEK_END)
            separator = "" if stream.read(1) in {b"\n", b"\r"} else "\n"
    mode = "a" if base.ENV_FILE.exists() else "x"
    with base.ENV_FILE.open(mode, encoding="utf-8", newline="\n") as stream:
        if separator:
            stream.write(separator)
        stream.write("\n".join(missing) + "\n")


async def provision_target(
    target: TestDatabaseTarget,
    *,
    apply: bool,
) -> None:
    admin_url, runner_password, _ = _validate_local_configuration((target,))
    admin = await _connect_admin(admin_url)
    try:
        await _validate_server(admin)
        existing_marker = await _validate_existing_target(admin, target)
        exists = existing_marker is not None
        if not apply:
            state = "managed target exists" if exists else "target name is free"
            print(
                f"Preflight passed for {target.variable}: {state}; "
                f"required revision {target.revision}."
            )
            print("No role, database, migration, or local file changes were made.")
            return

        if not exists:
            database = _quoted_identifier(target.database)
            role = _quoted_identifier(base.RUNNER_ROLE)
            await admin.execute(
                f"CREATE DATABASE {database} OWNER {role} "
                "TEMPLATE template0 ENCODING 'UTF8'"
            )
            marker = _database_marker(target).replace("'", "''")
            await admin.execute(
                f"COMMENT ON DATABASE {database} IS '{marker}'"
            )
        elif existing_marker != _database_marker(target):
            previous_revision = target.upgrade_from
            previous_marker = _database_marker(target, previous_revision)
            if previous_revision is None or existing_marker != previous_marker:
                raise RuntimeError(
                    f"Existing target {target.database} is not at an approved "
                    "migration starting point."
                )
            await _verify_database(
                admin,
                target,
                runner_password,
                expected_revision=previous_revision,
                expected_marker=previous_marker,
            )

        database_url = base.runner_database_url(
            target.database,
            runner_password,
        )
        base._run_alembic(
            database_url,
            ["upgrade", target.revision],
            runner_password,
        )
        current = base._run_alembic(
            database_url,
            ["current"],
            runner_password,
        )
        if target.revision not in current:
            raise RuntimeError(
                f"Alembic current did not report the required revision for {target.database}."
            )
        if exists and existing_marker != _database_marker(target):
            database = _quoted_identifier(target.database)
            marker = _database_marker(target).replace("'", "''")
            await admin.execute(
                f"COMMENT ON DATABASE {database} IS '{marker}'"
            )
        if target.revision == LATEST_REVISION:
            base._run_alembic(database_url, ["check"], runner_password)

        await _verify_database(admin, target, runner_password)
        _append_urls((target,), runner_password)
        print(
            f"Provisioned and verified {target.variable} at {target.revision}; "
            "the runner URL was stored in ignored .env.test.local."
        )
    finally:
        await admin.close()


def _select_targets(variable: str | None) -> tuple[TestDatabaseTarget, ...]:
    if variable is None:
        return TARGETS
    try:
        return (_TARGET_BY_VARIABLE[variable],)
    except KeyError:
        raise ValueError("Unknown isolated test database target.") from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Provision separately guarded NORI integration test databases "
            "on the isolated loopback PostgreSQL cluster."
        )
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--apply",
        action="store_true",
        help="Create only allowlisted test databases, migrate, verify, and append local URLs.",
    )
    action.add_argument(
        "--check-config",
        action="store_true",
        help="Check local credential/config prerequisites without connecting.",
    )
    parser.add_argument(
        "--target",
        choices=tuple(_TARGET_BY_VARIABLE),
        help="Limit preflight/provisioning to one exact allowlisted test target.",
    )
    args = parser.parse_args(argv)
    try:
        targets = _select_targets(args.target)
        if args.check_config:
            return check_config(targets)
        for target in targets:
            asyncio.run(provision_target(target, apply=args.apply))
    except Exception as exc:
        print(
            f"Additional database provisioning stopped: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
