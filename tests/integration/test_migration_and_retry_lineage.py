"""Round-15 tests: old-schema migration and retry-safe lineage."""

import sqlite3
import subprocess
import sys
from pathlib import Path

from tbs.recorder.runner import run_and_record
from tbs.store.db import SQLiteTraceStore

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


def test_old_three_column_delta_schema_migrates(tmp_path):
    """旧三列 trace_delta 的库打开后必须能正常发布（评审实测 OperationalError）。"""
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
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
    """)
    con.close()
    store = SQLiteTraceStore(db)  # _migrate 应补 manifest_id 列
    rec = run_and_record(str(FIXTURE), python=sys.executable)
    store.put_snapshot(rec)  # 不应再报 4 values supplied
    store.close()


def test_retry_does_not_create_lineage_cycle(tmp_path):
    """重试旧 manifest：parent 不被改写为后代，checkpoint 不丢失，不成环。"""
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
    )
    store = SQLiteTraceStore(tmp_path / "t.db")
    rec = run_and_record(str(FIXTURE), python=sys.executable)
    store.put_snapshot(rec)
    m1 = store.con.execute(
        "SELECT manifest_id, parent_commit, is_checkpoint FROM manifests"
    ).fetchone()
    store.put_snapshot(rec)  # 重试同一执行
    m1_after = store.con.execute(
        "SELECT manifest_id, parent_commit, is_checkpoint FROM manifests"
    ).fetchone()
    assert m1_after == m1, f"retry changed lineage: {m1} -> {m1_after} (cycle/checkpoint loss)"
    store.close()
