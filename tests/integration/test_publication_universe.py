"""Round-9 test: final shard publication must not reintroduce deleted tests."""

import subprocess
import sys
from pathlib import Path

from tbs.recorder.delta import record
from tbs.recorder.runner import TestTrace, run_and_record
from tbs.store.db import SQLiteTraceStore

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


def test_publication_universe_equals_validated_manifest(tmp_path):
    """旧快照含一个已删除测试；新分片只执行现存测试；发布后全集必须
    恰好等于通过校验的清单，已删除测试不得复活。"""
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
    )
    store = SQLiteTraceStore(tmp_path / "t.db")
    rec = run_and_record(str(FIXTURE), python=sys.executable)
    # 旧快照额外包含一个“已删除”的测试
    rec.tests["tests/test_ghost.py::test_deleted"] = TestTrace(
        test_id="tests/test_ghost.py::test_deleted", outcome="passed", duration_ms=1
    )
    store.put_snapshot(rec)
    assert len(store.all_tests(rec.commit)) == 48

    # 新执行：完整两片（现存 47 个测试），发布后全集必须仍为 47
    stats = record(str(FIXTURE), store, python=sys.executable, shard=(1, 2))
    assert "pending" in stats.mode
    stats = record(str(FIXTURE), store, python=sys.executable, shard=(2, 2))
    assert "published" in stats.mode
    published = store.all_tests(rec.commit)
    assert len(published) == 47, f"deleted test reintroduced: published={len(published)}"
    assert "tests/test_ghost.py::test_deleted" not in published
    store.close()
