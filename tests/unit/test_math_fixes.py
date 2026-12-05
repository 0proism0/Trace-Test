"""Tests for the statistics review fixes (#2, #4, #5, #6)."""

import time

from tbs.predict.features import FeatureExtractor
from tbs.predict.model import LogisticModel, brier_score, platt_fit
from tbs.recorder.runner import TestTrace, TraceRecord
from tbs.report.stats import fisher_exact_greater, unseen_probability_bound
from tbs.store.db import SQLiteTraceStore


def test_unseen_probability_bound():
    # 10 stable runs: bound = 1 - 0.05^(1/10) ≈ 25.9%
    assert abs(unseen_probability_bound(10) - (1 - 0.05**0.1)) < 1e-12
    # 1% dependency is missed in 10 runs with probability 0.99^10 ≈ 90.4%
    assert 0.99**10 > 0.90
    # bound decreases with more runs; ~3/n for large n
    assert unseen_probability_bound(100) < 0.03
    assert unseen_probability_bound(3000) < 0.00101
    assert unseen_probability_bound(0) == 1.0


def test_fisher_exact_greater():
    # no failures anywhere: p = 1.0
    assert fisher_exact_greater(0, 10, 0, 10) == 1.0
    # identical proportions: not significant
    assert fisher_exact_greater(2, 8, 2, 8) > 0.05
    # dramatic increase: 10/10 vs 1/99 must be highly significant
    assert fisher_exact_greater(10, 0, 1, 99) < 0.001
    # insufficient data (single head run) does not produce a strong claim
    assert fisher_exact_greater(1, 0, 5, 95) > 0.05


def _record(commit: str, at: float, outcome: str) -> TraceRecord:
    return TraceRecord(
        schema_version=2,
        commit=commit,
        recorded_at=at,
        env_fingerprint="fp",
        duration_ms_total=1,
        tests={"t": TestTrace(test_id="t", outcome=outcome, duration_ms=1)},
    )


def test_features_respect_as_of_time_cutoff(tmp_path):
    """评审 #4：as_of 之后的结果不得进入历史失败率。"""
    store = SQLiteTraceStore(tmp_path / "t.db")
    now = time.time()
    store.put_outcomes("c1", {"t": ("failed", 1)})  # recorded now
    # as_of in the past: no history visible
    ex = FeatureExtractor(store, ".", _dummy_diff(), as_of=now - 1000)
    assert ex.fail_counts == {}
    # as_of in the future: history visible
    ex2 = FeatureExtractor(store, ".", _dummy_diff(), as_of=now + 1000)
    assert ex2.fail_counts["t"] == (1, 1)
    store.close()


def _dummy_diff():
    from tbs.diff.git_diff import DiffResult

    return DiffResult(base="a", head="b")


def test_platt_fit_shifts_toward_base_rate():
    # weighted raw scores overestimate the 5% positive base rate
    labels = [1] * 5 + [0] * 95
    raw = [0.5] * 100  # raw model outputs 0.5 everywhere
    _a, b = platt_fit(raw, labels)
    assert abs((1 / (1 + 2.718281828 ** (-(b)))) - 0.05) < 0.05
    # Brier score of calibrated probabilities should beat the raw 0.5
    calibrated = [1 / (1 + 2.718281828 ** (-(b)))] * 100
    assert brier_score(calibrated, labels) < brier_score(raw, labels)


def test_calibration_roundtrip():
    m = LogisticModel(1, ["x"])
    X = [[float(i)] for i in range(20)]
    y = [1 if i > 10 else 0 for i in range(20)]
    m.fit(X, y)
    m.calibration = platt_fit([m.predict_proba(x) for x in X], y)
    m2 = LogisticModel.from_json(m.to_json())
    assert m2.calibration == m.calibration
    assert abs(m.predict_proba([15.0]) - m2.predict_proba([15.0])) < 1e-12
