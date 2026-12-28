from __future__ import annotations

from pathlib import Path

import pytest

import scripts.provision_isolated_test_databases as base
import scripts.provision_missing_test_databases as provisioner


def _local_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    project = tmp_path / "repo"
    project.mkdir()
    (project / ".gitignore").write_text(".env.*\n", encoding="utf-8")
    config = project / ".env.test.local"
    password = "runner-only-test-secret"
    config.write_text(
        "STAGE22_TEST_DATABASE_URL="
        + base.runner_database_url("stage22_test", password)
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(base, "PROJECT_ROOT", project)
    monkeypatch.setattr(base, "ENV_FILE", config)
    monkeypatch.setattr(base, "ADMIN_CONFIG_FILE", project / ".env.test.admin.local")
    monkeypatch.setenv(
        base.ADMIN_URL_ENV,
        "postgresql://local_admin:admin-only-test-secret"
        f"@127.0.0.1:{base.POSTGRES_PORT}/postgres",
    )
    monkeypatch.setenv(base.RUNNER_PASSWORD_ENV, password)
    return config, password


def test_targets_are_separate_and_use_fixture_required_revisions() -> None:
    assert tuple(target.variable for target in provisioner.TARGETS) == (
        "STAGE_2_5_LEDGER_TEST_DATABASE_URL",
        "STAGE_2_8_FEE_TEST_DATABASE_URL",
        "STAGE_3_5_2_TEST_DATABASE_URL",
        "STAGE21_TEST_DATABASE_URL",
        "OPS_TEST_DATABASE_URL",
    )
    assert tuple(target.database for target in provisioner.TARGETS) == (
        "stage25_ledger_test",
        "stage28_fee_test",
        "stage352_test_nori_r2",
        "stage21_test_nori_r2",
        "operations_test_nori_r2",
    )
    assert tuple(target.revision for target in provisioner.TARGETS) == (
        provisioner.LATEST_REVISION,
        provisioner.LATEST_REVISION,
        provisioner.WITHDRAWAL_TEST_REVISION,
        provisioner.LATEST_REVISION,
        provisioner.OPERATIONS_TEST_REVISION,
    )
    assert tuple(target.upgrade_from for target in provisioner.TARGETS) == (
        provisioner.BASELINE_REVISION,
        provisioner.BASELINE_REVISION,
        provisioner.LEGACY_WITHDRAWAL_REVISION,
        provisioner.BASELINE_REVISION,
        provisioner.BASELINE_REVISION,
    )
    assert (
        provisioner.TARGETS[2].upgrade_from
        == provisioner.LEGACY_WITHDRAWAL_REVISION
    )


@pytest.mark.asyncio
async def test_existing_stage352_database_accepts_only_guarded_legacy_marker() -> None:
    target = provisioner.TARGETS[2]

    class Connection:
        def __init__(self, owner: str, marker: str) -> None:
            self.owner = owner
            self.marker = marker

        async def fetchrow(self, _query: str, *_args: object) -> dict[str, str]:
            return {"owner": self.owner, "marker": self.marker}

    marker = provisioner._database_marker(
        target,
        provisioner.LEGACY_WITHDRAWAL_REVISION,
    )
    assert await provisioner._validate_existing_target(
        Connection(base.RUNNER_ROLE, marker), target
    ) == marker

    with pytest.raises(RuntimeError, match="isolation marker"):
        await provisioner._validate_existing_target(
            Connection(base.RUNNER_ROLE, "unmanaged-database"), target
        )
    with pytest.raises(RuntimeError, match="isolation marker"):
        await provisioner._validate_existing_target(
            Connection("another_role", marker), target
        )


def test_database_identifier_is_limited_to_safe_fixed_names() -> None:
    assert provisioner._quoted_identifier("stage25_ledger_test") == (
        '"stage25_ledger_test"'
    )
    with pytest.raises(ValueError, match="allowlist format"):
        provisioner._quoted_identifier('stage25"; DROP DATABASE postgres;--')


def test_local_configuration_check_uses_ignored_test_file_without_connecting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, password = _local_config(tmp_path, monkeypatch)

    assert provisioner.check_config((provisioner.TARGETS[0],)) == 0

    output = capsys.readouterr().out
    assert "Configuration valid" in output
    assert "No PostgreSQL connection" in output
    assert password not in output
    assert "admin-only-test-secret" not in output
    assert config.read_text(encoding="utf-8").count("STAGE_2_5_LEDGER_TEST_DATABASE_URL") == 0


def test_local_configuration_rejects_runner_password_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _local_config(tmp_path, monkeypatch)
    monkeypatch.setenv(base.RUNNER_PASSWORD_ENV, "different-runner-secret")

    with pytest.raises(ValueError, match="does not match"):
        provisioner._validate_local_configuration((provisioner.TARGETS[0],))


def test_append_urls_preserves_existing_settings_and_adds_target_urls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, password = _local_config(tmp_path, monkeypatch)
    target = provisioner.TARGETS[0]

    provisioner._append_urls((target,), password)

    parsed = base.parse_runner_database_url(
        base._setting_from_file(config, target.variable),
        target.database,
    )
    assert parsed.password == password
    assert "STAGE22_TEST_DATABASE_URL=" in config.read_text(encoding="utf-8")


def test_append_urls_refuses_conflicting_existing_target_without_overwrite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, password = _local_config(tmp_path, monkeypatch)
    target = provisioner.TARGETS[0]
    original = config.read_text(encoding="utf-8")
    config.write_text(
        original
        + f"{target.variable}="
        + base.runner_database_url(target.database, "different-secret")
        + "\n",
        encoding="utf-8",
    )
    before = config.read_text(encoding="utf-8")

    with pytest.raises(ValueError, match="different runner credential"):
        provisioner._append_urls((target,), password)

    assert config.read_text(encoding="utf-8") == before


@pytest.mark.asyncio
async def test_server_guard_requires_exact_cluster_directory_and_restricted_runner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))

    class Connection:
        async def fetchrow(self, query: str, *_args: object) -> dict[str, object]:
            if "current_database()" in query:
                return {
                    "database": "postgres",
                    "port": base.POSTGRES_PORT,
                    "data_directory": str(
                        tmp_path / "NORI_Test_PostgreSQL17" / "data"
                    ),
                }
            if "rolname = current_user" in query:
                return {
                    "rolsuper": True,
                    "rolcreatedb": True,
                    "rolcreaterole": True,
                }
            return {
                "rolcanlogin": True,
                "rolsuper": False,
                "rolcreatedb": False,
                "rolcreaterole": False,
                "rolreplication": False,
                "rolbypassrls": False,
            }

    await provisioner._validate_server(Connection())


