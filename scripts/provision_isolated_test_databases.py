from __future__ import annotations

import argparse
import asyncio
import os
import secrets
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

import asyncpg
from sqlalchemy.engine import URL, make_url

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ADMIN_URL_ENV = "NORIX_TEST_ADMIN_DATABASE_URL"
RUNNER_PASSWORD_ENV = "NORIX_TEST_RUNNER_PASSWORD"
POSTGRES_PORT_ENV = "NORIX_TEST_DATABASE_PORT"
RUNNER_ROLE = "norix_test_runner"
DEFAULT_POSTGRES_PORT = 55433
TARGET_REVISION = "0059_wallet_scan_bootstrap"
DATABASE_REVISIONS = {
    "STAGE23_TEST_DATABASE_URL": "0080_ledger_status_nonce_lock",
    "STAGE22_TEST_DATABASE_URL": "0080_ledger_status_nonce_lock",
    "STAGE_3_3_TEST_DATABASE_URL": "0080_ledger_status_nonce_lock",
}
ENV_FILE = PROJECT_ROOT / ".env.test.local"
ADMIN_CONFIG_FILE = PROJECT_ROOT / ".env.test.admin.local"
DATABASES = {
    "STAGE23_TEST_DATABASE_URL": "stage23_test_nori_r2",
    "STAGE22_TEST_DATABASE_URL": "stage22_test",
    "STAGE_3_3_TEST_DATABASE_URL": "stage33_test_nori_r2",
}


def _setting_from_file(path: Path, name: str) -> str | None:
    if not path.exists():
        return None
    matches: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, candidate = stripped.split("=", 1)
        if key.strip() == name:
            matches.append(candidate.strip().strip("\"'"))
    if len(matches) > 1:
        raise ValueError(f"{name} appears more than once in {path.name}.")
    return matches[0] if matches else None


def _configured_postgres_port() -> int:
    value = os.environ.get(POSTGRES_PORT_ENV)
    if value is None:
        value = _setting_from_file(ENV_FILE, POSTGRES_PORT_ENV)
    if value is None:
        return DEFAULT_POSTGRES_PORT
    try:
        port = int(value)
    except ValueError:
        raise ValueError(f"{POSTGRES_PORT_ENV} must be 55433 or 55434.") from None
    if port not in {55433, 55434}:
        raise ValueError(f"{POSTGRES_PORT_ENV} must be 55433 or 55434.")
    return port


POSTGRES_PORT = _configured_postgres_port()


def local_secret_setting(name: str) -> str | None:
    value = os.environ.get(name)
    if value:
        return value
    if name not in {ADMIN_URL_ENV, RUNNER_PASSWORD_ENV} or not ADMIN_CONFIG_FILE.exists():
        return None

    return _setting_from_file(ADMIN_CONFIG_FILE, name)


def _test_database_url_setting(name: str) -> tuple[str | None, str]:
    value = os.environ.get(name)
    if value:
        return value, "process"
    return _setting_from_file(ENV_FILE, name), "file"


def parse_admin_url(raw_url: str | None) -> URL:
    if not raw_url:
        raise ValueError(
            f"Set {ADMIN_URL_ENV} locally or in ignored {ADMIN_CONFIG_FILE.name}; "
            "do not use a test-database URL."
        )
    try:
        parsed = make_url(raw_url)
    except Exception:
        raise ValueError("Admin URL is not a valid SQLAlchemy PostgreSQL URL.") from None
    if (
        parsed.drivername not in {"postgresql", "postgresql+asyncpg"}
        or parsed.host not in {"127.0.0.1", "localhost", "::1"}
        or parsed.port != POSTGRES_PORT
        or parsed.database != "postgres"
        or not parsed.username
        or parsed.username in {"norix_app", RUNNER_ROLE}
        or not parsed.password
        or parsed.query
    ):
        raise ValueError(
            f"Admin URL must use loopback PostgreSQL port {POSTGRES_PORT} and the postgres database, "
            "with credentials supplied locally and no URL query options."
        )
    return parsed


def parse_runner_database_url(
    raw_url: str | None,
    expected_database: str,
    *,
    expected_port: int = POSTGRES_PORT,
) -> URL:
    if not raw_url:
        raise ValueError("Test database URL is not configured.")
    try:
        parsed = make_url(raw_url)
    except Exception:
        raise ValueError("Test database URL is malformed.") from None
    if (
        parsed.drivername != "postgresql+asyncpg"
        or parsed.host not in {"127.0.0.1", "localhost", "::1"}
        or parsed.port != expected_port
        or parsed.database != expected_database
        or parsed.username != RUNNER_ROLE
        or parsed.query
    ):
        raise ValueError(
            "Refusing database URL: it must use the exact isolated database, "
            f"loopback port {expected_port}, and norix_test_runner."
        )
    return parsed


