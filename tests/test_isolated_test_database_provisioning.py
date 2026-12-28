import os
import sys

import pytest

import scripts.provision_isolated_test_databases as provisioner
from scripts.provision_isolated_test_databases import (
    ADMIN_CONFIG_FILE,
    DATABASE_REVISIONS,
    DATABASES,
    ENV_FILE,
    POSTGRES_PORT,
    local_secret_setting,
    parse_admin_url,
    parse_runner_database_url,
    runner_database_url,
)


def test_provisioning_targets_are_the_three_requested_databases() -> None:
    assert tuple(DATABASES.values()) == (
        "stage23_test_nori_r2",
        "stage22_test",
        "stage33_test_nori_r2",
    )
    assert DATABASE_REVISIONS == {
        "STAGE23_TEST_DATABASE_URL": "0080_ledger_status_nonce_lock",
        "STAGE22_TEST_DATABASE_URL": "0080_ledger_status_nonce_lock",
        "STAGE_3_3_TEST_DATABASE_URL": "0080_ledger_status_nonce_lock",
    }


@pytest.mark.parametrize(
    "url",
    [
        None,
        "postgresql://admin:secret@remote.example:55433/postgres",
        "postgresql://admin:secret@127.0.0.1:5432/postgres",
        "postgresql://admin:secret@127.0.0.1:55433/wallet_bot",
        "postgresql://norix_app:secret@127.0.0.1:55433/postgres",
        "postgresql://admin:secret@127.0.0.1:55433/stage23_test_nori_stage22",
        "postgresql://admin:secret@127.0.0.1:55433/postgres?sslmode=require",
    ],
)
def test_admin_url_rejects_non_isolated_targets(url: str | None) -> None:
    with pytest.raises(ValueError):
        parse_admin_url(url)


@pytest.mark.parametrize(
    ("url", "expected_database"),
    [
        (
            "postgresql+asyncpg://norix_test_runner:local@127.0.0.1:55433/"
            "stage23_test_nori_stage22",
            "stage23_test_nori_r2",
        ),
        (
            "postgresql+asyncpg://norix_test_runner:local@127.0.0.1:5432/"
            "stage22_test",
            "stage22_test",
        ),
        (
            "postgresql+asyncpg://other_role:local@127.0.0.1:55433/"
            "stage33_test_nori_r2",
            "stage33_test_nori_r2",
        ),
        (
            "postgresql+asyncpg://norix_test_runner:local@127.0.0.1:55433/"
            "wallet_bot",
            "stage22_test",
        ),
    ],
)
def test_runner_url_rejects_wrong_database_identity(
    url: str,
    expected_database: str,
) -> None:
    with pytest.raises(ValueError):
        parse_runner_database_url(url, expected_database)


def test_runner_url_encodes_password_and_passes_isolation_guard() -> None:
    url = runner_database_url("stage22_test", "local secret/@")
    parsed = parse_runner_database_url(url, "stage22_test")
    assert parsed.username == "norix_test_runner"
    assert parsed.password == "local secret/@"
    assert parsed.port == POSTGRES_PORT


def test_runner_url_accepts_an_explicit_port_for_a_disposable_cluster() -> None:
    url = (
        "postgresql+asyncpg://norix_test_runner:local@127.0.0.1:57068/"
        "stage22_test"
    )
    parsed = parse_runner_database_url(
        url,
        "stage22_test",
        expected_port=57068,
    )
    assert parsed.port == 57068
    with pytest.raises(ValueError):
        parse_runner_database_url(
            url,
            "stage22_test",
            expected_port=POSTGRES_PORT,
        )


def test_admin_url_accepts_only_loopback_postgres_instance() -> None:
    parsed = parse_admin_url(
        f"postgresql://local_admin:local@localhost:{POSTGRES_PORT}/postgres"
    )
    assert parsed.database == "postgres"
    assert parsed.port == POSTGRES_PORT


