"""Architecture Phase 2 gate tests: streaming ingestion, integer interning,
storage deltas, incremental git indexing."""

import subprocess
import sys
from pathlib import Path

import pytest

from tbs.diff.git_diff import get_diff
from tbs.recorder.runner import run_and_record, run_and_stream
from tbs.select.engine import select
from tbs.store.db import SQLiteTraceStore
from tbs.store.interning import (
    pack_ints,
    pack_test_ids,
    unpack_ints,
    unpack_test_ids,
)

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
    )
    s = SQLiteTraceStore(tmp_path_factory.mktemp("p2") / "t.db")
    yield s
    s.close()


def test_stream_ingest_matches_full_record(store):
    """P2.1：流式摄入与整份录制结果一致（选择器行为不变）。"""
    commit, n = run_and_stream(str(FIXTURE), store, python=sys.executable)
    assert n == 47
    snap = store.get_snapshot(commit)  # record_json 为 NULL -> 从 blob 重建
    assert len(snap.tests) == 47
    t = snap.tests["tests/test_cart.py::test_discount_above_threshold"]
    assert "app/cart.py" in t.coverage and t.symbols
    diff = get_diff(str(FIXTURE), "main", "reg-03-lockout")
    sel = select(diff, store, repo=str(FIXTURE), seed=42)
    assert "tests/test_auth.py::test_account_locks_after_max_attempts" in sel.tests


def test_interning_roundtrip_and_compactness(store):
    """P2.2：整型字典往返一致，压缩整型显著小于 JSON 字符串。"""
    ids = [f"tests/test_mod_{i:03d}.py::test_x" for i in range(1000)]
    blob = pack_test_ids(store, "c1", set(ids))
    assert unpack_test_ids(store, "c1", blob) == set(ids)
    import json

    json_size = len(json.dumps(sorted(ids)))
    assert len(blob) < json_size / 4, (len(blob), json_size)
    # varint 往返
    assert unpack_ints(pack_ints([1, 2, 300, 5000])) == [1, 2, 300, 5000]


def test_storage_delta_and_checkpoint_reconstruction(store):
    """P2.3：只记录变化条目；检查点 + delta 链重构等于全量清单。"""
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
    )
    base = run_and_record(str(FIXTURE), python=sys.executable)
    store.put_snapshot(base)
    full0 = dict(
        store.con.execute(
            "SELECT test_id, blob_hash FROM trace_manifest WHERE commit_hash = ?",
            (base.commit,),
        ).fetchall()
    )
    # 第二次录制：同一记录（无变化）-> delta 行应为 0（无重写）
    rec2 = run_and_record(str(FIXTURE), python=sys.executable)
    store.put_snapshot(rec2)
    delta_rows = store.con.execute(
        "SELECT COUNT(*) FROM trace_delta WHERE commit_hash = ?", (rec2.commit,)
    ).fetchone()[0]
    assert delta_rows == 0, "unchanged traces were rewritten as deltas"
    reconstructed = store.reconstruct_manifest(rec2.commit)
    assert reconstructed == full0, "reconstruction != full manifest"


def test_incremental_git_index_reparses_only_changed_blobs(store):
    """P2.4：同一 blob 第二次构建索引时不重解析。"""
    from tbs.diff import imports as imports_mod
    from tbs.diff.imports import build_static_index

    # 全套中其他测试可能已填充进程内 memo；先清空，确保构建真实发生
    imports_mod._INDEX_CACHE.clear()
    head = subprocess.run(
        ["git", "-C", str(FIXTURE), "rev-parse", "main"], capture_output=True, text=True, check=True
    ).stdout.strip()
    build_static_index(str(FIXTURE), head, store=store)
    n1 = store.con.execute("SELECT COUNT(*) FROM blob_analysis").fetchone()[0]
    assert n1 > 0
    # 缓存清空进程内 memo，模拟新进程：全部命中 blob 缓存
    from tbs.diff import imports as imports_mod

    imports_mod._INDEX_CACHE.clear()
    calls = {"n": 0}
    orig = imports_mod._extract_names_and_imports

    def spy(*a, **kw):
        calls["n"] += 1
        return orig(*a, **kw)

    imports_mod._extract_names_and_imports = spy
    build_static_index(str(FIXTURE), head, store=store)
    assert calls["n"] == 0, f"{calls['n']} files re-parsed despite blob cache"
    imports_mod._extract_names_and_imports = orig
