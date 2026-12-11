"""Round-14 test: delta reconstruction is immutable per manifest_id —
older generations never inherit newer generations' values."""

import subprocess
import sys
from pathlib import Path

from tbs.recorder.runner import run_and_record
from tbs.store.db import SQLiteTraceStore

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


def test_older_generation_reconstruction_is_immutable(tmp_path):
    """三代际场景：m2 的重构必须等于 m2 自己的条目，不能应用 m3 的值。"""
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
    )
    store = SQLiteTraceStore(tmp_path / "t.db")

    rec1 = run_and_record(str(FIXTURE), python=sys.executable)
    store.put_snapshot(rec1)  # m1: f
    mid1 = store.con.execute(
        "SELECT manifest_id FROM manifests ORDER BY created_at LIMIT 1"
    ).fetchone()[0]
    m1 = store.reconstruct_manifest(mid1)

    # m2: f ∪ g（给现存测试加一个新符号）
    rec2 = run_and_record(str(FIXTURE), python=sys.executable)
    target = "tests/test_cart.py::test_subtotal"
    rec2.tests[target].symbols["app/cart.py"] = ["subtotal", "g_helper"]
    store.put_snapshot(rec2)
    mid2 = store.con.execute(
        "SELECT manifest_id FROM manifests ORDER BY created_at DESC LIMIT 1 OFFSET 0"
    ).fetchone()[0]
    m2 = store.reconstruct_manifest(mid2)

    # m3: f ∪ g ∪ h（再加一个符号）
    rec3 = run_and_record(str(FIXTURE), python=sys.executable)
    rec3.tests[target].symbols["app/cart.py"] = ["subtotal", "g_helper", "h_helper"]
    store.put_snapshot(rec3)

    # m2 的重构：其符号集合 == m2 自己的条目，不含 m3 的 h_helper
    reconstructed_m2 = store.reconstruct_manifest(mid2)
    assert reconstructed_m2 == m2, (
        "older generation m2 inherited m3's values (delta keyed by commit, not manifest)"
    )
    assert "h_helper" not in store.reconstruct_manifest(mid1)
    store.close()