def test_configured_postgres_port_reads_local_override_and_rejects_unsafe_ports(
    tmp_path,
    monkeypatch,
) -> None:
    config = tmp_path / ENV_FILE.name
    config.write_text("NORIX_TEST_DATABASE_PORT=55434\n", encoding="utf-8")
    monkeypatch.setattr(provisioner, "ENV_FILE", config)
    monkeypatch.delenv(provisioner.POSTGRES_PORT_ENV, raising=False)

    assert provisioner._configured_postgres_port() == 55434

    monkeypatch.setenv(provisioner.POSTGRES_PORT_ENV, "55432")
    with pytest.raises(ValueError, match="55433 or 55434"):
        provisioner._configured_postgres_port()


def test_local_admin_secrets_can_be_read_without_printing_or_environment_mutation(
    tmp_path,
    monkeypatch,
) -> None:
    config = tmp_path / ADMIN_CONFIG_FILE.name
    config.write_text(
        "NORIX_TEST_ADMIN_DATABASE_URL=postgresql://local:secret@127.0.0.1:55433/postgres\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "scripts.provision_isolated_test_databases.ADMIN_CONFIG_FILE",
        config,
    )
    monkeypatch.delenv("NORIX_TEST_ADMIN_DATABASE_URL", raising=False)

    assert local_secret_setting("NORIX_TEST_ADMIN_DATABASE_URL") == (
        "postgresql://local:secret@127.0.0.1:55433/postgres"
    )
    assert os.environ.get("NORIX_TEST_ADMIN_DATABASE_URL") is None


def test_check_config_reports_prerequisite_presence_without_exposing_values(
    tmp_path,
    monkeypatch,
    capsys,
) -> None:
    admin_url = (
        f"postgresql://local_admin:admin-secret@127.0.0.1:{POSTGRES_PORT}/postgres"
    )
    runner_password = "runner-password-secret"
    test_urls = {
        variable: runner_database_url(database, "test-url-secret")
        for variable, database in DATABASES.items()
    }
    test_config = tmp_path / ENV_FILE.name
    test_config.write_text(
        "".join(f"{name}={value}\n" for name, value in test_urls.items()),
        encoding="utf-8",
    )
    monkeypatch.setattr(provisioner, "ADMIN_CONFIG_FILE", tmp_path / ADMIN_CONFIG_FILE.name)
    monkeypatch.setattr(provisioner, "ENV_FILE", test_config)
    monkeypatch.setenv(provisioner.ADMIN_URL_ENV, admin_url)
    monkeypatch.setenv(provisioner.RUNNER_PASSWORD_ENV, runner_password)
    for variable in DATABASES:
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setattr(sys, "argv", ["provisioner", "--check-config"])
    monkeypatch.setattr(
        provisioner.asyncio,
        "run",
        lambda *_args, **_kwargs: pytest.fail("diagnostic must not initialize asyncio"),
    )

    assert provisioner.main() == 1
    output = capsys.readouterr().out
    assert f"{provisioner.ADMIN_URL_ENV}: configured" in output
    assert f"{provisioner.RUNNER_PASSWORD_ENV}: configured (value hidden)" in output
    assert "valid in .env.test.local, but not loaded into this process" in output
    assert "No PostgreSQL connection" in output
    assert admin_url not in output
    assert runner_password not in output
    assert "test-url-secret" not in output


def test_check_config_accepts_guarded_process_urls_without_connecting(
    tmp_path,
    monkeypatch,
    capsys,
) -> None:
    monkeypatch.setattr(provisioner, "ADMIN_CONFIG_FILE", tmp_path / ADMIN_CONFIG_FILE.name)
    monkeypatch.setattr(provisioner, "ENV_FILE", tmp_path / ENV_FILE.name)
    monkeypatch.setenv(
        provisioner.ADMIN_URL_ENV,
        f"postgresql://local_admin:admin-secret@localhost:{POSTGRES_PORT}/postgres",
    )
    monkeypatch.delenv(provisioner.RUNNER_PASSWORD_ENV, raising=False)
    for variable, database in DATABASES.items():
        monkeypatch.setenv(variable, runner_database_url(database, "test-url-secret"))

    assert provisioner.check_local_configuration() == 0
    output = capsys.readouterr().out
    assert "Local configuration checks passed" in output
    assert "PostgreSQL reachability was not tested" in output
    assert "admin-secret" not in output
    assert "test-url-secret" not in output