@pytest.mark.asyncio
async def test_server_guard_rejects_stage13_directory_before_provisioning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))

    class Connection:
        async def fetchrow(self, query: str, *_args: object) -> dict[str, object]:
            if "current_database()" in query:
                return {
                    "database": "postgres",
                    "port": base.POSTGRES_PORT,
                    "data_directory": str(tmp_path / "Stage13Verification" / "data"),
                }
            return {
                "rolsuper": False,
                "rolcreatedb": True,
                "rolcreaterole": False,
                "rolcanlogin": True,
                "rolreplication": False,
                "rolbypassrls": False,
            }

    with pytest.raises(RuntimeError, match="isolated test cluster"):
        await provisioner._validate_server(Connection())


@pytest.mark.asyncio
async def test_database_verifier_rejects_objects_owned_outside_test_runner() -> None:
    class Connection:
        async def fetchrow(self, _query: str, role: str) -> dict[str, str]:
            assert role == base.RUNNER_ROLE
            return {
                "description": (
                    "relation solana_withdrawal_audit_events owned by nori_ci_admin"
                )
            }

    with pytest.raises(
        RuntimeError,
        match="stage25_ledger_test: relation solana_withdrawal_audit_events",
    ):
        await base._verify_runner_owned_objects(
            Connection(),
            "stage25_ledger_test",
        )
