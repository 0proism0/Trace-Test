"""Round-10: full recording must satisfy the same universe invariant as
shard publication — deleted tests never resurrect; repeat-recording still
unions traces of still-existing tests."""

import subprocess
import sys
from pathlib import Path

from tbs.recorder.runner import TestTrace, run_and_record
from tbs.store.db import SQLiteTraceStore

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


def test_full_recording_does_not_resurrect_deleted_tests(tmp_path):
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
    )
    store = SQLiteTraceStore(tmp_path / "t.db")
    old = run_and_record(str(FIXTURE), python=sys.executable)
    ghost = "tests/test_ghost.py::test_deleted"
    old.tests[ghost] = TestTrace(test_id=ghost, outcome="passed", duration_ms=1)
    store.put_snapshot(old)
    assert len(store.all_tests(old.commit)) == 48

    # 普通全量录制（merge_existing 默认 True）：新鲜全集为 47，幽灵消失
    fresh = run_and_record(str(FIXTURE), python=sys.executable)
    store.put_snapshot(fresh)
    universe = store.all_tests(fresh.commit)
    assert len(universe) == 47
    assert ghost not in universe
    store.close()


def test_repeat_recording_still_unions_existing_test_traces(tmp_path):
    """同一 commit 重复录制：仍存在测试的轨迹取并集（稳定性语义不变）。"""
    from tbs.recorder.runner import TraceRecord

    def rec(symbols, run_id):
        return TraceRecord(
            schema_version=2,
            commit="c1",
            recorded_at=1.0,
            env_fingerprint="fp",
            duration_ms_total=1,
            run_id=run_id,
            tests={
                "t": TestTrace(
                    test_id="t", outcome="passed", duration_ms=1, symbols={"a.py": symbols}
                )
            },
        )

    store = SQLiteTraceStore(tmp_path / "t.db")
    store.put_snapshot(rec(["f"], "run-1"))
    store.put_snapshot(rec(["f", "g"], "run-2"))
    snap = store.get_snapshot("c1")
    assert snap.tests["t"].symbols["a.py"] == ["f", "g"]
    store.close()
