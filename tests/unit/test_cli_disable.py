import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from tbs import cli


def _forbid_backend_access(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("disabled commands must not access diff or storage backends")

    monkeypatch.setattr(cli, "get_diff", fail)
    monkeypatch.setattr(cli, "_store", fail)
    monkeypatch.setattr(cli, "_resolve_selection", fail)


@pytest.mark.parametrize("json_output", [False, True])
def test_select_disable_bypasses_missing_store_and_invalid_postgres(
    monkeypatch, tmp_path, capsys, json_output
):
    monkeypatch.setenv("TBS_DISABLE", "1")
    monkeypatch.setenv("TBS_PG_DSN", "not-a-valid-dsn")
    _forbid_backend_access(monkeypatch)
    argv = ["select", "--repo", str(tmp_path)]
    if json_output:
        argv.append("--json")

    assert cli.main(argv) == 0

    captured = capsys.readouterr()
    assert not (tmp_path / ".tbs").exists()
    if json_output:
        payload = json.loads(captured.out)
        assert payload["full_run"] is True
        assert payload["tests"] == []
        assert "TBS_DISABLE=1" in " ".join(payload["notes"])
    else:
        assert captured.out == ""
        assert "# FULL RUN" in captured.err
        assert "TBS_DISABLE=1" in captured.err


def test_run_disable_executes_bare_pytest_without_backend_access(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("TBS_DISABLE", "1")
    monkeypatch.setenv("TBS_PG_DSN", "not-a-valid-dsn")
    _forbid_backend_access(monkeypatch)
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 7)

    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    assert cli.main(["run", "--repo", str(tmp_path)]) == 7
    assert calls == [
        (
            [sys.executable, "-m", "pytest"],
            {"cwd": tmp_path.resolve(), "check": False},
        )
    ]
    assert "TBS_DISABLE=1" in capsys.readouterr().err
    assert not (tmp_path / ".tbs").exists()


@pytest.mark.parametrize("disabled", [None, "0"])
@pytest.mark.parametrize("command", ["select", "run"])
def test_unset_or_zero_uses_normal_selection(monkeypatch, tmp_path, disabled, command):
    if disabled is None:
        monkeypatch.delenv("TBS_DISABLE", raising=False)
    else:
        monkeypatch.setenv("TBS_DISABLE", disabled)
    selection = SimpleNamespace(
        full_run=False,
        snapshot_commit=None,
        tests=[],
        canaries=[],
        notes=[],
        reasons={},
    )
    calls = []

    def fake_resolve(args):
        calls.append(args)
        return SimpleNamespace(), selection

    monkeypatch.setattr(cli, "_resolve_selection", fake_resolve)
    run_calls = []
    if command == "run":
        monkeypatch.setattr(
            cli,
            "run_and_record_result",
            lambda *args, **kwargs: (
                run_calls.append((args, kwargs))
                or SimpleNamespace(record=SimpleNamespace(), returncode=0)
            ),
        )
        monkeypatch.setattr(cli, "_persist_run_evidence", lambda *args: None)

    assert cli.main([command, "--repo", str(tmp_path)]) == 0
    assert len(calls) == 1
    if command == "run":
        assert run_calls[0][1]["pytest_args"] is None
        assert run_calls[0][1]["expected_test_ids"] is None


def test_postgres_dsn_fails_fast_before_backend_connection(monkeypatch, tmp_path):
    monkeypatch.delenv("TBS_DISABLE", raising=False)
    monkeypatch.setenv("TBS_PG_DSN", "not-a-valid-dsn")

    with pytest.raises(RuntimeError, match="not CLI-compatible"):
        cli._store(str(tmp_path))
    assert not (tmp_path / ".tbs").exists()
