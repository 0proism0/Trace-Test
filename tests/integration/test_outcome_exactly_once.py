"""Round-8 tests: exactly one outcome per real execution; replay ownership;
fresh-shard reconciliation before any merge."""

import subprocess
import sys
import time
from pathlib import Path

import pytest

from tbs.predict import replay as replay_mod
from tbs.recorder.delta import record
from tbs.recorder.runner import TestTrace, TraceRecord, run_and_record
from tbs.store.db import SQLiteTraceStore

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
    )
    s = SQLiteTraceStore(tmp_path_factory.mktemp("r8") / "t.db")
    s.put_snapshot(run_and_record(str(FIXTURE), python=sys.executable))
    yield s
    s.close()


def test_shard_outcomes_recorded_exactly_once(store):
    """评审 #8：两个分片各真实执行一次，outcomes 必须恰好每测试一条。"""
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "reg-03-lockout"],
        check=True,
        capture_output=True,
    )
    try:
        head = subprocess.run(
            ["git", "-C", str(FIXTURE), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        before = store.con.execute(
            "SELECT COUNT(*) FROM outcomes WHERE commit_hash = ?", (head,)
        ).fetchone()[0]
        record(str(FIXTURE), store, python=sys.executable, shard=(1, 2))
        stats = record(str(FIXTURE), store, python=sys.executable, shard=(2, 2))
        assert "published" in stats.mode
        after = store.con.execute(
            "SELECT COUNT(*) FROM outcomes WHERE commit_hash = ?", (head,)
        ).fetchone()[0]
        assert after - before == 47, (
            f"expected exactly 47 new outcomes (one per test), got {after - before}"
        )
    finally:
        subprocess.run(
            ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
        )


def test_replay_zero_owned_audit_inherits_nothing(store):
    """评审 #8：replay 的遗留回退同样只认 audit_id IS NULL 的行。"""
    head = subprocess.run(
        ["git", "-C", str(FIXTURE), "rev-parse", "main"], capture_output=True, text=True, check=True
    ).stdout.strip()
    started = time.time()
    # 别人的有主失败
    aid_other = store.create_audit(
        head, "main..reg-03-lockout", head, head, prediction_time=started
    )
    real_test = "tests/test_cart.py::test_subtotal"
    store.put_outcomes(head, {real_test: ("failed", 1)}, audit_id=aid_other)
    store.finalize_audit(aid_other, False, 5, 1, [], [])
    # 零自有结果的审计：audit_id 有值但 owned 为空
    time.sleep(0.01)
    aid_zero = store.create_audit(
        head, "main..reg-03-lockout", head, head, prediction_time=time.time()
    )
    store.finalize_audit(aid_zero, False, 5, 0, [], [])
    outcomes = replay_mod._latest_outcomes(
        store, head, prediction_time=started, audited_at=time.time(), audit_id=aid_zero
    )
    assert outcomes == {}, f"zero-owned replay inherited labels: {outcomes}"


def test_shard_fresh_reconciliation_rejects_missing_reports(store, monkeypatch):
    """评审 #8：本片选择 2 个测试但只收到 1 份新鲜报告 -> 拒绝。"""
    import tbs.recorder.delta as delta_mod

    fake = TraceRecord(
        schema_version=2,
        commit="cX",
        recorded_at=time.time(),
        env_fingerprint="fp",
        duration_ms_total=1,
        tests={"only_one": TestTrace(test_id="only_one", outcome="passed", duration_ms=1)},
    )
    monkeypatch.setattr(delta_mod, "run_and_record", lambda *a, **kw: fake)
    with pytest.raises(RuntimeError, match="no fresh report"):
        record(str(FIXTURE), store, python=sys.executable, shard=(1, 2))
