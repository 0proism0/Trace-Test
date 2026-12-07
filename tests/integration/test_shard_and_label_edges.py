"""Round-7 edge-case tests: zero-owned fallback, pending exclusion,
mixed shard plans, duplicate-evidence prevention."""

import subprocess
import sys
import time
from pathlib import Path

import pytest

from tbs.predict.features import build_dataset
from tbs.recorder.delta import record
from tbs.recorder.runner import run_and_record
from tbs.store.db import SQLiteTraceStore

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
    )
    s = SQLiteTraceStore(tmp_path_factory.mktemp("r7") / "t.db")
    s.put_snapshot(run_and_record(str(FIXTURE), python=sys.executable))
    yield s
    s.close()


def test_zero_owned_audit_does_not_inherit_owned_labels(store):
    """评审 #7：无自有结果的审计不得通过时间窗继承其他审计（有主）的标签。"""
    head = subprocess.run(
        ["git", "-C", str(FIXTURE), "rev-parse", "main"], capture_output=True, text=True, check=True
    ).stdout.strip()
    started = time.time()
    real_test = "tests/test_cart.py::test_subtotal"
    aid1 = store.create_audit(head, "main..reg-03-lockout", head, head, prediction_time=started)
    store.put_outcomes(head, {real_test: ("failed", 1)}, audit_id=aid1)
    store.finalize_audit(aid1, False, 5, 1, [], [])
    # 审计 2：有 prediction_time，但没有任何自有 outcomes
    time.sleep(0.01)
    aid2 = store.create_audit(head, "main..reg-03-lockout", head, head, prediction_time=time.time())
    store.finalize_audit(aid2, False, 5, 0, [], [])
    _X, y, meta = build_dataset(store, str(FIXTURE))
    for (group, tid), label in zip(meta, y):
        assert not (group == f"audit:{aid2}" and label == 1), (
            "zero-owned audit inherited another audit's failure label"
        )


def test_pending_audit_excluded_from_training(store):
    """评审 #7：pending 审计（即使带 prediction_time）不得进入训练。"""
    head = subprocess.run(
        ["git", "-C", str(FIXTURE), "rev-parse", "main"], capture_output=True, text=True, check=True
    ).stdout.strip()
    started = time.time()
    aid = store.create_audit(head, "main..reg-11-item-count", head, head, prediction_time=started)
    real_test = "tests/test_cart.py::test_item_count"
    store.put_outcomes(head, {real_test: ("failed", 1)}, audit_id=aid)
    # 不 finalize —— 保持 pending
    _, _, meta = build_dataset(store, str(FIXTURE))
    assert all(g != f"audit:{aid}" for g, _ in meta), "pending audit in training"


def test_mixed_shard_plans_rejected(store):
    """评审 #7：1/3 与 2/2 是不同计划，必须抛错而不是合并发布。"""
    record(str(FIXTURE), store, python=sys.executable, shard=(1, 3))
    with pytest.raises(ValueError, match="mixed shard plans"):
        record(str(FIXTURE), store, python=sys.executable, shard=(2, 2))


def test_publication_does_not_duplicate_execution_evidence(store):
    """评审 #7：每个测试只运行一次，发布后 stability runs 不得翻倍。"""
    # 全新 commit 上的完整 2 分片流程
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "reg-03-lockout"],
        check=True,
        capture_output=True,
    )
    try:
        record(str(FIXTURE), store, python=sys.executable, shard=(1, 2))
        stats = record(str(FIXTURE), store, python=sys.executable, shard=(2, 2))
        assert "published" in stats.mode
        head = subprocess.run(
            ["git", "-C", str(FIXTURE), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        for tid, runs, _ in store.volatility(head):
            assert runs == 1, f"{tid}: runs={runs} (evidence duplicated)"
        runs_count = store.con.execute(
            "SELECT COUNT(*) FROM trace_runs WHERE commit_hash = ?", (head,)
        ).fetchone()[0]
        assert runs_count == 47, f"expected 47 raw runs, got {runs_count}"
    finally:
        subprocess.run(
            ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
        )
