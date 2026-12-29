"""Round 19: atomic streaming, immutable retries, and migration lineage."""

from __future__ import annotations

import copy
import sqlite3
import subprocess
import sys
import time
import zlib
from pathlib import Path

import pytest

from tbs.diff.git_diff import get_diff
from tbs.recorder.runner import (
    SCHEMA_VERSION,
    TestTrace,
    TraceRecord,
    env_fingerprint,
    run_and_record,
)
from tbs.select.engine import select
from tbs.store.db import SQLiteTraceStore, TraceStoreCorruptionError

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


def _entry(lines=(1,), symbols=("f",), deps=("data.txt",), outcome="passed"):
    return {
        "coverage": {"a.py": list(lines)},
        "symbols": {"a.py": list(symbols)},
        "file_deps": list(deps),
        "outcome": outcome,
        "duration_s": 0.001,
    }


def _record(tests: dict[str, dict], run_id: str = "run-1") -> TraceRecord:
    return TraceRecord(
        schema_version=SCHEMA_VERSION,
        commit="c1",
        recorded_at=time.time(),
        env_fingerprint="fp",
        duration_ms_total=1,
        run_id=run_id,
        tests={
            tid: TestTrace(
                test_id=tid,
                outcome=entry["outcome"],
                duration_ms=1,
                coverage=entry["coverage"],
                symbols=entry["symbols"],
                file_deps=entry["file_deps"],
            )
            for tid, entry in tests.items()
        },
    )


def _counts(store: SQLiteTraceStore) -> dict[str, int]:
    tables = (
        "snapshots",
        "snapshot_versions",
        "outcomes",
        "trace_runs",
        "test_stability",
        "trace_blobs",
        "trace_files",
        "symbol_index",
        "dep_index",
        "test_universe",
        "trace_manifest",
        "manifest_entries",
        "manifests",
        "trace_delta",
    )
    return {
        table: store.con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in tables
    }


def _publication_state(store: SQLiteTraceStore) -> dict[str, list[tuple]]:
    """All published/hot rows, excluding per-execution evidence and raw blobs."""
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
    )
    return {
        table: store.con.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
        for table in tables
    }


def _two_tests() -> list[tuple[str, dict]]:
    return [
        ("t1", _entry(lines=(1,), symbols=("f",), deps=("d1",))),
        ("t2", _entry(lines=(2,), symbols=("g",), deps=("d2",))),
    ]


def test_real_two_run_raw_subset_retry_accepted(tmp_path):
    """Run 2 publishes old ∪ new; retrying run 2's untouched raw input is valid."""
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
    )
    store = SQLiteTraceStore(tmp_path / "t.db")
    target = "tests/test_cart.py::test_subtotal"
    first = run_and_record(str(FIXTURE), python=sys.executable)
    first.tests[target].symbols["app/cart.py"] = ["subtotal"]
    store.put_snapshot(first)

    second = run_and_record(str(FIXTURE), python=sys.executable)
    second.tests[target].symbols["app/cart.py"] = ["g_symbol"]
    raw_second = copy.deepcopy(second)
    store.put_snapshot(second)  # union adds subtotal to this mutable record
    assert store.get_snapshot(second.commit).tests[target].symbols["app/cart.py"] == [
        "g_symbol",
        "subtotal",
    ]
    store.put_snapshot(raw_second)
    assert store.con.execute("SELECT COUNT(*) FROM manifests").fetchone()[0] == 2
    store.close()


def test_changed_symbols_retry_rejected_before_write(tmp_path):
    store = SQLiteTraceStore(tmp_path / "t.db")
    record = _record({"t1": _entry()})
    store.put_snapshot(record)
    before = _counts(store)
    record.tests["t1"].symbols["a.py"] = ["different"]
    with pytest.raises(ValueError, match="conflict"):
        store.put_snapshot(record)
    assert _counts(store) == before
    store.close()


