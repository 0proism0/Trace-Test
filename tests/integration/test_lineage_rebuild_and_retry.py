"""Round-16 tests: table rebuild for old schemas + retry-after-descendants."""

import sqlite3
import subprocess
import sys
from pathlib import Path

from tbs.recorder.runner import run_and_record
from tbs.store.db import SQLiteTraceStore

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


def test_old_table_rebuild_preserves_column_mapping(tmp_path):
    """旧表重建必须保留列映射：新插入的 4 值不能写错列。"""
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
    store = SQLiteTraceStore(db)
    rec = run_and_record(str(FIXTURE), python=sys.executable)
    store.put_snapshot(rec)
    # 重建后的 delta 行：(manifest_id, commit_hash, test_id, blob_hash) 各就各位
    row = store.con.execute(
        "SELECT manifest_id, commit_hash, test_id, blob_hash FROM trace_delta LIMIT 1"
    ).fetchone()
    if row:
        assert row[1] == rec.commit, f"commit written into wrong column: {row}"
        assert row[2].startswith("tests/"), f"test_id written into wrong column: {row}"
        assert len(row[3]) == 64, f"blob_hash written into wrong column: {row}"
    store.close()


def test_retry_after_descendants_no_cycle(tmp_path):
    """已有后代时重试旧 manifest：parent/checkpoint 不被改写，不成环。"""
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
    )
    store = SQLiteTraceStore(tmp_path / "t.db")
    rec = run_and_record(str(FIXTURE), python=sys.executable)
    store.put_snapshot(rec)  # m1
    rec2 = run_and_record(str(FIXTURE), python=sys.executable)
    store.put_snapshot(rec2)  # m2（后代）
    before = store.con.execute(
        "SELECT manifest_id, parent_commit, is_checkpoint FROM manifests "
        "ORDER BY created_at LIMIT 1"
    ).fetchone()
    store.put_snapshot(rec)  # 重试 m1（已有后代 m2）
    after = store.con.execute(
        "SELECT manifest_id, parent_commit, is_checkpoint FROM manifests "
        "ORDER BY created_at LIMIT 1"
    ).fetchone()
    assert after == before, f"retry after descendants created a cycle: {before} -> {after}"
    store.close()
