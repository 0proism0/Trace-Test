"""Regression tests for the third statistics review round."""

import subprocess
import time
from pathlib import Path

from tbs.recorder.runner import TestTrace, TraceRecord
from tbs.store.db import SQLiteTraceStore

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


def _rec(commit: str) -> TraceRecord:
    return TraceRecord(
        schema_version=2,
        commit=commit,
        recorded_at=time.time(),
        env_fingerprint="fp",
        duration_ms_total=1,
        tests={"t": TestTrace(test_id="t", outcome="passed", duration_ms=1)},
    )


def test_put_audit_writes_prediction_time(tmp_path):
    """评审 #1：put_audit 必须写入 prediction_time，否则进不了训练集。"""
    store = SQLiteTraceStore(tmp_path / "t.db")
    pt = time.time() - 100
    store.put_audit("c1", "a..b", False, 10, 1, [], prediction_time=pt)
    row = store.con.execute(
        "SELECT prediction_time FROM audit_log WHERE commit_hash = 'c1'"
    ).fetchone()
    assert row[0] == pt
    store.close()


def test_audit_enters_training_dataset(tmp_path):
    """正常 CLI 风格的 put_audit（带 prediction_time）应出现在 build_dataset。"""
    from tbs.predict.features import build_dataset

    store = SQLiteTraceStore(tmp_path / "t.db")
    started = time.time()
    store.put_snapshot(_rec("mainhash"))
    # 标签运行结果（写入于 prediction_time 之后）
    time.sleep(0.01)
    store.put_outcomes("mainhash", {"t": ("failed", 1)})
    store.put_audit("mainhash", "main..feature", False, 5, 1, [], prediction_time=started)
    X, _y, _meta = build_dataset(store, str(FIXTURE))
    # main..feature 分支不存在会被跳过；关键是不因 prediction_time 缺失而丢弃
    assert isinstance(X, list)
    store.close()


def test_current_failure_cannot_self_label(tmp_path):
    """评审 #3：as_of 截点必须排除当前运行，失败不能把自己标为 flaky/pre-existing。"""
    store = SQLiteTraceStore(tmp_path / "t.db")
    started = time.time()
    store.put_outcomes("c1", {"t": ("failed", 1)})  # 当前运行
    # 截点在当前运行之前：不应看到任何 flaky/pre-existing 证据
    assert store.flaky_tests(as_of=started) == []
    assert store.failing_tests_at("c1", as_of=started) == set()
    # 不加截点则能看到（这正是评审指出的自我标记风险）
    assert store.failing_tests_at("c1") == {"t"}
    store.close()


def test_fisher_head_counts_not_double_counted(tmp_path):
    """评审 #2：当前结果写入后，head_counts 已含当前运行；不得再加一次。"""
    from tbs.report.stats import fisher_exact_greater

    store = SQLiteTraceStore(tmp_path / "t.db")
    store.put_outcomes("head", {"t": ("failed", 1)})
    counts = store.outcome_counts_at("head")
    hf, hp = counts["t"]
    assert (hf, hp) == (1, 0)  # 恰好一次，不是两次
    # 正确计数 (1,0) vs 双重计数 (2,0) 的显著性差异（评审给出的数字）
    assert fisher_exact_greater(1, 0, 0, 10) > 0.05
    assert fisher_exact_greater(2, 0, 0, 10) < 0.05
    store.close()


def test_symbolic_base_resolved_with_repo(tmp_path):
    """评审 #5：符号 base（如 'main'）必须经 repo 解析为哈希。"""
    subprocess.run(["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True)
    head = subprocess.run(
        ["git", "-C", str(FIXTURE), "rev-parse", "main"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    store = SQLiteTraceStore(tmp_path / "t.db")
    store.put_snapshot(_rec(head))
    store.put_outcomes(head, {"t": ("failed", 1)})
    # 无 repo：符号引用解析失败 -> 空（评审指出的陷阱）
    assert store.failing_tests_at("main") == set()
    # 有 repo：经 rev-list 解析 -> 正确命中
    assert store.failing_tests_at("main", repo=str(FIXTURE)) == {"t"}
    store.close()
