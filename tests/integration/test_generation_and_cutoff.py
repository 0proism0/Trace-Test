"""Generation visibility, retry no-op, and historical cutoff regressions."""

from __future__ import annotations

import copy
import subprocess

import pytest

from tbs.diff.git_diff import DiffResult
from tbs.predict.features import FeatureExtractor
from tbs.predict.replay import replay
from tbs.recorder.runner import SCHEMA_VERSION, TestTrace, TraceRecord
from tbs.select.engine import select
from tbs.store.db import SQLiteTraceStore
from tbs.store.publication import current_generation, publish_generation


def _entry(symbols=("f",), lines=(1,)):
    return {
        "coverage": {"a.py": list(lines)},
        "symbols": {"a.py": list(symbols)},
        "file_deps": [],
        "outcome": "passed",
        "duration_s": 0.001,
    }


def _record(commit: str, run_id: str, recorded_at: float, symbols=("f",)) -> TraceRecord:
    entry = _entry(symbols)
    return TraceRecord(
        schema_version=SCHEMA_VERSION,
        commit=commit,
        recorded_at=recorded_at,
        env_fingerprint="fp",
        duration_ms_total=1,
        run_id=run_id,
        tests={
            "t1": TestTrace(
                test_id="t1",
                outcome="passed",
                duration_ms=1,
                coverage=entry["coverage"],
                symbols=entry["symbols"],
                file_deps=[],
            )
        },
    )


def _publication_state(store: SQLiteTraceStore) -> dict[str, list[tuple]]:
    tables = (
        "snapshots",
        "trace_files",
        "symbol_index",
        "dep_index",
        "test_universe",
        "trace_manifest",
        "manifest_entries",
        "manifests",
        "trace_delta",
        "publication_generations",
        "current_generation",
    )
    return {
        table: store.con.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
        for table in tables
    }


@pytest.mark.parametrize("api", ["put", "stream"])
def test_published_retry_cannot_replace_a_newer_publication(tmp_path, api):
    store = SQLiteTraceStore(tmp_path / "t.db")
    first = _record("c1", "run-1", 100, ("f",))
    second = _record("c1", "run-2", 200, ("g",))
    if api == "put":
        store.put_snapshot(first)
        store.put_snapshot(second)
    else:
        store.ingest_stream("c1", "fp", "run-1", iter([("t1", _entry(("f",)))]))
        store.ingest_stream("c1", "fp", "run-2", iter([("t1", _entry(("g",)))]))
    before = _publication_state(store)

    retry = copy.deepcopy(first)
    if api == "put":
        store.put_snapshot(retry)
    else:
        store.ingest_stream("c1", "fp", "run-1", iter([("t1", _entry(("f",)))]))

    assert _publication_state(store) == before
    assert store.get_snapshot("c1").tests["t1"].symbols["a.py"] == ["f", "g"]
    store.close()


def _git_with_empty_second_commit(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "tbs@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "TBS"], check=True)
    (repo / "a.py").write_text("def f():\n    return 1\n")
    subprocess.run(["git", "-C", str(repo), "add", "a.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "base"], check=True)
    base = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "head"], check=True
    )
    head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return repo, base, head


def test_eager_lazy_and_features_use_older_snapshot_at_cutoff(tmp_path, monkeypatch):
    repo, base, head = _git_with_empty_second_commit(tmp_path)
    store = SQLiteTraceStore(tmp_path / "t.db")
    store.put_snapshot(_record(base, "old", 100, ("old",)))
    store.put_snapshot(_record(head, "new", 200, ("new",)))
    diff = DiffResult(base=head, head=head)
    monkeypatch.setattr("tbs.select.engine.env_fingerprint", lambda *args, **kwargs: "fp")

    eager = select(diff, store, repo=str(repo), canary_rate=0, as_of=150)
    lazy = select(diff, store, repo=str(repo), canary_rate=0, as_of=150, lazy=True)
    extractor = FeatureExtractor(store, str(repo), diff, as_of=150)

    assert not eager.full_run
    assert not lazy.full_run
    assert eager.snapshot_commit == lazy.snapshot_commit == base
    assert extractor.snapshot is not None
    assert extractor.snapshot.commit == base
    assert extractor.snapshot.tests["t1"].symbols["a.py"] == ["old"]
    store.close()


def test_pending_generation_is_invisible_and_old_generation_remains_readable(tmp_path):
    store = SQLiteTraceStore(tmp_path / "t.db")
    store.put_snapshot(_record("c1", "old", 100, ("f",)))
    store.put_snapshot(_record("c1", "new", 200, ("g",)))
    old_mid = "m-c1-old"
    new_mid = "m-c1-new"
    assert current_generation(store, "default") == new_mid

    with store.con:
        store.con.execute(
            "UPDATE publication_generations SET created_at = 500 WHERE generation_id IN (?, ?)",
            (old_mid, new_mid),
        )
        store.con.execute(
            "UPDATE publication_generations SET status = 'pending', published_at = NULL "
            "WHERE generation_id = ?",
            (new_mid,),
        )
        store.con.execute(
            "UPDATE current_generation SET generation_id = ? WHERE project_id = 'default'",
            (old_mid,),
        )

    old = store.get_snapshot("c1")
    assert old is not None
    assert old.recorded_at == 100
    assert old.tests["t1"].symbols["a.py"] == ["f"]
    assert not store._hot_indexes_match_visible_generation("c1")

    publish_generation(store, new_mid)
    published = store.get_snapshot("c1")
    assert published is not None
    assert published.recorded_at == 200
    assert published.tests["t1"].symbols["a.py"] == ["f", "g"]
    assert store._hot_indexes_match_visible_generation("c1")
    store.close()


def test_replay_uses_older_snapshot_at_prediction_cutoff(tmp_path, monkeypatch):
    repo, base, head = _git_with_empty_second_commit(tmp_path)
    store = SQLiteTraceStore(tmp_path / "t.db")
    store.put_snapshot(_record(base, "old", 100, ("old",)))
    store.put_snapshot(_record(head, "new", 200, ("new",)))
    audit_id = store.create_audit(
        head,
        f"{head}..{head}",
        head,
        head,
        prediction_time=150,
    )
    store.put_outcomes(head, {"t1": ("passed", 1)}, audit_id=audit_id)
    store.finalize_audit(audit_id, False, 1, 0, [], [])
    monkeypatch.setattr("tbs.select.engine.env_fingerprint", lambda *args, **kwargs: "fp")

    report = replay(store, str(repo))

    assert report.errors == []
    assert len(report.rows) == 1
    assert report.rows[0].note == ""
    store.close()


@pytest.mark.parametrize("api", ["put", "stream"])
def test_same_run_retry_rejects_conflicting_outcome(tmp_path, api):
    store = SQLiteTraceStore(tmp_path / "t.db")
    original = _record("c1", "run-1", 100)
    if api == "put":
        store.put_snapshot(original)
    else:
        store.ingest_stream("c1", "fp", "run-1", iter([("t1", _entry())]))
    before = _publication_state(store)

    if api == "put":
        retry = copy.deepcopy(original)
        retry.tests["t1"].outcome = "failed"
        with pytest.raises(ValueError, match="conflicting outcome"):
            store.put_snapshot(retry)
    else:
        retry_entry = _entry()
        retry_entry["outcome"] = "failed"
        with pytest.raises(ValueError, match="conflicting outcome"):
            store.ingest_stream(
                "c1",
                "fp",
                "run-1",
                iter([("t1", retry_entry)]),
            )
    assert _publication_state(store) == before
    assert store.con.execute("SELECT outcome FROM outcomes").fetchall() == [("passed",)]
    store.close()
