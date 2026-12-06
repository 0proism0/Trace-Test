"""Combined-plan sprint tests: lazy selection parity, audit identity,
canary history, Holm correction, incomplete-run rejection."""

import subprocess
import sys
import time
from pathlib import Path

import pytest

from tbs.diff.git_diff import get_diff
from tbs.recorder.runner import run_and_record
from tbs.report.stats import holm_reject
from tbs.select.engine import select
from tbs.store.db import SQLiteTraceStore

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
    )
    s = SQLiteTraceStore(tmp_path_factory.mktemp("lazy") / "t.db")
    s.put_snapshot(run_and_record(str(FIXTURE), python=sys.executable))
    yield s
    s.close()


@pytest.mark.parametrize(
    "branch", ["reg-03-lockout", "reg-06-config-yaml", "reg-09-rename-send", "reg-15-comment-only"]
)
def test_lazy_matches_eager_selection(store, branch):
    """新旧选择器在回归语料上结果必须一致（lazy 原型验收门槛）。"""
    diff = get_diff(str(FIXTURE), "main", branch)
    eager = select(diff, store, repo=str(FIXTURE), seed=42)
    lazy = select(diff, store, repo=str(FIXTURE), seed=42, lazy=True)
    assert eager.full_run == lazy.full_run
    assert set(eager.tests) == set(lazy.tests), (
        f"lazy/eager mismatch on {branch}: "
        f"only-eager={set(eager.tests) - set(lazy.tests)} "
        f"only-lazy={set(lazy.tests) - set(eager.tests)}"
    )


def test_lazy_does_not_load_snapshot_json(store):
    """lazy 选择不应反序列化整份 record_json。"""
    loads = {"n": 0}
    orig = store.get_snapshot

    def counting(commit):
        loads["n"] += 1
        return orig(commit)

    store.get_snapshot = counting
    diff = get_diff(str(FIXTURE), "main", "reg-03-lockout")
    sel = select(diff, store, repo=str(FIXTURE), seed=42, lazy=True)
    assert not sel.full_run
    assert loads["n"] == 0, f"lazy selection loaded snapshot JSON {loads['n']} times"
    store.get_snapshot = orig


def test_audit_identity_fields(store):
    base = subprocess.run(
        ["git", "-C", str(FIXTURE), "rev-parse", "main"], capture_output=True, text=True, check=True
    ).stdout.strip()
    aid = store.create_audit(
        "headhash",
        "main..feature",
        base,
        "headhash",
        prediction_time=time.time(),
        worktree_patch="diff...",
    )
    store.finalize_audit(aid, False, 10, 1, ["missed-test"], [])
    row = store.con.execute(
        "SELECT base_commit, head_commit, worktree_patch, missed_json, "
        "prediction_time FROM audit_log WHERE id = ?",
        (aid,),
    ).fetchone()
    assert row[0] == base and row[1] == "headhash"
    assert row[2] == "diff..."
    assert row[3] == '["missed-test"]'
    assert row[4] is not None


def test_outcomes_owned_by_audit_id(store):
    """标签归属由 audit_id 决定，不靠时间戳推断。"""
    aid = store.create_audit("cX", "a..b", "a", "cX", time.time())
    store.put_outcomes("cX", {"t_owned": ("failed", 1)}, audit_id=aid)
    owned = store.con.execute(
        "SELECT outcome FROM outcomes WHERE audit_id = ?",
        (aid,),
    ).fetchall()
    assert owned == [("failed",)]


def test_canary_history_and_coverage(store):
    store.log_canaries("c1", ["t_a", "t_b"])
    store.log_canaries("c1", ["t_a"])  # 重复抽查只算一次覆盖
    assert store.recent_canaries() == {"t_a", "t_b"}
    # 新语义（评审 #4）：不存在的全集 -> (0,0)，已删除测试不计入分子
    ever, total = store.canary_coverage("nonexistent")
    assert ever == 0 and total == 0
    # 有全集时：抽查过的现存测试才被计入
    snap = store.nearest_snapshot(str(FIXTURE), "main")
    ever2, total2 = store.canary_coverage(snap.commit)
    assert ever2 == 0 and total2 > 0  # t_a/t_b 不在该快照全集内


def test_holm_correction():
    # 3 个检验，alpha=0.05：阈值分别为 0.05/3, 0.05/2, 0.05/1
    assert holm_reject([0.01, 0.02, 0.04]) == [True, True, True]
    assert holm_reject([0.04, 0.04, 0.04]) == [False, False, False]
    # p 排序为 0.001, 0.01, 0.03 -> 全部 <= 阈值 -> 全拒绝
    assert holm_reject([0.01, 0.03, 0.001]) == [True, True, True]
    # m=2：最小 p=0.02 <= 0.05/2=0.025 -> 拒绝；0.5 的阈值 0.05/1 -> 不拒绝
    assert holm_reject([0.02, 0.5]) == [True, False]


def test_incomplete_snapshot_rejected(store):
    from tbs.recorder.runner import TraceRecord

    rec = TraceRecord(
        schema_version=2,
        commit="cX",
        recorded_at=time.time(),
        env_fingerprint="fp",
        duration_ms_total=1,
        tests={},
    )
    with pytest.raises(ValueError, match="incomplete"):
        store.put_snapshot(rec, complete=False)
