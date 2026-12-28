from __future__ import annotations

import asyncio
import os

import asyncpg
from sqlalchemy.engine import make_url


async def main() -> None:
    database_url = os.environ.get("DATABASE_URL", "")
    password = os.environ.get("NORIX_APP_DATABASE_PASSWORD", "")
    if not database_url or not password:
        raise RuntimeError("Application database role bootstrap configuration is missing")

    url = make_url(database_url)
    if url.host not in {"postgres", "127.0.0.1", "localhost"}:
        raise RuntimeError("Refusing to grant privileges outside the isolated Docker database")

    connection = await asyncpg.connect(
        host=url.host,
        port=url.port or 5432,
        user=url.username,
        password=url.password,
        database=url.database,
        timeout=10,
    )
    try:
        exists = await connection.fetchval(
            "SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname='norix_app')"
        )
        if not exists:
            statement = await connection.fetchval(
                "SELECT format('CREATE ROLE %I LOGIN PASSWORD %L NOSUPERUSER "
                "NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS', "
                "$1::text, $2::text)",
                "norix_app",
                password,
            )
            await connection.execute(statement)
        else:
            await connection.execute(
                "ALTER ROLE norix_app NOSUPERUSER NOCREATEDB NOCREATEROLE "
                "NOREPLICATION NOBYPASSRLS"
            )
            statement = await connection.fetchval(
                "SELECT format('ALTER ROLE %I PASSWORD %L', $1::text, $2::text)",
                "norix_app",
                password,
            )
            await connection.execute(statement)

        await connection.execute("GRANT USAGE ON SCHEMA public TO norix_app")
        await connection.execute(
            "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO norix_app"
        )
        await connection.execute(
            "GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO norix_app"
        )
        await connection.execute(
            "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
            "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO norix_app"
        )
        await connection.execute(
            "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
            "GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO norix_app"
        )
    finally:
        await connection.close()


if __name__ == "__main__":
    asyncio.run(main())
