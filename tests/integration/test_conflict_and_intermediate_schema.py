"""Round-18 tests: intermediate-schema migration + full conflict detection."""

import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tbs.recorder.runner import run_and_record
from tbs.store.db import SQLiteTraceStore

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


def test_intermediate_schema_with_old_primary_key_rebuilt(tmp_path):
    """中间态数据库（已有 manifest_id 列但旧主键）也必须重建。"""
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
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
    """)
    con.close()
    store = SQLiteTraceStore(db)
    rec = run_and_record(str(FIXTURE), python=sys.executable)
    for _ in range(3):
        store.put_snapshot(rec)
    # 主键已重建为 manifest_id：代际不再塌缩
    full = dict(
        store.con.execute(
            "SELECT test_id, blob_hash FROM trace_manifest WHERE commit_hash = ?",
            (rec.commit,),
        ).fetchall()
    )
    assert store.reconstruct_manifest(rec.commit) == full
    store.close()


def test_same_run_conflicting_trace_rejected(tmp_path):
    """同一 run 的重试携带不同符号内容必须被拒绝（制品冲突）。"""
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
    )
    store = SQLiteTraceStore(tmp_path / "t.db")
    rec = run_and_record(str(FIXTURE), python=sys.executable)
    store.put_snapshot(rec)
    target = "tests/test_cart.py::test_subtotal"
    rec.tests[target].symbols["app/cart.py"] = ["subtotal", "different_symbol"]
    with pytest.raises(ValueError, match="conflict"):
        store.put_snapshot(rec)
    store.close()


def test_same_run_identical_retry_accepted(tmp_path):
    """同一 run 的相同内容重试必须被接受且不报错。"""
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
    )
    store = SQLiteTraceStore(tmp_path / "t.db")
    rec = run_and_record(str(FIXTURE), python=sys.executable)
    store.put_snapshot(rec)
    store.put_snapshot(rec)  # 相同内容重试：不得报错
    store.close()
