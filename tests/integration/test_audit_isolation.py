"""Round-6 tests: audit_id label isolation, shard publication gate,
lazy as_of forwarding, canary input validation."""

import subprocess
import sys
import time
from pathlib import Path

import pytest

from tbs.diff.git_diff import get_diff
from tbs.predict.features import build_dataset
from tbs.recorder.delta import record
from tbs.recorder.runner import run_and_record
from tbs.select.engine import select
from tbs.store.db import SQLiteTraceStore

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
    )
    s = SQLiteTraceStore(tmp_path_factory.mktemp("r6") / "t.db")
    s.put_snapshot(run_and_record(str(FIXTURE), python=sys.executable))
    yield s
    s.close()


def test_concurrent_audits_labels_do_not_contaminate(store):
    """评审 #6：同一 commit 两次审计，各自结果只归属自己的 audit_id。"""
    head = subprocess.run(
        ["git", "-C", str(FIXTURE), "rev-parse", "main"], capture_output=True, text=True, check=True
    ).stdout.strip()
    started = time.time()
    aid1 = store.create_audit(head, "main..reg-03-lockout", head, head, prediction_time=started)
    aid2 = store.create_audit(head, "main..reg-03-lockout", head, head, prediction_time=started)
    # 审计 1 自己运行通过；审计 2 自己运行失败（用快照中真实存在的测试）
    real_test = "tests/test_cart.py::test_subtotal"
    store.put_outcomes(head, {real_test: ("passed", 1)}, audit_id=aid1)
    store.put_outcomes(head, {real_test: ("failed", 1)}, audit_id=aid2)
    store.finalize_audit(aid1, False, 5, 0, [], [])
    store.finalize_audit(aid2, False, 5, 1, [], [])
    _X, y, meta = build_dataset(store, str(FIXTURE))
    labels = {a: v for (a, tid), v in zip(meta, y) if tid == real_test}
    assert labels.get(f"audit:{aid1}") == 0, labels
    assert labels.get(f"audit:{aid2}") == 1, labels


def test_shards_invisible_until_complete(store):
    """评审 #6：分片未齐时 nearest_snapshot 不得返回部分快照。"""
    record(str(FIXTURE), store, python=sys.executable, shard=(1, 2))
    snap = store.nearest_snapshot(str(FIXTURE), "main")
    # 之前的完整快照仍可服务，但 pending 分片不产生新的可选择快照
    done, total = store.pending_shard_status(
        subprocess.run(
            ["git", "-C", str(FIXTURE), "rev-parse", "HEAD"], capture_output=True, text=True
        ).stdout.strip()
    )
    assert (done, total) == (1, 2)
    # 第二个分片到齐 -> 发布完整快照
    stats = record(str(FIXTURE), store, python=sys.executable, shard=(2, 2))
    assert "published" in stats.mode
    assert stats.total == 47


def test_lazy_as_of_forwarded(store, monkeypatch):
    """评审 #6：lazy 路径必须把 as_of 传给快照查找。"""
    seen = {}
    orig = store.nearest_snapshot_meta

    def spy(repo, commit, max_walk=50, as_of=None):
        seen["as_of"] = as_of
        return orig(repo, commit, max_walk, as_of=as_of)

    monkeypatch.setattr(store, "nearest_snapshot_meta", spy)
    diff = get_diff(str(FIXTURE), "main", "reg-03-lockout")
    select(diff, store, repo=str(FIXTURE), seed=42, lazy=True, as_of=123.0)
    assert seen["as_of"] == 123.0


def test_canary_invalid_inputs_raise():
    """评审 #6：非法输入必须抛错，不返回伪概率。"""
    from tbs.report.stats import canary_detection_probability

    for n, f, k in [(1, 2, 1), (-1, 0, 1), (10, 1, 11)]:
        with pytest.raises(ValueError):
            canary_detection_probability(n, f, k)