def runner_database_url(database: str, password: str) -> str:
    return URL.create(
        "postgresql+asyncpg",
        username=RUNNER_ROLE,
        password=password,
        host="127.0.0.1",
        port=POSTGRES_PORT,
        database=database,
    ).render_as_string(hide_password=False)


def check_local_configuration() -> int:
    """Report local provisioning/test prerequisites without connecting or printing secrets."""
    ready = True
    try:
        admin_url = local_secret_setting(ADMIN_URL_ENV)
    except ValueError:
        admin_url = None
        print(f"{ADMIN_URL_ENV}: invalid duplicate entries")
        ready = False
    if admin_url is None:
        print(f"{ADMIN_URL_ENV}: missing")
        ready = False
    else:
        try:
            parse_admin_url(admin_url)
        except ValueError:
            print(f"{ADMIN_URL_ENV}: present but rejected by loopback/port/database guard")
            ready = False
        else:
            print(f"{ADMIN_URL_ENV}: configured for the isolated loopback admin target")

    try:
        runner_password = local_secret_setting(RUNNER_PASSWORD_ENV)
    except ValueError:
        runner_password = None
        print(f"{RUNNER_PASSWORD_ENV}: invalid duplicate entries")
        ready = False
    if runner_password:
        print(f"{RUNNER_PASSWORD_ENV}: configured (value hidden)")
    else:
        print(
            f"{RUNNER_PASSWORD_ENV}: not set "
            "(only required if the restricted test role already exists)"
        )

    for variable, database in DATABASES.items():
        try:
            database_url, source = _test_database_url_setting(variable)
        except ValueError:
            print(f"{variable}: invalid duplicate entries")
            ready = False
            continue
        if database_url is None:
            print(f"{variable}: missing from process environment and {ENV_FILE.name}")
            ready = False
            continue
        try:
            parse_runner_database_url(database_url, database)
        except ValueError:
            print(f"{variable}: present but rejected by database/role/loopback guard")
            ready = False
        else:
            if source == "file":
                print(f"{variable}: valid in {ENV_FILE.name}, but not loaded into this process")
                ready = False
            else:
                print(f"{variable}: configured for its isolated test database")

    print("No PostgreSQL connection, role/database change, migration, or file write was attempted.")
    if not ready:
        print("Configuration is incomplete or failed an isolation check.")
        return 1
    print("Local configuration checks passed; PostgreSQL reachability was not tested.")
    return 0


def _redact(text: str, secrets_to_hide: list[str]) -> str:
    for secret in secrets_to_hide:
        if secret:
            text = text.replace(secret, "[redacted]")
            text = text.replace(quote(secret, safe=""), "[redacted]")
    return text


async def _connect_admin(parsed: URL) -> asyncpg.Connection:
    return await asyncpg.connect(
        host=parsed.host,
        port=parsed.port,
        user=parsed.username,
        password=parsed.password,
        database=parsed.database,
        timeout=8,
        server_settings={"application_name": "nori_test_db_provisioner"},
    )


async def _inspect_server(connection: asyncpg.Connection) -> tuple[bool, bool, bool]:
    port = await connection.fetchval("SELECT current_setting('port')::integer")
    database = await connection.fetchval("SELECT current_database()")
    if port != POSTGRES_PORT or database != "postgres":
        raise RuntimeError(
            "Connected PostgreSQL identity does not match the required isolated instance."
        )

    role = await connection.fetchrow(
        """
        SELECT r.rolsuper, r.rolcreatedb, r.rolcreaterole
        FROM pg_roles AS r
        WHERE r.rolname = current_user
        """
    )
    if role is None:
        raise RuntimeError("Could not verify the local PostgreSQL role privileges.")
    return role["rolsuper"], role["rolcreatedb"], role["rolcreaterole"]


async def _existing_target_databases(
    connection: asyncpg.Connection,
) -> list[tuple[str, str]]:
    rows = await connection.fetch(
        """
        SELECT d.datname, pg_get_userbyid(d.datdba) AS owner
        FROM pg_database AS d
        WHERE d.datname = ANY($1::text[])
        ORDER BY d.datname
        """,
        list(DATABASES.values()),
    )
    return [(row["datname"], row["owner"]) for row in rows]