def test_stream_generator_failure_rolls_back_every_table(tmp_path):
    store = SQLiteTraceStore(tmp_path / "t.db")
    original = [("t1", _entry())]
    store.ingest_stream("c1", "fp", "old-run", iter(original))
    before_counts = _counts(store)
    before_publication = _publication_state(store)

    def broken_stream():
        yield "t1", _entry(lines=(2,), symbols=("new",))
        yield "t2", _entry()
        raise RuntimeError("generator boom")

    with pytest.raises(RuntimeError, match="generator boom"):
        store.ingest_stream("c1", "fp", "new-run", broken_stream())

    assert _counts(store) == before_counts
    assert _publication_state(store) == before_publication
    assert store.get_snapshot("c1").tests["t1"].symbols["a.py"] == ["f"]
    store.close()


def test_second_connection_sees_old_publication_during_ingest(tmp_path):
    path = tmp_path / "t.db"
    store = SQLiteTraceStore(path)
    other = SQLiteTraceStore(path)
    store.ingest_stream("c1", "fp", "run-1", iter([("t1", _entry())]))
    observed = []

    def records():
        during = other.get_snapshot("c1")
        observed.append(during.tests["t1"].symbols["a.py"])
        assert other.all_tests("c1") == {"t1"}
        yield "t1", _entry(lines=(2,), symbols=("g",))

    store.ingest_stream("c1", "fp", "run-2", records())
    assert observed == [["f"]]
    assert other.get_snapshot("c1").tests["t1"].symbols["a.py"] == ["f", "g"]
    other.close()
    store.close()


def test_identical_stream_retry_records_execution_exactly_once(tmp_path):
    store = SQLiteTraceStore(tmp_path / "t.db")
    records = _two_tests()
    store.ingest_stream("c1", "fp", "run-1", iter(records))
    before = _counts(store)

    assert store.ingest_stream("c1", "fp", "run-1", iter(copy.deepcopy(records))) == 2

    assert _counts(store) == before
    assert store.con.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0] == 2
    assert store.con.execute("SELECT COUNT(*) FROM trace_runs").fetchone()[0] == 2
    # The stability table has one row per test and counts each execution once.
    assert store.con.execute(
        "SELECT test_id, runs FROM test_stability ORDER BY test_id"
    ).fetchall() == [
        ("t1", 1),
        ("t2", 1),
    ]
    store.close()


def test_raw_subset_stream_retry_of_union_generation_exactly_once(tmp_path):
    store = SQLiteTraceStore(tmp_path / "t.db")
    store.ingest_stream("c1", "fp", "run-1", iter([("t1", _entry(symbols=("f",)))]))
    raw_second = [("t1", _entry(lines=(2,), symbols=("g",), deps=("d2",)))]
    original_second = copy.deepcopy(raw_second)
    store.ingest_stream("c1", "fp", "run-2", iter(raw_second))
    assert raw_second == original_second
    assert store.get_snapshot("c1").tests["t1"].symbols["a.py"] == ["f", "g"]
    before = _counts(store)

    # run-2's immutable publication is the union, but its raw input is a subset.
    store.ingest_stream("c1", "fp", "run-2", iter(copy.deepcopy(raw_second)))

    assert _counts(store) == before
    assert (
        store.con.execute("SELECT runs FROM test_stability WHERE test_id = 't1'").fetchone()[0] == 2
    )
    assert store.con.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0] == 2
    assert store.con.execute("SELECT COUNT(*) FROM trace_runs").fetchone()[0] == 2
    store.close()


