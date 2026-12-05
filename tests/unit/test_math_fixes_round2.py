"""Regression tests for the second statistics review round."""

import time

from tbs.predict.model import LogisticModel
from tbs.recorder.runner import TestTrace, TraceRecord
from tbs.report.stats import clopper_pearson_upper
from tbs.store.db import SQLiteTraceStore


def test_clopper_pearson_all_audits_with_misses_does_not_crash():
    assert clopper_pearson_upper(1, 1) == 1.0
    assert clopper_pearson_upper(5, 5) == 1.0
    # near-edge inputs still return a probability
    assert 0.0 < clopper_pearson_upper(0, 1) < 1.0


def test_pos_weight_all_positive_training_still_learns():
    """评审 #5：没有负样本时 pos_weight 必须为 1.0，否则权重恒零。"""
    m = LogisticModel(1, ["x"])
    X = [[float(i)] for i in range(1, 21)]
    y = [1] * 20  # 全正样本
    m.fit(X, y)
    assert any(w != 0.0 for w in m.weights)
    # 输出应显著高于 0.5（模型确实学到了正类）
    assert m.predict_proba([20.0]) > 0.5


def _rec(commit: str, outcome: str = "passed") -> TraceRecord:
    return TraceRecord(
        schema_version=2,
        commit=commit,
        recorded_at=time.time(),
        env_fingerprint="fp",
        duration_ms_total=1,
        tests={
            "t": TestTrace(test_id="t", outcome=outcome, duration_ms=1, symbols={"a.py": ["f"]})
        },
    )


def test_inherited_snapshot_is_not_execution_evidence(tmp_path):
    """评审 #6：executed=set() 的快照不得增加 trace_runs/stability/outcomes。"""
    store = SQLiteTraceStore(tmp_path / "t.db")
    store.put_snapshot(_rec("c1"))
    runs_before = store.con.execute("SELECT COUNT(*) FROM trace_runs").fetchone()[0]
    stab_before = store.con.execute("SELECT runs FROM test_stability").fetchone()[0]
    out_before = store.con.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0]
    store.put_snapshot(_rec("c1"), executed=set())  # 继承，不是新执行
    assert store.con.execute("SELECT COUNT(*) FROM trace_runs").fetchone()[0] == runs_before
    assert store.con.execute("SELECT runs FROM test_stability").fetchone()[0] == stab_before
    assert store.con.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0] == out_before
    store.close()


def test_partial_execution_subset(tmp_path):
    """delta 合并快照：只有 fresh 子集计入运行证据。"""
    store = SQLiteTraceStore(tmp_path / "t.db")
    rec = _rec("c1")
    rec.tests["t2"] = TestTrace(test_id="t2", outcome="passed", duration_ms=1)
    store.put_snapshot(rec, executed={"t2"})
    ids = {r[0] for r in store.con.execute("SELECT DISTINCT test_id FROM trace_runs")}
    assert ids == {"t2"}
    outcomes_ids = {r[0] for r in store.con.execute("SELECT DISTINCT test_id FROM outcomes")}
    assert outcomes_ids == {"t2"}
    store.close()
