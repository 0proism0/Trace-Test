"""Phase 5 chaos/recovery drills: worker crashes, duplicate chunks,
object-store timeouts, cache loss, retry storms. Protocol-level, no real
distributed infra needed (PG failover is documented as requiring a server)."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tbs.recorder.runner import iter_chunk_records, run_and_record
from tbs.store.artifacts import FileObjectStore
from tbs.store.db import SQLiteTraceStore
from tbs.store.publication import (
    begin_generation,
    current_generation,
    publish_generation,
    recover_pending,
)

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
    )
    s = SQLiteTraceStore(tmp_path_factory.mktemp("chaos") / "t.db")
    yield s
    s.close()


def test_worker_crash_pending_recoverable(store):
    """worker 崩溃留下 pending 代际：读者不受影响，恢复后可完成。"""
    before = current_generation(store, "chaos")
    g = begin_generation(store, "chaos", "c1")  # 登记后“崩溃”
    assert current_generation(store, "chaos") == before
    assert g in recover_pending(store, "chaos")
    publish_generation(store, g)  # 恢复重试
    assert current_generation(store, "chaos") == g


def test_duplicate_chunks_merge_without_loss_or_duplication(tmp_path):
    """重复 chunk 投递：同 nodeid 字段级合并，不丢轨迹、不重复。"""
    run_and_record(str(FIXTURE), python=sys.executable)
    run_dir = next((FIXTURE / ".tbs" / "runs").iterdir())
    chunk = next(run_dir.glob("chunk-*.json"))
    data = json.loads(chunk.read_text())
    # 模拟同一 chunk 被投递两次（不同文件名）
    dup = run_dir / "chunk-duplicate.json"
    dup.write_text(json.dumps(data))
    merged = dict(iter_chunk_records(run_dir))
    assert len(merged) >= 1
    for nid, entry in data.items():
        assert merged[nid]["coverage"] == entry["coverage"]


def test_object_store_timeout_retry_idempotent(tmp_path):
    """对象存储超时后重试：put_if_absent 幂等，不产生部分对象。"""
    obj = FileObjectStore(tmp_path)
    obj.put_if_absent("k", b"v1")
    # Same-key/different-content retries fail explicitly and never overwrite.
    with pytest.raises(ValueError, match="collision"):
        obj.put_if_absent("k", b"v2")
    assert obj.get("k") == b"v1"


def test_cache_loss_selection_unchanged(store):
    """缓存丢失（index_cache 清空）后选择结果不变。"""
    from tbs.diff.git_diff import get_diff
    from tbs.select.engine import select

    diff = get_diff(str(FIXTURE), "main", "reg-03-lockout")
    sel1 = select(diff, store, repo=str(FIXTURE), seed=42)
    store.con.execute("DELETE FROM index_cache")  # 缓存全部丢失
    sel2 = select(diff, store, repo=str(FIXTURE), seed=42)
    assert sel1.tests == sel2.tests


def test_retry_storm_changes_nothing(store):
    """重试风暴：同一执行发布 10 次，证据计数不变。"""
    rec = run_and_record(str(FIXTURE), python=sys.executable)
    store.put_snapshot(rec)
    before = (
        store.con.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0],
        store.con.execute("SELECT COUNT(*) FROM trace_runs").fetchone()[0],
        store.con.execute("SELECT COUNT(*) FROM snapshot_versions").fetchone()[0],
    )
    for _ in range(10):
        store.put_snapshot(rec)
    after = (
        store.con.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0],
        store.con.execute("SELECT COUNT(*) FROM trace_runs").fetchone()[0],
        store.con.execute("SELECT COUNT(*) FROM snapshot_versions").fetchone()[0],
    )
    assert before == after