@pytest.mark.parametrize("case", ["content", "environment", "schema", "universe", "ownership"])
def test_stream_retry_conflicts_rejected_before_any_write(tmp_path, case):
    store = SQLiteTraceStore(tmp_path / "t.db")
    original = _two_tests()
    store.ingest_stream("c1", "fp", "run-1", iter(original))
    retry = copy.deepcopy(original)
    env = "fp"
    if case == "content":
        retry[0][1]["coverage"]["a.py"] = [99]
    elif case == "environment":
        env = "other-fp"
    elif case == "schema":
        raw = store.con.execute(
            "SELECT record_json FROM snapshot_versions WHERE run_id = 'run-1'"
        ).fetchone()[0]
        stored = TraceRecord.from_json(zlib.decompress(raw).decode())
        stored.schema_version = SCHEMA_VERSION + 1
        with store.con:
            store.con.execute(
                "UPDATE snapshot_versions SET record_json = ? WHERE run_id = 'run-1'",
                (sqlite3.Binary(zlib.compress(stored.to_json().encode())),),
            )
    elif case == "universe":
        retry.pop()
    elif case == "ownership":
        retry[0] = ("t1", retry[1][1])
        retry[1] = ("t2", original[0][1])
    before_counts = _counts(store)
    before_publication = _publication_state(store)

    with pytest.raises(ValueError, match="conflict"):
        store.ingest_stream("c1", env, "run-1", iter(retry))

    assert _counts(store) == before_counts
    assert _publication_state(store) == before_publication
    store.close()


def test_distinct_stream_runs_publish_union_and_update_stability(tmp_path):
    store = SQLiteTraceStore(tmp_path / "t.db")
    store.ingest_stream(
        "c1",
        "fp",
        "run-1",
        iter([("t1", _entry(lines=(1,), symbols=("f",), deps=("d1",)))]),
    )
    store.ingest_stream(
        "c1",
        "fp",
        "run-2",
        iter(
            [
                (
                    "t1",
                    _entry(lines=(2,), symbols=("g",), deps=("d2",), outcome="failed"),
                )
            ]
        ),
    )

    trace = store.get_snapshot("c1").tests["t1"]
    assert trace.coverage == {"a.py": [1, 2]}
    assert trace.symbols == {"a.py": ["f", "g"]}
    assert trace.file_deps == ["d1", "d2"]
    assert store.tests_covering_files("c1", ["a.py"]) == {"t1"}
    assert store.tests_reading_dep("c1", "d1") == {"t1"}
    assert store.tests_reading_dep("c1", "d2") == {"t1"}
    assert store.volatility("c1") == [("t1", 2, 0.0)]
    assert store.con.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0] == 2
    assert store.con.execute("SELECT COUNT(*) FROM trace_runs").fetchone()[0] == 2
    store.close()


def test_fresh_universe_deletes_tests_from_every_published_view(tmp_path):
    store = SQLiteTraceStore(tmp_path / "t.db")
    store.ingest_stream("c1", "fp", "run-1", iter(_two_tests()))
    store.ingest_stream("c1", "fp", "run-2", iter([("t1", _entry())]))

    assert set(store.get_snapshot("c1").tests) == {"t1"}
    assert store.all_tests("c1") == {"t1"}
    assert store.con.execute("SELECT test_id FROM trace_manifest").fetchall() == [("t1",)]
    latest_mid = store.con.execute(
        "SELECT manifest_id FROM manifests ORDER BY created_at DESC LIMIT 1"
    ).fetchone()[0]
    assert store.con.execute(
        "SELECT test_id FROM manifest_entries WHERE manifest_id = ?", (latest_mid,)
    ).fetchall() == [("t1",)]
    assert store.con.execute(
        "SELECT test_id, blob_hash FROM trace_delta WHERE manifest_id = ? AND test_id = 't2'",
        (latest_mid,),
    ).fetchall() == [("t2", "")]
    assert set(store.reconstruct_manifest("c1")) == {"t1"}
    store.close()


