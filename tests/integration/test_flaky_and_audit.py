"""Phase 3 integration: planted flaky tests must be detected; audits of real
regression branches must record zero TRUE misses (flaky-fails excluded)."""

import subprocess
import sys
from pathlib import Path

import pytest

from tbs.diff.git_diff import get_diff
from tbs.recorder.runner import run_and_record
from tbs.select.engine import select
from tbs.store.db import SQLiteTraceStore

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"
PLANTED_FLAKY = {
    "tests/test_flaky.py::test_flaky_random",
    "tests/test_flaky.py::test_flaky_timing",
}


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    subprocess.run(["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True)
    s = SQLiteTraceStore(tmp_path_factory.mktemp("tbs3") / "traces.db")
    # up to 8 recordings, stop early once a planted flaky test is caught
    for _ in range(8):
        rec = run_and_record(str(FIXTURE), python=sys.executable)
        s.put_snapshot(rec)
        if {t for t, _, _ in s.flaky_tests()} & PLANTED_FLAKY:
            break
    yield s
    s.close()


def test_planted_flaky_tests_detected(store):
    detected = {t for t, _, _ in store.flaky_tests()}
    assert detected & PLANTED_FLAKY, (
        f"no planted flaky test detected after repeated runs; got {detected}"
    )


def test_non_flaky_tests_not_flagged(store):
    detected = {t for t, _, _ in store.flaky_tests()}
    assert "tests/test_cart.py::test_subtotal" not in detected


def test_traces_stable_across_runs(store):
    """Fixture traces are deterministic: every multi-run test has Jaccard 1.0."""
    head = store.nearest_snapshot(str(FIXTURE), "HEAD").commit
    for tid, runs, jaccard in store.volatility(head):
        if runs > 1:
            assert jaccard == 1.0, f"{tid} volatile (jaccard={jaccard})"


@pytest.mark.parametrize("branch", ["reg-03-lockout", "reg-11-item-count"])
def test_audit_records_zero_true_misses(store, branch):
    subprocess.run(["git", "-C", str(FIXTURE), "checkout", "-q", branch], check=True)
    try:
        diff = get_diff(str(FIXTURE), "main", branch)
        sel = select(diff, store, repo=str(FIXTURE), canary_rate=0.05, seed=42)
        rec = run_and_record(str(FIXTURE), python=sys.executable)
        failures = {t.test_id for t in rec.tests.values()
                    if t.outcome in ("failed", "error")}
        # quarantine = detected-flaky ∪ known-planted-flaky (a real deployment
        # accumulates this list over time; we seeded it by construction)
        flaky_set = {t for t, _, _ in store.flaky_tests()} | PLANTED_FLAKY
        true_misses = (failures - set(sel.tests)) - flaky_set
        assert not true_misses, f"audit({branch}) true misses: {sorted(true_misses)}"
    finally:
        subprocess.run(["git", "-C", str(FIXTURE), "checkout", "-q", "main"],
                       check=True)
