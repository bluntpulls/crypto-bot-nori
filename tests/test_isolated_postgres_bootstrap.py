import os
import subprocess

import pytest

from scripts.bootstrap_isolated_test_postgres import (
    BootstrapPaths,
    POSTGRES_PORT,
    _start_server,
    check_preconditions,
)


def _paths(tmp_path) -> BootstrapPaths:
    bin_dir = tmp_path / "postgres-bin"
    bin_dir.mkdir()
    for executable in ("initdb.exe", "pg_ctl.exe", "psql.exe"):
        (bin_dir / executable).touch()
    base_dir = tmp_path / "NORI_Test_PostgreSQL17"
    return BootstrapPaths(
        base_dir=base_dir,
        data_dir=base_dir / "data",
        bin_dir=bin_dir,
        admin_config_file=tmp_path / ".env.test.admin.local",
        runner_config_file=tmp_path / ".env.test.local",
    )


@pytest.mark.skipif(os.name != "nt", reason="The isolated cluster bootstrap is Windows-only.")
def test_asyncio_loop_failure_prevents_cluster_creation(tmp_path) -> None:
    paths = _paths(tmp_path)

    with pytest.raises(RuntimeError, match="asyncio loop initialization"):
        check_preconditions(
            paths,
            loop_probe=lambda: False,
            port_probe=lambda: None,
        )

    assert not paths.base_dir.exists()
    assert not paths.admin_config_file.exists()
    assert not paths.runner_config_file.exists()


@pytest.mark.skipif(os.name != "nt", reason="The isolated cluster bootstrap is Windows-only.")
def test_existing_target_is_never_overwritten(tmp_path) -> None:
    paths = _paths(tmp_path)
    paths.base_dir.mkdir()
    marker = paths.base_dir / "keep.txt"
    marker.write_text("existing", encoding="utf-8")

    with pytest.raises(RuntimeError, match="refusing to overwrite"):
        check_preconditions(
            paths,
            loop_probe=lambda: pytest.fail("must reject existing target first"),
            port_probe=lambda: pytest.fail("must reject existing target first"),
        )

    assert marker.read_text(encoding="utf-8") == "existing"


@pytest.mark.skipif(os.name != "nt", reason="The isolated cluster bootstrap is Windows-only.")
def test_server_start_does_not_capture_persistent_child_pipes(
    tmp_path,
    monkeypatch,
) -> None:
    paths = _paths(tmp_path)
    calls = {}

    def fake_run(command, **kwargs):
        calls["command"] = command
        calls.update(kwargs)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("scripts.bootstrap_isolated_test_postgres.subprocess.run", fake_run)

    _start_server(paths, tmp_path / "postgresql.log")

    assert calls["stdout"] is subprocess.DEVNULL
    assert calls["stderr"] is subprocess.DEVNULL
    assert "-w" not in calls["command"]
    options = " ".join(calls["command"])
    assert "127.0.0.1" in options
    assert str(POSTGRES_PORT) in options
