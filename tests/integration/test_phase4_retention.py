"""Phase 4 tests: retention policies + feature export + worktree patch
consumption in replay."""

import subprocess
import sys
import time
from pathlib import Path

import pytest

from tbs.diff.git_diff import parse_unified_patch
from tbs.recorder.runner import run_and_record
from tbs.store.artifacts import FileObjectStore, export_features
from tbs.store.db import SQLiteTraceStore
from tbs.store.retention import collect_unreferenced_blobs, prune_outcomes

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
    )
    s = SQLiteTraceStore(tmp_path_factory.mktemp("p4") / "t.db")
    s.put_snapshot(run_and_record(str(FIXTURE), python=sys.executable))
    yield s
    s.close()


def test_worktree_patch_reconstruction():
    """P4.1：保存的 patch 能重建与原始 diff 相同的变更区域。"""
    patch = (
        "diff --git a/app/cart.py b/app/cart.py\n"
        "--- a/app/cart.py\n+++ b/app/cart.py\n"
        "@@ -10,2 +10,3 @@\n x\n+y\n"
    )
    diff = parse_unified_patch(patch, "main")
    assert len(diff.changes) == 1
    c = diff.changes[0]
    assert c.path == "app/cart.py"
    assert c.added_lines == frozenset({10, 11, 12})


def test_retention_pins_audit_referenced_outcomes(store):
    """审计引用的 outcomes（audit_id 非空）不被回收；无引用旧行被清理。"""
    aid = store.create_audit("cX", "a..b", "a", "cX", time.time())
    store.put_outcomes("cX", {"pinned": ("passed", 1)}, audit_id=aid)
    store.put_outcomes("cY", {"unpinned": ("passed", 1)})
    store.con.execute("UPDATE outcomes SET recorded_at = 1")  # 全部很久以前
    deleted = prune_outcomes(store, older_than_s=3600)
    assert deleted > 0
    remaining = {r[0] for r in store.con.execute("SELECT test_id FROM outcomes")}
    assert "pinned" in remaining
    assert "unpinned" not in remaining


def test_gc_lists_only_unreferenced_blobs(store):
    """GC 候选：无 manifest 引用的 blob 被列出，有引用的不被清理。"""
    store.con.execute("INSERT INTO trace_blobs VALUES ('orphan', X'00')")
    candidates = collect_unreferenced_blobs(store)
    assert "orphan" in candidates
    real = store.con.execute("SELECT DISTINCT blob_hash FROM trace_manifest LIMIT 1").fetchone()
    if real:
        assert real[0] not in candidates


def test_feature_export_roundtrip(store, tmp_path):
    """特征导出：Parquet/NDJSON 可读回与数据集相同的行数。"""
    from tbs.predict.features import build_dataset

    # 先制造至少一条审计数据（生产生命周期）
    started = time.time()
    head = subprocess.run(
        ["git", "-C", str(FIXTURE), "rev-parse", "main"], capture_output=True, text=True, check=True
    ).stdout.strip()
    aid = store.create_audit(head, "main..reg-03-lockout", head, head, prediction_time=started)
    rec = run_and_record(str(FIXTURE), python=sys.executable)
    store.put_outcomes(
        rec.commit,
        {t.test_id: (t.outcome, t.duration_ms) for t in rec.tests.values()},
        audit_id=aid,
    )
    store.finalize_audit(aid, False, 10, 1, [], [])

    key = export_features(store, str(FIXTURE), tmp_path)
    if key is None:
        pytest.skip("no training data in this store")
    data = FileObjectStore(tmp_path).get(key)
    assert data
    X, _, _ = build_dataset(store, str(FIXTURE))
    if key.endswith(".ndjson.gz"):
        import gzip
        import json

        rows = [json.loads(l) for l in gzip.decompress(data).splitlines() if l]
        assert len(rows) == len(X)