def _run_alembic(database_url: str, args: list[str], runner_password: str) -> str:
    env = os.environ.copy()
    env.update(
        {
            "DATABASE_URL": database_url,
            "NETWORK_MODE": "testnet",
            "DEPLOYMENT_ENV": "development",
            "CUSTODIAL_ENABLED": "false",
            "TESTNET_FINANCIAL_EXECUTION_ENABLED": "false",
            "TESTNET_EXECUTION_NETWORKS": "",
            "TRON_DEPOSIT_WORKER_ENABLED": "false",
            "TELEGRAM_BOT_TOKEN": "123456789:LOCAL_TEST_PROVISION_ONLY",
        }
    )
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    output = _redact(
        result.stdout + result.stderr,
        [database_url, runner_password],
    )
    if result.returncode:
        raise RuntimeError(
            f"Alembic {args[0]} failed for an isolated target database:\n{output}"
        )
    return output


def _upgrade_and_verify_revision(
    database_url: str,
    target_revision: str,
    runner_password: str,
) -> None:
    _run_alembic(database_url, ["upgrade", target_revision], runner_password)
    current = _run_alembic(database_url, ["current"], runner_password)
    if target_revision not in current:
        raise RuntimeError(
            f"Alembic current did not report {target_revision} for an isolated test database."
        )


async def _verify_database(
    admin: asyncpg.Connection,
    database: str,
    runner_password: str,
    expected_revision: str,
) -> int:
    owner = await admin.fetchval(
        "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = $1",
        database,
    )
    if owner != RUNNER_ROLE:
        raise RuntimeError(f"Owner verification failed for {database}.")

    connection = await asyncpg.connect(
        host="127.0.0.1",
        port=POSTGRES_PORT,
        user=RUNNER_ROLE,
        password=runner_password,
        database=database,
        timeout=8,
        server_settings={"application_name": "nori_test_db_verifier"},
    )
    try:
        row = await connection.fetchrow(
            """
            SELECT current_database() AS database,
                   current_user AS role,
                   current_setting('port')::integer AS port,
                   (SELECT version_num FROM alembic_version) AS revision,
                   (SELECT oid FROM pg_database WHERE datname = current_database()) AS oid
            """
        )
        if (
            row["database"] != database
            or row["role"] != RUNNER_ROLE
            or row["port"] != POSTGRES_PORT
            or row["revision"] != expected_revision
        ):
            raise RuntimeError(f"Identity or Alembic revision verification failed for {database}.")
        await _verify_runner_owned_objects(connection, database)
        return row["oid"]
    finally:
        await connection.close()


async def _verify_runner_owned_objects(
    connection: asyncpg.Connection,
    database: str,
) -> None:
    foreign_object = await connection.fetchrow(
        """
        WITH public_objects AS (
            SELECT 'relation'::text AS object_type, c.relname AS object_name,
                   c.relowner AS owner_oid
            FROM pg_class AS c
            JOIN pg_namespace AS n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public'
              AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f', 'i', 'I')
            UNION ALL
            SELECT 'routine', p.proname, p.proowner
            FROM pg_proc AS p
            JOIN pg_namespace AS n ON n.oid = p.pronamespace
            WHERE n.nspname = 'public'
            UNION ALL
            SELECT 'type', t.typname, t.typowner
            FROM pg_type AS t
            JOIN pg_namespace AS n ON n.oid = t.typnamespace
            WHERE n.nspname = 'public'
        )
        SELECT format(
            '%s %I owned by %I',
            object_type,
            object_name,
            pg_get_userbyid(owner_oid)
        ) AS description
        FROM public_objects
        WHERE owner_oid <> (SELECT oid FROM pg_roles WHERE rolname = $1)
        ORDER BY object_type, object_name
        LIMIT 1
        """,
        RUNNER_ROLE,
    )
    if foreign_object is not None:
        raise RuntimeError(
            f"Test database object ownership verification failed for {database}: "
            f"{foreign_object['description']}."
        )


