import shlex
import subprocess
import sys
from types import SimpleNamespace

import pytest

from tbs import cli
from tbs.recorder.runner import env_fingerprint
from tbs.select import engine


def _write_interpreter(path, payload):
    helper = path.with_suffix(".py")
    helper.write_text(f"import json\nprint(json.dumps({payload!r}))\n")
    path.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(helper))} "$@"\n'
    )
    path.chmod(0o755)


def test_env_fingerprint_uses_actual_target_interpreter(tmp_path):
    target = tmp_path / "target-python"
    _write_interpreter(
        target,
        {
            "implementation": "TargetPython",
            "version": "9.8.7",
            "build": ["target-build", "today"],
            "os": "target-os",
            "system": "TargetOS",
            "machine": "target-machine",
            "distributions": [["target-dist", "1.2.3"]],
        },
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "requirements.txt").write_text("example==1.0\n")

    fingerprint = env_fingerprint(str(repo), python=str(target))

    assert fingerprint.startswith("py9.8.7+")
    assert fingerprint == env_fingerprint(str(repo), python=str(target))


def _selection_store(snapshot, monkeypatch):
    monkeypatch.setattr(engine, "_snapshot_has_base_tree", lambda *args: True)
    return SimpleNamespace(
        nearest_snapshot=lambda *args, **kwargs: snapshot,
        nearest_snapshot_meta=lambda *args, **kwargs: (
            snapshot.commit,
            snapshot.env_fingerprint,
        ),
    )


@pytest.mark.parametrize("lazy", [False, True])
def test_selection_target_fingerprint_mismatch_full_runs(tmp_path, monkeypatch, lazy):
    snapshot = SimpleNamespace(commit="snapshot", env_fingerprint="recorded")
    store = _selection_store(snapshot, monkeypatch)
    seen = []

    def fake_fingerprint(repo, python=None):
        seen.append((repo, python))
        return "current"

    monkeypatch.setattr(engine, "env_fingerprint", fake_fingerprint)
    diff = SimpleNamespace(base="base")

    selection = engine.select(diff, store, str(tmp_path), lazy=lazy, python="/target/python")

    assert selection.full_run
    assert "env fingerprint changed" in " ".join(selection.notes)
    assert seen == [(str(tmp_path), "/target/python")]


@pytest.mark.parametrize("lazy", [False, True])
def test_selection_probe_failure_full_runs(tmp_path, monkeypatch, lazy):
    snapshot = SimpleNamespace(commit="snapshot", env_fingerprint="recorded")
    store = _selection_store(snapshot, monkeypatch)

    def fail_probe(repo, python=None):
        raise RuntimeError("target interpreter unavailable")

    monkeypatch.setattr(engine, "env_fingerprint", fail_probe)

    selection = engine.select(
        SimpleNamespace(base="base"),
        store,
        str(tmp_path),
        lazy=lazy,
        python="/missing/python",
    )

    assert selection.full_run
    assert selection.tests == []
    assert "env fingerprint probe failed" in " ".join(selection.notes)
    assert selection.snapshot_commit == "snapshot"


@pytest.mark.parametrize("command", ["select", "run"])
def test_select_and_run_thread_target_python(tmp_path, monkeypatch, command):
    target = str(tmp_path / "target-python")
    selection = SimpleNamespace(
        full_run=True,
        snapshot_commit="snapshot",
        tests=[],
        canaries=[],
        notes=[],
        reasons={},
    )
    store = SimpleNamespace(
        recent_canaries=lambda: set(),
        log_canaries=lambda *args: None,
        close=lambda: None,
    )
    seen = {}
    calls = []

    monkeypatch.setattr(cli, "_store", lambda repo: store)
    monkeypatch.setattr(
        cli, "get_diff", lambda **kwargs: SimpleNamespace(base="base", head="WORKTREE")
    )

    def fake_select(diff, selected_store, **kwargs):
        seen.update(kwargs)
        return selection

    monkeypatch.setattr(cli, "run_select", fake_select)
    if command == "run":
        monkeypatch.setattr(
            cli,
            "run_and_record_result",
            lambda *args, **kwargs: (
                calls.append((args, kwargs))
                or SimpleNamespace(record=SimpleNamespace(), returncode=0)
            ),
        )
        monkeypatch.setattr(cli, "_persist_run_evidence", lambda *args: None)
    else:
        monkeypatch.setattr(
            cli.subprocess,
            "run",
            lambda cmd, **kwargs: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0),
        )

    assert cli.main([command, "--repo", str(tmp_path), "--python", target]) == 0
    assert seen["python"] == target
    if command == "run":
        assert calls[0][1]["python"] == target


def test_disabled_run_uses_target_python(tmp_path, monkeypatch):
    target = str(tmp_path / "target-python")
    calls = []
    monkeypatch.setenv("TBS_DISABLE", "1")

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    assert cli.main(["run", "--repo", str(tmp_path), "--python", target]) == 0
    assert calls == [[target, "-m", "pytest"]]
