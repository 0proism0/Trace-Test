from tbs.recorder.runner import TestTrace, TraceRecord
from tbs.store.db import SQLiteTraceStore


def _rec(commit: str, at: float) -> TraceRecord:
    return TraceRecord(
        schema_version=2,
        commit=commit,
        recorded_at=at,
        env_fingerprint="fp",
        duration_ms_total=1,
        tests={
            "t": TestTrace(
                test_id="t",
                outcome="passed",
                duration_ms=1,
                coverage={"a.py": [1]},
                symbols={"a.py": ["f"]},
            )
        },
    )


def test_prune_keeps_newest_and_preserves_outcomes(tmp_path):
    store = SQLiteTraceStore(tmp_path / "t.db")
    for i in range(6):
        store.put_snapshot(_rec(f"c{i}", float(i)))
    deleted = store.prune_snapshots(keep=2)
    assert deleted == 4
    remaining = {r[0] for r in store.con.execute("SELECT commit_hash FROM snapshots")}
    assert remaining == {"c4", "c5"}
    # traces for pruned commits gone
    assert (
        store.con.execute("SELECT COUNT(*) FROM trace_files WHERE commit_hash = 'c0'").fetchone()[0]
        == 0
    )
    assert (
        store.con.execute(
            "SELECT COUNT(*) FROM trace_manifest WHERE commit_hash = 'c0'"
        ).fetchone()[0]
        == 0
    )
    # Immutable generation history and its blobs are intentionally retained.
    assert store.con.execute("SELECT COUNT(*) FROM manifest_entries").fetchone()[0] == 6
    assert store.con.execute("SELECT COUNT(*) FROM trace_blobs").fetchone()[0] == 1
    # outcomes preserved
    assert store.con.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0] == 6
    # idempotent: nothing left to prune
    assert store.prune_snapshots(keep=2) == 0
    store.close()
