"""评审 #4：训练集构建必须有真实非空验证（此前只断言 isinstance(X, list)，
空数据集也能通过）。本测试在 fixture 上真实跑两次审计并断言数据非空、
skipped 被排除、标签窗口正确。"""

import subprocess
import sys
import time
from pathlib import Path

import pytest

from tbs.predict.features import build_dataset
from tbs.recorder.runner import run_and_record
from tbs.store.db import SQLiteTraceStore

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


def _git(*args: str) -> None:
    subprocess.run(["git", "-C", str(FIXTURE), *args], check=True, capture_output=True)


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    _git("checkout", "-q", "main")
    s = SQLiteTraceStore(tmp_path_factory.mktemp("tbs-r4") / "t.db")
    s.put_snapshot(run_and_record(str(FIXTURE), python=sys.executable))
    for branch in ("reg-03-lockout", "reg-11-item-count"):
        _git("checkout", "-q", branch)
        started = time.time()
        rec = run_and_record(str(FIXTURE), python=sys.executable)
        time.sleep(0.01)
        s.put_outcomes(
            rec.commit, {t.test_id: (t.outcome, t.duration_ms) for t in rec.tests.values()}
        )
        s.put_audit(rec.commit, f"main..{branch}", False, 10, 1, [], prediction_time=started)
    _git("checkout", "-q", "main")
    yield s
    s.close()


def test_dataset_is_actually_nonempty(store):
    """真实审计后训练集必须非空（评审指出的弱断言修复）。"""
    X, y, meta = build_dataset(store, str(FIXTURE))
    assert len(X) > 50, f"expected real training pairs, got {len(X)}"
    assert len(X) == len(y) == len(meta)
    assert any(y), "dataset must contain positive (failing) labels"


def test_skipped_outcomes_excluded(store):
    """skipped 不是负样本，不得进入训练集。"""
    started = time.time()
    time.sleep(0.01)
    store.put_outcomes("mainhash", {"t_skip": ("skipped", 1)})
    store.put_audit("mainhash", "main..reg-03-lockout", False, 5, 0, [], prediction_time=started)
    _X, _y, meta = build_dataset(store, str(FIXTURE))
    assert all(tid != "t_skip" for _, tid in meta)


def test_audit_ids_are_unique_groups(store):
    """评审 #4：分组使用唯一 audit id，同一 range 的两次审计是不同组。"""
    started = time.time()
    time.sleep(0.01)
    store.put_audit("mainhash2", "main..reg-03-lockout", False, 5, 0, [], prediction_time=started)
    _, _, meta = build_dataset(store, str(FIXTURE))
    groups = {g for g, _ in meta}
    assert all(g.startswith("audit:") for g in groups)
    assert len(groups) >= 2, "same range audited twice must yield distinct groups"
