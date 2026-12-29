import json
from types import SimpleNamespace

import pytest

from tbs import cli
from tbs.recorder.runner import (
    SCHEMA_VERSION,
    PytestRunError,
    TestTrace,
    TraceRecord,
)


def _selection(tests=None, canaries=None, full_run=False):
    tests = tests or []
    return SimpleNamespace(
        full_run=full_run,
        snapshot_commit="snapshot",
        tests=tests,
        canaries=canaries or [],
        notes=[],
        reasons={},
    )


def _record(outcome="passed"):
    tests = {
        tid: TestTrace(test_id=tid, outcome=outcome, duration_ms=3)
        for tid in ("tests/test_a.py::test_a", "tests/test_b.py::test_b")
    }
    return TraceRecord(
        schema_version=SCHEMA_VERSION,
        commit="commit",
        recorded_at=1.0,
        env_fingerprint="env",
        duration_ms_total=3,
        tests=tests,
        run_id="run",
    )


def test_empty_selection_runs_full_suite_and_preserves_empty_suite_status(monkeypatch, tmp_path):
    monkeypatch.setattr(
        cli,
        "_resolve_selection",
        lambda args: (SimpleNamespace(head="WORKTREE"), _selection()),
    )
    calls = []

    def empty_run(*args, **kwargs):
        calls.append(kwargs)
        raise PytestRunError(5, "no tests ran\n", "")

    monkeypatch.setattr(cli, "run_and_record_result", empty_run)
    monkeypatch.setattr(
        cli,
        "_persist_run_evidence",
        lambda *args: pytest.fail("empty suite must not persist outcomes"),
    )

    assert cli.main(["run", "--repo", str(tmp_path)]) == 5
    assert calls[0]["pytest_args"] is None
    assert calls[0]["expected_test_ids"] is None


@pytest.mark.parametrize("command", ["select", "run"])
def test_operational_selection_failure_fails_open(monkeypatch, tmp_path, capsys, command):
    def fail(args):
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(cli, "_resolve_selection", fail)
    calls = []
    if command == "run":
        monkeypatch.setattr(
            cli,
            "run_and_record_result",
            lambda *args, **kwargs: (
                calls.append(kwargs) or SimpleNamespace(record=_record(), returncode=0)
            ),
        )
        monkeypatch.setattr(cli, "_persist_run_evidence", lambda *args: None)
        argv = ["run", "--repo", str(tmp_path)]
    else:
        argv = ["select", "--repo", str(tmp_path), "--json"]

    assert cli.main(argv) == 0
    captured = capsys.readouterr()
    assert "store unavailable" in captured.err
    if command == "run":
        assert calls[0]["pytest_args"] is None
        assert calls[0]["expected_test_ids"] is None
    else:
        payload = json.loads(captured.out)
        assert payload["full_run"] is True
        assert payload["tests"] == []
        assert "store unavailable" in " ".join(payload["notes"])


def test_selection_failure_does_not_swallow_keyboard_interrupt(monkeypatch, tmp_path):
    def fail(args):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_resolve_selection", fail)
    with pytest.raises(KeyboardInterrupt):
        cli.main(["select", "--repo", str(tmp_path)])


def test_select_never_logs_unexecuted_canaries(monkeypatch, tmp_path):
    closed = []

    class Store:
        def recent_canaries(self):
            return set()

        def log_canaries(self, *args):
            raise AssertionError("selection must not log canaries")

        def close(self):
            closed.append(True)

    monkeypatch.setattr(cli, "_store", lambda repo: Store())
    monkeypatch.setattr(
        cli,
        "get_diff",
        lambda **kwargs: SimpleNamespace(base="base", head="WORKTREE"),
    )
    monkeypatch.setattr(
        cli,
        "run_select",
        lambda *args, **kwargs: _selection(
            ["tests/test_a.py::test_a"], ["tests/test_b.py::test_b"]
        ),
    )

    assert cli.main(["select", "--repo", str(tmp_path)]) == 0
    assert closed == [True]


def test_run_persists_real_outcomes_and_only_executed_canaries(monkeypatch, tmp_path):
    selected = ["tests/test_a.py::test_a", "tests/test_b.py::test_b"]
    selection = _selection(selected, ["tests/test_b.py::test_b"])
    diff = SimpleNamespace(head="WORKTREE")
    monkeypatch.setattr(cli, "_resolve_selection", lambda args: (diff, selection))
    record = _record(outcome="failed")
    run_calls = []
    monkeypatch.setattr(
        cli,
        "run_and_record_result",
        lambda *args, **kwargs: (
            run_calls.append(kwargs) or SimpleNamespace(record=record, returncode=1)
        ),
    )

    class Store:
        def __init__(self):
            self.outcomes = []
            self.canaries = []
            self.closed = False

        def put_outcomes(self, commit, outcomes):
            self.outcomes.append((commit, outcomes))

        def log_canaries(self, commit, test_ids):
            self.canaries.append((commit, test_ids))

        def close(self):
            self.closed = True

    store = Store()
    monkeypatch.setattr(cli, "_store", lambda repo: store)

    assert cli.main(["run", "--repo", str(tmp_path)]) == 1
    assert run_calls[0]["pytest_args"] == selected
    assert run_calls[0]["expected_test_ids"] == selected
    assert store.outcomes == [
        (
            "commit",
            {
                "tests/test_a.py::test_a": ("failed", 3),
                "tests/test_b.py::test_b": ("failed", 3),
            },
        )
    ]
    assert store.canaries == [("WORKTREE", ["tests/test_b.py::test_b"])]
    assert store.closed


def test_evidence_write_failure_does_not_mask_pytest_status(monkeypatch, tmp_path, capsys):
    selection = _selection(["tests/test_a.py::test_a"], full_run=False)
    monkeypatch.setattr(
        cli,
        "_resolve_selection",
        lambda args: (SimpleNamespace(head="WORKTREE"), selection),
    )
    monkeypatch.setattr(
        cli,
        "run_and_record_result",
        lambda *args, **kwargs: SimpleNamespace(record=_record(), returncode=1),
    )
    monkeypatch.setattr(cli, "_store", lambda repo: (_ for _ in ()).throw(OSError("disk full")))

    assert cli.main(["run", "--repo", str(tmp_path)]) == 1
    assert "could not persist run evidence" in capsys.readouterr().err
