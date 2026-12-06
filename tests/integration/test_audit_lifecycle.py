"""Round-5 review tests: production audit lifecycle, pending exclusion,
canary population consistency, numerical fallbacks."""

import subprocess
import sys
import time
from pathlib import Path

import pytest

from tbs.recorder.runner import run_and_record
from tbs.store.db import SQLiteTraceStore

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
    )
    s = SQLiteTraceStore(tmp_path_factory.mktemp("r5") / "t.db")
    s.put_snapshot(run_and_record(str(FIXTURE), python=sys.executable))
    yield s
    s.close()


def test_production_lifecycle_produces_training_rows(store):
    """评审 #1：create_audit -> put_outcomes -> finalize_audit 之后，
    标签窗口必须包含当前运行结果（此前上界停留在 create 时刻）。"""
    from tbs.predict.features import build_dataset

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
    # 定稿后 recorded_at >= outcomes 时间：标签窗口正确
    X, _y, _meta = build_dataset(store, str(FIXTURE))
    assert len(X) > 0, "production lifecycle produced zero training rows"


def test_pending_audit_not_counted_as_clean(store):
    """评审 #2：pending（崩溃）审计不得计入 CP 分母。"""
    n0, w0, t0 = store.audit_summary()
    aid = store.create_audit("crash", "a..b", "a", "crash", prediction_time=time.time())
    n1, w1, t1 = store.audit_summary()
    assert (n1, w1, t1) == (n0, w0, t0), "pending audit counted as clean audit"
    store.finalize_audit(aid, False, 5, 0, [], [])
    n2, _, _ = store.audit_summary()
    assert n2 == n0 + 1, "finalized audit must enter the denominator"


def test_canary_coverage_same_population(store):
    """评审 #4：覆盖率分子必须是当前全集中的测试（不超过 100%）。"""
    store.log_canaries("cX", ["deleted_test", "also_gone"])
    ever, total = store.canary_coverage("mainhash")
    assert ever <= total
    # 当前全集存在时，已删除的测试不计入分子
    snap = store.nearest_snapshot(str(FIXTURE), "main")
    ever2, total2 = store.canary_coverage(snap.commit)
    assert ever2 == 0 and total2 > 0


def test_canary_numerical_edges():
    """评审 #5：无 SciPy 也不得有 log(0)；Wilson 尊重 alpha。"""
    from tbs.report.stats import canary_detection_probability, recall_lower_bound

    assert canary_detection_probability(10, 10, 1) == 1.0
    assert canary_detection_probability(1000, 1, 50) == pytest.approx(0.05, abs=1e-6)
    assert canary_detection_probability(1000, 1, 0) == 0.0
    a05 = recall_lower_bound(36, 36, alpha=0.05)
    a10 = recall_lower_bound(36, 36, alpha=0.10)
    assert a10 > a05, "larger alpha must give a less conservative (higher) bound"