def test_exact_duplicate_stream_entries_are_idempotent(tmp_path):
    store = SQLiteTraceStore(tmp_path / "t.db")
    entry = _entry()
    duplicated = [("t1", entry), ("t1", copy.deepcopy(entry))]
    assert store.ingest_stream("c1", "fp", "run-1", iter(duplicated)) == 1
    before = _counts(store)

    assert store.ingest_stream("c1", "fp", "run-1", iter(duplicated)) == 1
    assert _counts(store) == before
    assert store.con.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0] == 1
    assert store.con.execute("SELECT COUNT(*) FROM trace_runs").fetchone()[0] == 1
    assert store.con.execute("SELECT runs FROM test_stability").fetchone()[0] == 1
    store.close()


def test_conflicting_duplicate_stream_entry_rolls_back(tmp_path):
    store = SQLiteTraceStore(tmp_path / "t.db")
    store.ingest_stream("c1", "fp", "old-run", iter([("t1", _entry())]))
    before_counts = _counts(store)
    before_publication = _publication_state(store)
    records = [("t1", _entry()), ("t1", _entry(lines=(2,), symbols=("other",)))]

    with pytest.raises(ValueError, match="conflicting duplicate test ID"):
        store.ingest_stream("c1", "fp", "new-run", iter(records))

    assert _counts(store) == before_counts
    assert _publication_state(store) == before_publication
    store.close()


