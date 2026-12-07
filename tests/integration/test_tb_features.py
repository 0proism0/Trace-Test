"""TB-stage tests: streaming chunks, content-addressed dedup, execution-id
idempotency, pending pruning, and the round-11 unified shard invariant."""

import subprocess
import sys
from pathlib import Path

import pytest

from tbs.recorder.delta import record
from tbs.recorder.runner import TestTrace, run_and_record
from tbs.store.db import SQLiteTraceStore

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
    )
    s = SQLiteTraceStore(tmp_path_factory.mktemp("tb") / "t.db")
    yield s
    s.close()


def test_streaming_recorder_writes_bounded_chunks(tmp_path, monkeypatch):
    """流式录制：小块阈值下产生多个 chunk 文件，合并后测试完整。"""
    monkeypatch.setenv("TBS_CHUNK_SIZE", "10")
    rec = run_and_record(str(FIXTURE), python=sys.executable)
    assert len(rec.tests) == 47
    chunks = list((FIXTURE / ".tbs" / "runs").rglob("chunk-*.json"))
    assert len(chunks) > 1, "expected multiple bounded chunks"
    monkeypatch.delenv("TBS_CHUNK_SIZE")


def test_content_addressed_blobs_not_rewritten(tmp_path):
    """内容寻址：重复录制同一记录，blob 数不增长（不变轨迹零重写）。"""
    store = SQLiteTraceStore(tmp_path / "t.db")
    rec = run_and_record(str(FIXTURE), python=sys.executable)
    store.put_snapshot(rec)
    n1 = store.con.execute("SELECT COUNT(*) FROM trace_blobs").fetchone()[0]
    store.put_snapshot(rec)  # 重试/重复：内容不变
    n2 = store.con.execute("SELECT COUNT(*) FROM trace_blobs").fetchone()[0]
    assert n1 == n2 and n1 > 0
    manifest = store.con.execute(
        "SELECT COUNT(*) FROM trace_manifest WHERE commit_hash = ?", (rec.commit,)
    ).fetchone()[0]
    assert manifest == 47
    store.close()


def test_execution_id_retry_idempotent(tmp_path):
    """同一 TraceRecord（同 run_id）重试：outcomes 与 trace_runs 不翻倍。"""
    store = SQLiteTraceStore(tmp_path / "t.db")
    rec = run_and_record(str(FIXTURE), python=sys.executable)
    assert rec.run_id
    store.put_snapshot(rec)
    o1 = store.con.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0]
    r1 = store.con.execute("SELECT COUNT(*) FROM trace_runs").fetchone()[0]
    store.put_snapshot(rec)  # 同一执行重试
    o2 = store.con.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0]
    r2 = store.con.execute("SELECT COUNT(*) FROM trace_runs").fetchone()[0]
    assert (o1, r1) == (o2, r2)
    store.close()


def test_prune_pending_removes_stale_plans(tmp_path):
    store = SQLiteTraceStore(tmp_path / "t.db")
    rec = run_and_record(str(FIXTURE), python=sys.executable)
    store.merge_pending_shard(rec, 1, 2, manifest=sorted(rec.tests))
    store.con.execute("UPDATE pending_snapshots SET updated_at = 1")  # 很久以前
    assert store.prune_pending(older_than_s=3600) == 1
    store.close()


def test_shard_publication_unified_invariant(tmp_path):
    """评审 #11：发布全集 = 新鲜全集，且存活测试轨迹 = 旧 ∪ 新。"""
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
    )
    store = SQLiteTraceStore(tmp_path / "t.db")
    rec = run_and_record(str(FIXTURE), python=sys.executable)
    # 旧快照：幽灵测试 + 给现存测试一个额外的旧符号
    ghost = "tests/test_ghost.py::test_deleted"
    rec.tests[ghost] = TestTrace(test_id=ghost, outcome="passed", duration_ms=1)
    target = "tests/test_cart.py::test_subtotal"
    rec.tests[target].symbols["app/cart.py"] = ["subtotal", "old_helper"]
    store.put_snapshot(rec)

    record(str(FIXTURE), store, python=sys.executable, shard=(1, 2))
    stats = record(str(FIXTURE), store, python=sys.executable, shard=(2, 2))
    assert "published" in stats.mode
    published = store.get_snapshot(rec.commit)
    assert ghost not in published.tests
    assert len(published.tests) == 47
    assert "old_helper" in published.tests[target].symbols["app/cart.py"], (
        "surviving test lost its old trace (under-selection risk)"
    )
    store.close()
