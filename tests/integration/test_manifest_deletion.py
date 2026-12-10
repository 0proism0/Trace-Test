"""Manifest/delta deletion semantics (round 13): no ghost in published
manifest; delta reconstruction never resurrects deleted tests; checkpoints
use creation order."""

import subprocess
import sys
from pathlib import Path

from tbs.recorder.runner import TestTrace, run_and_record
from tbs.store.db import SQLiteTraceStore

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


def test_manifest_and_delta_never_resurrect_deleted_tests(tmp_path):
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
    )
    store = SQLiteTraceStore(tmp_path / "t.db")
    rec = run_and_record(str(FIXTURE), python=sys.executable)
    ghost = "tests/test_ghost.py::test_deleted"
    rec.tests[ghost] = TestTrace(test_id=ghost, outcome="passed", duration_ms=1)
    store.put_snapshot(rec)
    assert ghost in store.reconstruct_manifest(rec.commit)

    # 新鲜全量录制：幽灵删除；清单与重构都不得含幽灵
    fresh = run_and_record(str(FIXTURE), python=sys.executable)
    store.put_snapshot(fresh)
    manifest_ids = {
        r[0]
        for r in store.con.execute(
            "SELECT test_id FROM trace_manifest WHERE commit_hash = ?", (rec.commit,)
        )
    }
    assert ghost not in manifest_ids
    assert ghost not in store.reconstruct_manifest(rec.commit)
    # 墓碑存在（删除被显式记录）
    tombs = store.con.execute(
        "SELECT test_id FROM trace_delta WHERE commit_hash = ? AND blob_hash = ''",
        (rec.commit,),
    ).fetchall()
    assert any(t[0] == ghost for t in tombs), "no deletion tombstone recorded"
    store.close()
