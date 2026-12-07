import time

import pytest

from tbs.recorder.runner import TestTrace, TraceRecord
from tbs.store.db import SQLiteTraceStore


def _record(commit: str, tests: dict[str, dict]) -> TraceRecord:
    return TraceRecord(
        schema_version=2,
        commit=commit,
        recorded_at=time.time(),
        env_fingerprint="fp",
        duration_ms_total=1,
        tests={
            tid: TestTrace(
                test_id=tid,
                outcome=spec.get("outcome", "passed"),
                duration_ms=1,
                coverage=spec.get("coverage", {}),
                symbols=spec.get("symbols", {}),
                file_deps=spec.get("file_deps", []),
            )
            for tid, spec in tests.items()
        },
    )


@pytest.fixture
def store(tmp_path):
    s = SQLiteTraceStore(tmp_path / "t.db")
    yield s
    s.close()


def test_union_merge_combines_symbol_sets(store):
    """Same commit recorded twice: stored trace = union (safe direction)."""
    store.put_snapshot(
        _record(
            "c1",
            {
                "t1": {"symbols": {"a.py": ["f"]}, "coverage": {"a.py": [1, 2]}},
            },
        )
    )
    store.put_snapshot(
        _record(
            "c1",
            {
                "t1": {"symbols": {"a.py": ["f", "g"]}, "coverage": {"a.py": [2, 3]}},
            },
        )
    )
    snap = store.get_snapshot("c1")
    assert snap.tests["t1"].symbols["a.py"] == ["f", "g"]
    assert snap.tests["t1"].coverage["a.py"] == [1, 2, 3]


def test_stability_jaccard(store):
    store.put_snapshot(
        _record(
            "c1",
            {
                "stable": {"symbols": {"a.py": ["f"]}},
                "volatile": {"symbols": {"a.py": ["f", "g"]}},
            },
        )
    )
    store.put_snapshot(
        _record(
            "c1",
            {
                "stable": {"symbols": {"a.py": ["f"]}},
                "volatile": {"symbols": {"a.py": ["f", "h"]}},  # g replaced by h
            },
        )
    )
    vol = {tid: j for tid, _, j in store.volatility("c1")}
    assert vol["stable"] == 1.0
    # volatile: union {f,g,h}=3, intersection {f}=1 -> 1/3
    assert abs(vol["volatile"] - 1 / 3) < 1e-9


def test_flaky_detection_same_commit(store):
    store.put_snapshot(
        _record(
            "c1",
            {
                "flaky": {"outcome": "passed"},
                "solid": {"outcome": "passed"},
            },
        )
    )
    store.put_snapshot(
        _record(
            "c1",
            {
                "flaky": {"outcome": "failed"},
                "solid": {"outcome": "passed"},
            },
        )
    )
    flaky = store.flaky_tests()
    ids = [t for t, _, _ in flaky]
    assert "flaky" in ids and "solid" not in ids


def test_outcomes_are_append_only(store):
    store.put_snapshot(_record("c1", {"t": {"outcome": "passed"}}))
    store.put_snapshot(_record("c1", {"t": {"outcome": "failed"}}))
    flaky = store.flaky_tests("c1")
    assert len(flaky) == 1 and flaky[0][1:] == (1, 1)


def test_audit_summary_excludes_flaky_and_full_runs(store):
    store.put_audit("c1", "a..b", False, 10, 2, ["real-miss"], ["flaky-fail"])
    store.put_audit("c2", "a..b", False, 10, 1, [], ["flaky-fail"])
    store.put_audit("c3", "a..b", True, 47, 1, [], [])  # full run: not counted
    n, n_with_miss, total = store.audit_summary()
    assert n == 2 and n_with_miss == 1 and total == 1


def test_audit_summary_counts_audits_with_misses_not_tests(store):
    """评审 #1：0/3/0/2/0 个遗漏 => 5 次中 2 次发生遗漏，不是 5 次失败。"""
    for i, missed in enumerate([[], ["a", "b", "c"], [], ["d", "e"], []]):
        store.put_audit(f"c{i}", "a..b", False, 10, 3, missed)
    n, n_with_miss, total = store.audit_summary()
    assert n == 5
    assert n_with_miss == 2
    assert total == 5
