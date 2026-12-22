from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from tbs.predict.features import build_dataset
from tbs.predict.historical import reconstructed_audit
from tbs.predict.replay import replay
from tbs.recorder.runner import SCHEMA_VERSION, TestTrace, TraceRecord
from tbs.store.db import SQLiteTraceStore


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "tests@example.com")
    _git(repo, "config", "user.name", "TBS Tests")
    (repo / "app").mkdir()
    (repo / "tests").mkdir()
    (repo / "app/mod.py").write_text("def f():\n    return 1\n")
    (repo / "tests/test_app.py").write_text("def test_f():\n    assert True\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    return repo, _git(repo, "rev-parse", "HEAD")


def _snapshot(store: SQLiteTraceStore, commit: str, test_ids=("tests/test_app.py::test_f",)):
    store.put_snapshot(
        TraceRecord(
            schema_version=SCHEMA_VERSION,
            commit=commit,
            recorded_at=1.0,
            env_fingerprint="fp",
            duration_ms_total=1,
            run_id="run-1",
            tests={
                tid: TestTrace(
                    test_id=tid,
                    outcome="passed",
                    duration_ms=1,
                    coverage={"app/mod.py": [1, 2]},
                    symbols={"app/mod.py": ["f"]},
                )
                for tid in test_ids
            },
        )
    )


def test_worktree_training_and_replay_ignore_later_checkout(tmp_path, monkeypatch):
    repo, base = _repo(tmp_path)
    store = SQLiteTraceStore(tmp_path / "traces.db")
    _snapshot(store, base)
    (repo / "app/mod.py").write_text("def f():\n    return 2\n")
    patch = _git(repo, "diff")
    prediction = time.time()
    aid = store.create_audit(base, "saved-worktree", base, base, prediction, worktree_patch=patch)
    test_id = "tests/test_app.py::test_f"
    store.put_outcomes(base, {test_id: ("failed", 1)}, audit_id=aid)
    store.finalize_audit(aid, False, 1, 1, [], [])

    # The real checkout no longer resembles the audited patch.
    (repo / "app/mod.py").write_text("def unrelated():\n    return 99\n")
    monkeypatch.setattr("tbs.select.engine.env_fingerprint", lambda _repo: "fp")

    X, y, meta = build_dataset(store, str(repo))
    assert y == [1]
    assert meta == [(f"audit:{aid}", test_id)]
    assert X[0][0] == 1.0  # changed symbol f, not the later unrelated checkout

    report = replay(store, str(repo))
    assert report.errors == []
    assert len(report.rows) == 1
    assert report.rows[0].selected == 1
    assert report.rows[0].missed == []
    assert "return 99" in (repo / "app/mod.py").read_text()
    assert len(_git(repo, "worktree", "list", "--porcelain").split("worktree ")) == 2
    store.close()


def test_reconstruction_preserves_delete_and_rename(tmp_path):
    repo, base = _repo(tmp_path)
    (repo / "app/old.py").write_text("VALUE = 1\n")
    _git(repo, "add", "app/old.py")
    _git(repo, "commit", "-qm", "add old")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "rm", "-q", "app/old.py")
    _git(repo, "mv", "app/mod.py", "app/renamed.py")
    patch = _git(repo, "diff", "--cached", "-M", base)

    with reconstructed_audit(str(repo), base, base, patch) as (_path, diff):
        changes = {c.path: c for c in diff.changes}
        assert changes["app/old.py"].status == "D"
        assert changes["app/renamed.py"].status == "R"
        assert changes["app/renamed.py"].old_path == "app/mod.py"


@pytest.mark.parametrize("flaky_outcome", ["passed", "failed"])
def test_flaky_labels_are_symmetric_by_default(tmp_path, flaky_outcome):
    repo, base = _repo(tmp_path)
    store = SQLiteTraceStore(tmp_path / "traces.db")
    ids = ("tests/test_app.py::test_f", "tests/test_app.py::test_other")
    _snapshot(store, base, ids)
    # A pass and failure at the same commit quarantine only the first test.
    store.put_outcomes(base, {ids[0]: ("failed", 1)})
    prediction = time.time() + 1
    aid = store.create_audit(base, f"{base}..{base}", base, base, prediction)
    store.put_outcomes(
        base,
        {ids[0]: (flaky_outcome, 1), ids[1]: ("passed", 1)},
        audit_id=aid,
    )
    store.finalize_audit(aid, False, 2, 1 if flaky_outcome == "failed" else 0, [], [])

    X, y, meta = build_dataset(store, str(repo))
    assert len(X) == 1
    assert y == [0]
    assert meta == [(f"audit:{aid}", ids[1])]

    X, y, meta = build_dataset(store, str(repo), exclude_flaky_labels=False)
    assert len(X) == 2
    assert {tid: label for (_, tid), label in zip(meta, y)} == {
        ids[0]: 1 if flaky_outcome == "failed" else 0,
        ids[1]: 0,
    }
    store.close()
