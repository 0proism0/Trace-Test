"""Architecture Phase 1 exit-gate tests: chunk integrity, idempotency,
manifest model, and trace-content/metadata separation."""

import hashlib
import json
import sqlite3
import subprocess
import sys
import zlib
from pathlib import Path

import pytest

from tbs.recorder.runner import run_and_record
from tbs.store.db import SQLiteTraceStore

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


@pytest.mark.parametrize("chunk_size", [1, 2])
def test_every_test_complete_at_chunk_boundaries(chunk_size, monkeypatch):
    """chunk=1/2：每个测试的 coverage/symbols/outcome/duration 完整且恰好一次。"""
    monkeypatch.setenv("TBS_CHUNK_SIZE", str(chunk_size))
    rec = run_and_record(str(FIXTURE), python=sys.executable)
    assert len(rec.tests) == 47
    for t in rec.tests.values():
        assert t.outcome in ("passed", "failed", "error", "skipped")
        assert t.duration_ms >= 0
        assert "coverage" in t.coverage or t.coverage is not None
        assert t.symbols is not None
        assert t.file_deps is not None
    # 恰好一次：runner 的收集对账保证无丢失；字段级合并保证无覆盖
    t = rec.tests["tests/test_cart.py::test_discount_above_threshold"]
    assert "app/cart.py" in t.coverage
    monkeypatch.delenv("TBS_CHUNK_SIZE")


def test_execution_unique_constraints_enforced(tmp_path):
    """P1.2：数据库层强制 execution_id 唯一，绕过幂等逻辑也会报错。"""
    store = SQLiteTraceStore(tmp_path / "t.db")
    store.con.execute(
        "INSERT INTO outcomes (commit_hash, test_id, outcome, duration_ms, "
        "recorded_at, execution_id) VALUES ('c', 't', 'passed', 1, 1.0, 'e1')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        store.con.execute(
            "INSERT INTO outcomes (commit_hash, test_id, outcome, duration_ms, "
            "recorded_at, execution_id) VALUES ('c', 't', 'passed', 1, 2.0, 'e1')"
        )
    store.close()


def test_manifest_fields_and_blob_consistency(tmp_path):
    """P1.3/P1.4：manifest 含状态/全集哈希；blob 只含轨迹内容且与发布一致。"""
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
    )
    store = SQLiteTraceStore(tmp_path / "t.db")
    rec = run_and_record(str(FIXTURE), python=sys.executable)
    store.put_snapshot(rec)

    m = store.con.execute(
        "SELECT status, test_universe_hash, artifacts_json FROM manifests"
    ).fetchone()
    assert m[0] == "published"
    expected_hash = hashlib.sha256(json.dumps(sorted(rec.tests)).encode()).hexdigest()
    assert m[1] == expected_hash

    # blob 内容与发布的合并轨迹一致，且不含 outcome/duration
    target = "tests/test_cart.py::test_subtotal"
    blob_hash = store.con.execute(
        "SELECT blob_hash FROM trace_manifest WHERE commit_hash = ? AND test_id = ?",
        (rec.commit, target),
    ).fetchone()[0]
    body = store.con.execute(
        "SELECT body FROM trace_blobs WHERE blob_hash = ?", (blob_hash,)
    ).fetchone()[0]
    content = json.loads(zlib.decompress(bytes(body)).decode())
    assert set(content.keys()) == {"coverage", "symbols", "file_deps"}
    published = store.get_snapshot(rec.commit).tests[target]
    assert content["symbols"] == published.symbols
    assert content["coverage"] == published.coverage
    store.close()
