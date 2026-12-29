"""Recording completeness and clean-publication command safety."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from tbs import cli
from tbs.recorder import runner
from tbs.recorder.runner import TestTrace, TraceRecord


def _trace(test_id: str) -> TestTrace:
    return TestTrace(test_id=test_id, outcome="passed", duration_ms=1)


def _stub_record_run(monkeypatch, tmp_path, received, collected, returncode=0):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, returncode, stdout="", stderr="")

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    monkeypatch.setattr(
        runner, "collect_test_ids", lambda repo, python=None, paths=None: list(collected)
    )
    monkeypatch.setattr(
        runner, "_load_report", lambda path: {test_id: _trace(test_id) for test_id in received}
    )
    monkeypatch.setattr(runner, "_attach_symbols", lambda tests, repo: None)
    monkeypatch.setattr(runner, "head_commit", lambda repo: "c1")
    monkeypatch.setattr(runner, "env_fingerprint", lambda repo, python=None: "fp")
    return calls


@pytest.mark.parametrize(
    "pytest_args",
    [
        ["--maxfail", "1"],
        ["--maxfail=1"],
        ["-x"],
        ["-k", "subtotal"],
        ["tests/test_cart.py"],
        ["tests/test_cart.py::test_subtotal"],
    ],
)
def test_partial_full_record_is_rejected_for_any_pytest_filter(monkeypatch, tmp_path, pytest_args):
    selected = "tests/test_cart.py::test_subtotal"
    other = "tests/test_auth.py::test_login"
    calls = _stub_record_run(monkeypatch, tmp_path, [selected], [selected, other], returncode=1)

    with pytest.raises(RuntimeError, match="1 missing.*snapshot rejected"):
        runner.run_and_record(str(tmp_path), python="python", pytest_args=pytest_args)

    assert calls[0][-len(pytest_args) :] == pytest_args


def test_explicit_expected_universe_allows_delta_or_shard_subset(monkeypatch, tmp_path):
    selected = "tests/test_cart.py::test_subtotal"
    _stub_record_run(monkeypatch, tmp_path, [selected], ["collection-must-not-be-used"])
    monkeypatch.setattr(
        runner,
        "collect_test_ids",
        lambda *args, **kwargs: pytest.fail("subset unexpectedly collected the full suite"),
    )

    record = runner.run_and_record(
        str(tmp_path),
        python="python",
        pytest_args=[selected],
        expected_test_ids=[selected],
    )

    assert set(record.tests) == {selected}


def test_explicit_expected_universe_rejects_unexpected_traces(monkeypatch, tmp_path):
    selected = "tests/test_cart.py::test_subtotal"
    other = "tests/test_auth.py::test_login"
    _stub_record_run(monkeypatch, tmp_path, [selected, other], [selected])

    with pytest.raises(RuntimeError, match="1 unexpected.*snapshot rejected"):
        runner.run_and_record(str(tmp_path), python="python", expected_test_ids=[selected])


def test_xdist_still_reconciles_the_full_collection(monkeypatch, tmp_path):
    test_ids = ["tests/test_a.py::test_a", "tests/test_b.py::test_b"]
    _stub_record_run(monkeypatch, tmp_path, test_ids, test_ids)

    record = runner.run_and_record(str(tmp_path), python="python", pytest_args=["-n", "2"])

    assert set(record.tests) == set(test_ids)


def test_xdist_missing_trace_is_rejected(monkeypatch, tmp_path):
    test_ids = ["tests/test_a.py::test_a", "tests/test_b.py::test_b"]
    _stub_record_run(monkeypatch, tmp_path, test_ids[:1], test_ids)

    with pytest.raises(RuntimeError, match="1 missing.*snapshot rejected"):
        runner.run_and_record(str(tmp_path), python="python", pytest_args=["-n", "2"])


def test_partial_stream_is_rejected_before_ingestion(monkeypatch, tmp_path):
    selected = "tests/test_cart.py::test_subtotal"
    other = "tests/test_auth.py::test_login"
    monkeypatch.setattr(
        runner.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
    )
    monkeypatch.setattr(runner, "collect_test_ids", lambda repo, python=None: [selected, other])
    monkeypatch.setattr(
        runner,
        "iter_chunk_records",
        lambda run_dir: iter([(selected, {"outcome": "passed", "duration_s": 0.001})]),
    )

    class Store:
        def ingest_stream(self, *args):
            pytest.fail("partial stream reached ingestion")

    with pytest.raises(RuntimeError, match="incomplete stream.*1 missing"):
        runner.run_and_stream(
            str(tmp_path), Store(), python="python", pytest_args=["-k", "subtotal"]
        )


@pytest.mark.parametrize("mode_args", [[], ["--stream"], ["--delta"], ["--shard", "1/2"]])
def test_every_publication_mode_rejects_dirty_worktree_before_store(
    monkeypatch, tmp_path, mode_args
):
    status_calls = []

    def fake_status(cmd, **kwargs):
        status_calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=" M app.py\n?? untracked.py\n", stderr="")

    monkeypatch.setattr(cli.subprocess, "run", fake_status)
    monkeypatch.setattr(
        cli, "_store", lambda repo: pytest.fail("dirty recording opened or used a store")
    )

    with pytest.raises(RuntimeError, match="clean worktree.*non-ignored untracked"):
        cli.main(["record", "--repo", str(tmp_path), *mode_args])

    assert status_calls == [
        ["git", "-C", str(tmp_path), "status", "--porcelain=v1", "--untracked-files=normal"]
    ]


def test_cleanliness_check_excludes_ignored_files_but_rejects_untracked(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".git" / "info" / "exclude").write_text("ignored.txt\n")
    (tmp_path / "ignored.txt").write_text("ignored\n")

    cli._require_clean_worktree(str(tmp_path))

    (tmp_path / "visible.txt").write_text("not ignored\n")
    with pytest.raises(RuntimeError, match=r"(?s)non-ignored untracked.*\?\? visible.txt"):
        cli._require_clean_worktree(str(tmp_path))


def test_cleanliness_check_rejects_tracked_staged_changes(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "tracked.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "tracked.py"], check=True)

    with pytest.raises(RuntimeError, match="dirty tracked"):
        cli._require_clean_worktree(str(tmp_path))


def test_audit_worktree_is_allowed_and_never_publishes_snapshot(monkeypatch, tmp_path):
    monkeypatch.setattr(
        cli,
        "_require_clean_worktree",
        lambda repo: pytest.fail("audit must allow a WORKTREE with local edits"),
    )
    record = TraceRecord(
        schema_version=2,
        commit="head",
        recorded_at=1.0,
        env_fingerprint="fp",
        duration_ms_total=1,
        tests={},
        run_id="audit-run",
    )
    monkeypatch.setattr(cli, "run_and_record", lambda *args, **kwargs: record)
    diff = SimpleNamespace(base="base", head="WORKTREE")
    selection = SimpleNamespace(
        full_run=True, tests=[], snapshot_commit=None, canaries=[], notes=[]
    )
    monkeypatch.setattr(cli, "_resolve_selection", lambda args: (diff, selection))
    monkeypatch.setattr(cli, "capture_worktree_patch", lambda repo, base: "patch")
    finalized = []
    created = []

    class AuditStore:
        def create_audit(self, *args, **kwargs):
            created.append(kwargs)
            return 7

        def put_outcomes(self, *args, **kwargs):
            pass

        def log_canaries(self, *args):
            pass

        def flaky_tests(self, **kwargs):
            return []

        def failing_tests_at(self, *args, **kwargs):
            return set()

        def finalize_audit(self, *args):
            finalized.append(args)

        def audit_summary(self):
            return (0, 0, 0)

        def close(self):
            pass

        def put_snapshot(self, *args, **kwargs):
            pytest.fail("audit published a selectable snapshot")

    monkeypatch.setattr(cli, "_store", lambda repo: AuditStore())

    assert cli.main(["audit", "base", "--repo", str(tmp_path)]) == 0
    assert created[0]["worktree_patch"] == "patch"
    assert finalized and finalized[0][0] == 7


def test_filtered_record_cli_never_publishes_snapshot(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "_require_clean_worktree", lambda repo: None)
    seen = []

    def reject(*args, **kwargs):
        seen.append(kwargs)
        raise RuntimeError("incomplete recording: snapshot rejected")

    monkeypatch.setattr(cli, "run_and_record", reject)

    class Store:
        def put_snapshot(self, *args, **kwargs):
            pytest.fail("filtered recording published a snapshot")

        def close(self):
            pass

    monkeypatch.setattr(cli, "_store", lambda repo: Store())
    with pytest.raises(RuntimeError, match="snapshot rejected"):
        cli.main(["record", "--repo", str(tmp_path), "--pytest-args=-k smoke"])
    assert seen[0]["pytest_args"] == ["-k", "smoke"]


def test_filtered_audit_cli_writes_no_audit_or_outcomes(monkeypatch, tmp_path):
    diff = SimpleNamespace(base="base", head="WORKTREE")
    selection = SimpleNamespace(
        full_run=False, tests=[], snapshot_commit=None, canaries=[], notes=[]
    )
    monkeypatch.setattr(cli, "_resolve_selection", lambda args: (diff, selection))
    monkeypatch.setattr(
        cli,
        "run_and_record",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            RuntimeError("incomplete recording: snapshot rejected")
        ),
    )

    class Store:
        def create_audit(self, *args, **kwargs):
            pytest.fail("filtered audit created an audit row")

        def put_outcomes(self, *args, **kwargs):
            pytest.fail("filtered audit wrote outcomes")

    monkeypatch.setattr(cli, "_store", lambda repo: Store())
    with pytest.raises(RuntimeError, match="snapshot rejected"):
        cli.main(["audit", "base", "--repo", str(tmp_path), "--pytest-args=-k smoke"])