async def provision(*, apply: bool) -> None:
    admin_url = local_secret_setting(ADMIN_URL_ENV)
    parsed = parse_admin_url(admin_url)
    if apply and ENV_FILE.exists():
        raise RuntimeError(
            f"Refusing to overwrite existing {ENV_FILE.name}; it may contain local credentials."
        )

    admin = await _connect_admin(parsed)
    runner_password: str | None = None
    created_role = False
    try:
        is_superuser, can_createdb, can_createrole = await _inspect_server(admin)
        existing = await _existing_target_databases(admin)
        if existing:
            names = ", ".join(f"{name} (owner={owner})" for name, owner in existing)
            raise RuntimeError(
                "Target database name(s) already exist; no existing database was changed: "
                f"{names}. Review them manually before retrying."
            )

        role = await admin.fetchrow(
            """
            SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole
            FROM pg_roles WHERE rolname = $1
            """,
            RUNNER_ROLE,
        )
        if role is None:
            if not is_superuser and not can_createrole:
                raise PermissionError(
                    f"PostgreSQL role needs CREATEROLE to create {RUNNER_ROLE}; "
                    "request local DBA provisioning."
                )
            if not is_superuser and not can_createdb:
                raise PermissionError(
                    "PostgreSQL role needs CREATEDB; request local DBA provisioning."
                )
            runner_password = secrets.token_urlsafe(36)
            created_role = True
        else:
            if (
                not role["rolcanlogin"]
                or role["rolsuper"]
                or role["rolcreatedb"]
                or role["rolcreaterole"]
            ):
                raise RuntimeError(
                    f"Existing {RUNNER_ROLE} role has unexpected privileges; it was not changed."
                )
            runner_password = local_secret_setting(RUNNER_PASSWORD_ENV)
            if not runner_password:
                raise ValueError(
                    f"Set {RUNNER_PASSWORD_ENV} locally to use the existing test role."
                )

        if not is_superuser and not can_createdb:
            raise PermissionError(
                "PostgreSQL role needs CREATEDB; request local DBA provisioning."
            )

        if not apply:
            print(
                "Preflight passed: isolated PostgreSQL reachable, target names free, "
                "privileges sufficient."
            )
            print("No role, database, migration, or local file changes were made.")
            return

        assert runner_password is not None
        urls = {
            variable: runner_database_url(database, runner_password)
            for variable, database in DATABASES.items()
        }
        contents = "\n".join(f"{name}={value}" for name, value in urls.items()) + "\n"
        with ENV_FILE.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(contents)
        os.chmod(ENV_FILE, 0o600)

        statements: list[str] = []
        if created_role:
            escaped_password = runner_password.replace("'", "''")
            statements.append(
                f"CREATE ROLE {RUNNER_ROLE} LOGIN PASSWORD '{escaped_password}'"
            )
        for database in DATABASES.values():
            statements.append(
                f"CREATE DATABASE {database} OWNER {RUNNER_ROLE} "
                "TEMPLATE template0 ENCODING 'UTF8'"
            )

        try:
            for statement in statements:
                await admin.execute(statement)
        except Exception as exc:
            raise RuntimeError(
                "PostgreSQL rejected role/database provisioning. No existing database was "
                f"modified; newly created objects, if any, and {ENV_FILE.name} were left "
                "in place for DBA review."
            ) from exc

        for variable in DATABASES:
            url = urls[variable]
            target_revision = DATABASE_REVISIONS.get(variable, TARGET_REVISION)
            _upgrade_and_verify_revision(url, target_revision, runner_password)

        oids = [
            await _verify_database(
                admin,
                database,
                runner_password,
                DATABASE_REVISIONS.get(variable, TARGET_REVISION),
            )
            for variable, database in DATABASES.items()
        ]
        if len(set(oids)) != len(DATABASES):
            raise RuntimeError("PostgreSQL database OIDs are not unique; isolation check failed.")

        print(
            "Provisioning complete: three distinct databases owned by norix_test_runner; "
            "all target-specific migrations reached their verified revisions."
        )
        print(f"Local test URLs written to ignored {ENV_FILE.name}; credentials were not printed.")
    finally:
        await admin.close()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Provision isolated NORI PostgreSQL test databases on loopback port 55433."
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--apply",
        action="store_true",
        help="Create the test role/databases and run migrations. Default is read-only preflight.",
    )
    action.add_argument(
        "--check-config",
        action="store_true",
        help="Check local prerequisite presence and URL guards without connecting.",
    )
    args = parser.parse_args()
    if args.check_config:
        return check_local_configuration()
    try:
        asyncio.run(provision(apply=args.apply))
    except Exception as exc:
        print(f"Provisioning stopped: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