def test_unpublished_stream_preserves_published_snapshot_and_hot_view(tmp_path):
    store = SQLiteTraceStore(tmp_path / "t.db")
    store.ingest_stream("c1", "fp", "run-1", iter(_two_tests()))
    before = _publication_state(store)
    pending = [("t1", _entry(lines=(3,), symbols=("h",)))]

    store.ingest_stream("c1", "fp", "run-2", iter(pending), publish=False)

    assert _publication_state(store) == before
    assert set(store.get_snapshot("c1").tests) == {"t1", "t2"}
    assert store.get_snapshot("c1").tests["t1"].symbols["a.py"] == ["f"]
    assert (
        store.con.execute("SELECT runs FROM test_stability WHERE test_id = 't1'").fetchone()[0] == 2
    )

    # Publishing the same pending execution is valid and does not count it twice.
    store.ingest_stream("c1", "fp", "run-2", iter(pending))
    assert set(store.get_snapshot("c1").tests) == {"t1"}
    assert store.get_snapshot("c1").tests["t1"].symbols["a.py"] == ["f", "h"]
    assert store.con.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0] == 3
    assert store.con.execute("SELECT COUNT(*) FROM trace_runs").fetchone()[0] == 3
    assert (
        store.con.execute("SELECT runs FROM test_stability WHERE test_id = 't1'").fetchone()[0] == 2
    )
    store.close()


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_blob_damage_raises_and_selection_falls_back_to_full_run(tmp_path, damage):
    commit = subprocess.run(
        ["git", "-C", str(FIXTURE), "rev-parse", "main"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    fingerprint = env_fingerprint(str(FIXTURE), python=sys.executable)
    store = SQLiteTraceStore(tmp_path / "t.db")
    store.ingest_stream(commit, fingerprint, "run-1", iter([("t1", _entry())]))
    blob_hash = store.con.execute("SELECT blob_hash FROM trace_manifest").fetchone()[0]
    if damage == "missing":
        store.con.execute("DELETE FROM trace_blobs WHERE blob_hash = ?", (blob_hash,))
    else:
        store.con.execute(
            "UPDATE trace_blobs SET body = ? WHERE blob_hash = ?",
            (sqlite3.Binary(b"corrupt"), blob_hash),
        )
    store.con.commit()

    with pytest.raises(TraceStoreCorruptionError, match="corrupt trace store"):
        store.get_snapshot(commit)
    diff = get_diff(str(FIXTURE), commit, commit)
    selection = select(diff, store, repo=str(FIXTURE), python=sys.executable)
    assert selection.full_run
    assert "corrupt trace store" in selection.notes[0]
    store.close()


def test_populated_intermediate_delta_migration_preserves_manifest_ids(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE trace_delta (
            commit_hash TEXT NOT NULL,
            test_id TEXT NOT NULL,
            blob_hash TEXT NOT NULL,
            manifest_id TEXT,
            PRIMARY KEY (commit_hash, test_id)
        );
        CREATE TABLE snapshots (
            commit_hash TEXT PRIMARY KEY, env_fingerprint TEXT NOT NULL,
            recorded_at REAL NOT NULL, duration_ms INTEGER NOT NULL,
            record_json BLOB
        );
        CREATE TABLE manifests (
            manifest_id TEXT PRIMARY KEY,
            commit_hash TEXT NOT NULL
        );
        CREATE UNIQUE INDEX misleading_manifest_index ON trace_delta(manifest_id);
        INSERT INTO manifests VALUES ('generation-42', 'old-commit');
        INSERT INTO trace_delta VALUES ('old-commit', 't1', 'hash-1', 'generation-42');
        INSERT INTO trace_delta VALUES ('old-commit', 't2', 'hash-2', NULL);
    """)
    con.close()

    store = SQLiteTraceStore(path)
    assert store.con.execute(
        "SELECT manifest_id, commit_hash, test_id, blob_hash FROM trace_delta ORDER BY test_id"
    ).fetchall() == [
        ("generation-42", "old-commit", "t1", "hash-1"),
        ("generation-42", "old-commit", "t2", "hash-2"),
    ]
    pk = {row[1]: row[5] for row in store.con.execute("PRAGMA table_info(trace_delta)") if row[5]}
    assert pk == {"manifest_id": 1, "test_id": 2}
    store.close()


def test_swapped_ownership_is_valid_for_a_new_run_but_not_same_run_retry(tmp_path):
    store = SQLiteTraceStore(tmp_path / "t.db")
    original = _two_tests()
    store.ingest_stream("c1", "fp", "run-1", iter(original))
    swapped = [("t1", original[1][1]), ("t2", original[0][1])]
    before = _counts(store)
    with pytest.raises(ValueError, match="conflict"):
        store.ingest_stream("c1", "fp", "run-1", iter(swapped))
    assert _counts(store) == before

    # A corrected retry of the same generation remains valid.
    store.ingest_stream("c1", "fp", "run-1", iter(copy.deepcopy(original)))
    assert _counts(store) == before

    # A genuinely new execution may legitimately observe different ownership.
    store.ingest_stream("c1", "fp", "run-2", iter(swapped))
    snapshot = store.get_snapshot("c1")
    for tid in ("t1", "t2"):
        assert snapshot.tests[tid].coverage == {"a.py": [1, 2]}
        assert snapshot.tests[tid].symbols == {"a.py": ["f", "g"]}
        assert snapshot.tests[tid].file_deps == ["d1", "d2"]
    assert store.con.execute("SELECT COUNT(*) FROM trace_runs").fetchone()[0] == 4
    store.close()


def test_put_snapshot_rejects_forged_cross_run_retry_after_union(tmp_path):
    store = SQLiteTraceStore(tmp_path / "t.db")
    first = _record({"t1": _entry(lines=(1,), symbols=("f",), deps=("d1",))}, "run-1")
    second = _record({"t1": _entry(lines=(2,), symbols=("g",), deps=("d2",))}, "run-2")
    store.put_snapshot(first)
    store.put_snapshot(second)

    # This is the merged run-2 view, forged under run-1's identity. It is a
    # subset of the published union but not run-1's immutable raw execution.
    forged = copy.deepcopy(first)
    forged.tests["t1"].coverage["a.py"] = [1, 2]
    forged.tests["t1"].symbols["a.py"] = ["f", "g"]
    forged.tests["t1"].file_deps = ["d1", "d2"]
    before_counts = _counts(store)
    before_publication = _publication_state(store)
    with pytest.raises(ValueError, match="conflict"):
        store.put_snapshot(forged)
    assert _counts(store) == before_counts
    assert _publication_state(store) == before_publication
    store.close()


def test_stream_rejects_forged_cross_run_retry_after_union(tmp_path):
    store = SQLiteTraceStore(tmp_path / "t.db")
    first = [("t1", _entry(lines=(1,), symbols=("f",), deps=("d1",)))]
    second = [("t1", _entry(lines=(2,), symbols=("g",), deps=("d2",)))]
    store.ingest_stream("c1", "fp", "run-1", iter(first))
    store.ingest_stream("c1", "fp", "run-2", iter(second))
    forged = [("t1", _entry(lines=(1, 2), symbols=("f", "g"), deps=("d1", "d2")))]
    before_counts = _counts(store)
    before_publication = _publication_state(store)

    with pytest.raises(ValueError, match="conflict"):
        store.ingest_stream("c1", "fp", "run-1", iter(forged))
    assert _counts(store) == before_counts
    assert _publication_state(store) == before_publication
    store.close()


@pytest.mark.parametrize("api", ["put", "stream"])
def test_pending_to_publication_conflict_uses_raw_run_and_rolls_back(tmp_path, api):
    store = SQLiteTraceStore(tmp_path / "t.db")
    old = _record({"t1": _entry(lines=(1,), symbols=("f",), deps=("d1",))}, "old-run")
    pending = _record({"t1": _entry(lines=(2,), symbols=("g",), deps=("d2",))}, "new-run")
    raw_pending = copy.deepcopy(pending)
    store.put_snapshot(old)
    if api == "put":
        store.put_snapshot(pending, publish=False)
    else:
        store.ingest_stream(
            "c1", "fp", "new-run", iter([("t1", _entry(lines=(2,), symbols=("g",), deps=("d2",)))])
        )
    assert store.con.execute("SELECT COUNT(*) FROM snapshot_versions").fetchone()[0] == 2
    forged = copy.deepcopy(raw_pending)
    forged.tests["t1"].coverage["a.py"] = [1, 2]
    forged.tests["t1"].symbols["a.py"] = ["f", "g"]
    forged.tests["t1"].file_deps = ["d1", "d2"]
    before_counts = _counts(store)
    before_publication = _publication_state(store)

    with pytest.raises(ValueError, match="conflict"):
        if api == "put":
            store.put_snapshot(forged)
        else:
            entry = forged.tests["t1"]
            store.ingest_stream(
                "c1",
                "fp",
                "new-run",
                iter(
                    [
                        (
                            "t1",
                            {
                                "coverage": entry.coverage,
                                "symbols": entry.symbols,
                                "file_deps": entry.file_deps,
                            },
                        )
                    ]
                ),
            )
    assert _counts(store) == before_counts
    assert _publication_state(store) == before_publication

    if api == "put":
        store.put_snapshot(raw_pending)
    else:
        store.ingest_stream(
            "c1", "fp", "new-run", iter([("t1", _entry(lines=(2,), symbols=("g",), deps=("d2",)))])
        )
    assert store.con.execute("SELECT COUNT(*) FROM snapshot_versions").fetchone()[0] == 2
    assert store.con.execute("SELECT runs FROM test_stability").fetchone()[0] == 2
    store.close()


def test_empty_put_run_id_has_deterministic_shared_identity(tmp_path):
    record = _record({"t1": _entry()}, run_id="")
    record.recorded_at = 123.0
    store = SQLiteTraceStore(tmp_path / "t.db")
    store.put_snapshot(record)
    first_counts = _counts(store)
    store.put_snapshot(copy.deepcopy(record))

    assert _counts(store) == first_counts
    assert store.con.execute("SELECT manifest_id FROM manifests").fetchall() == [("m-c1-c1:123.0",)]
    assert store.con.execute("SELECT run_id FROM snapshot_versions").fetchall() == [("c1:123.0",)]
    assert store.con.execute("SELECT execution_id FROM outcomes").fetchall() == [("c1:123.0:t1",)]
    store.close()


def test_stream_rejects_empty_run_id_before_consuming_records(tmp_path):
    store = SQLiteTraceStore(tmp_path / "t.db")
    consumed = False

    def records():
        nonlocal consumed
        consumed = True
        yield "t1", _entry()

    with pytest.raises(ValueError, match="non-empty run_id"):
        store.ingest_stream("c1", "fp", "", records())
    assert not consumed
    assert _counts(store) == {table: 0 for table in _counts(store)}
    store.close()


def test_unpublished_stream_persists_raw_version_once(tmp_path):
    store = SQLiteTraceStore(tmp_path / "t.db")
    records = [("t1", _entry(lines=(2,), symbols=("g",), deps=("d2",)))]
    store.ingest_stream("c1", "fp", "run-1", iter(records), publish=False)
    row = store.con.execute("SELECT run_id, record_json FROM snapshot_versions").fetchone()
    assert row[0] == "run-1"
    raw = TraceRecord.from_json(zlib.decompress(row[1]).decode())
    assert raw.tests["t1"].coverage == {"a.py": [2]}
    assert raw.tests["t1"].symbols == {"a.py": ["g"]}
    assert store.con.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 0
    before = _counts(store)
    store.ingest_stream("c1", "fp", "run-1", iter(copy.deepcopy(records)), publish=False)
    assert _counts(store) == before
    store.close()


@pytest.mark.parametrize("with_manifest_column", [False, True])
def test_delta_migration_missing_id_without_manifest_fails_explicitly(
    tmp_path, with_manifest_column
):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    manifest_column = "manifest_id TEXT," if with_manifest_column else ""
    con.executescript(f"""
        CREATE TABLE trace_delta (
            commit_hash TEXT NOT NULL,
            test_id TEXT NOT NULL,
            blob_hash TEXT NOT NULL,
            {manifest_column}
            PRIMARY KEY (commit_hash, test_id)
        );
        CREATE TABLE snapshots (
            commit_hash TEXT PRIMARY KEY, env_fingerprint TEXT NOT NULL,
            recorded_at REAL NOT NULL, duration_ms INTEGER NOT NULL,
            record_json BLOB
        );
    """)
    if with_manifest_column:
        con.execute("INSERT INTO trace_delta VALUES ('old-commit', 't1', 'hash', NULL)")
    else:
        con.execute("INSERT INTO trace_delta VALUES ('old-commit', 't1', 'hash')")
    con.commit()
    con.close()

    with pytest.raises(ValueError, match="missing manifest_id.*0 candidate manifests"):
        SQLiteTraceStore(path)
    con = sqlite3.connect(path)
    assert con.execute("SELECT commit_hash FROM trace_delta").fetchall() == [("old-commit",)]
    con.close()


def test_legacy_delta_uses_single_same_commit_manifest(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE trace_delta (
            commit_hash TEXT NOT NULL,
            test_id TEXT NOT NULL,
            blob_hash TEXT NOT NULL,
            PRIMARY KEY (commit_hash, test_id)
        );
        CREATE TABLE snapshots (
            commit_hash TEXT PRIMARY KEY, env_fingerprint TEXT NOT NULL,
            recorded_at REAL NOT NULL, duration_ms INTEGER NOT NULL,
            record_json BLOB
        );
        CREATE TABLE manifests (
            manifest_id TEXT PRIMARY KEY,
            commit_hash TEXT NOT NULL
        );
        INSERT INTO manifests VALUES ('generation-7', 'old-commit');
        INSERT INTO trace_delta VALUES ('old-commit', 't1', 'hash-1');
    """)
    con.close()

    store = SQLiteTraceStore(path)
    assert store.con.execute(
        "SELECT manifest_id, commit_hash, test_id, blob_hash FROM trace_delta"
    ).fetchall() == [("generation-7", "old-commit", "t1", "hash-1")]
    store.close()
