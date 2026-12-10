"""Regression test: repeated publication of the same commit must not create
manifest-parent cycles (was: RecursionError on reconstruct_manifest)."""

import subprocess
import sys
from pathlib import Path

from tbs.recorder.runner import run_and_record
from tbs.store.db import SQLiteTraceStore

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


def test_repeated_publication_no_manifest_cycle(tmp_path):
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
    )
    store = SQLiteTraceStore(tmp_path / "t.db")
    rec = run_and_record(str(FIXTURE), python=sys.executable)
    for _ in range(5):  # 同 commit 反复发布
        store.put_snapshot(rec)
    full = dict(
        store.con.execute(
            "SELECT test_id, blob_hash FROM trace_manifest WHERE commit_hash = ?",
            (rec.commit,),
        ).fetchall()
    )
    assert store.reconstruct_manifest(rec.commit) == full
    store.close()
