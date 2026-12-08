"""Round-12 tests: chunk-boundary coverage and full retry idempotency
(stability + snapshot versions included)."""

import subprocess
import sys
from pathlib import Path

from tbs.recorder.runner import run_and_record
from tbs.store.db import SQLiteTraceStore

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


def test_chunk_size_one_keeps_coverage(monkeypatch):
    """评审 #12：chunk=1 时每个测试的 coverage 不得丢失。"""
    monkeypatch.setenv("TBS_CHUNK_SIZE", "1")
    rec = run_and_record(str(FIXTURE), python=sys.executable)
    t = rec.tests["tests/test_cart.py::test_discount_above_threshold"]
    assert t.coverage, "chunk-boundary trace lost"
    assert "app/cart.py" in t.coverage
    monkeypatch.delenv("TBS_CHUNK_SIZE")


def test_retry_idempotent_on_all_evidence(tmp_path):
    """同一 TraceRecord 重试：outcomes/raw runs/stability/版本均不翻倍。"""
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
    )
    store = SQLiteTraceStore(tmp_path / "t.db")
    rec = run_and_record(str(FIXTURE), python=sys.executable)
    store.put_snapshot(rec)
    store.put_snapshot(rec)  # 重试同一执行
    assert store.con.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0] == 47
    assert store.con.execute("SELECT COUNT(*) FROM trace_runs").fetchone()[0] == 47
    assert {r[1] for r in store.volatility(rec.commit)} == {1}
    assert store.con.execute("SELECT COUNT(*) FROM snapshot_versions").fetchone()[0] == 1
    store.close()
