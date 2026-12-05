
import math

import pytest

from tbs.report.stats import (
    clopper_pearson_upper,
    format_risk,
    canary_detection_probability,
    minimum_canary_count,
)


def test_zero_trials_returns_none():
    assert clopper_pearson_upper(0, 0) is None


def test_zero_misses_rule_of_three():
    bound = clopper_pearson_upper(0, 1000)
    assert bound is not None
    assert math.isclose(
        bound, 1 - 0.05 ** (1 / 1000), rel_tol=1e-9
    )
    assert bound < 0.005
    assert clopper_pearson_upper(0, 3000) <= 0.00101


def test_bound_increases_with_misses():
    b0 = clopper_pearson_upper(0, 100)
    b1 = clopper_pearson_upper(1, 100)
    b5 = clopper_pearson_upper(5, 100)
    assert b0 < b1 < b5 < 1.0


def test_bound_sanity_vs_observed_rate():
    for misses, trials in [(1, 20), (3, 50), (10, 100)]:
        assert clopper_pearson_upper(misses, trials) > misses / trials


def test_format_risk_no_audits():
    assert "no audits" in format_risk(0, 0)


def test_format_risk_with_data():
    s = format_risk(15, 0, 0)
    assert "0/15 audits had false skips" in s


def test_format_risk_uses_audit_events_not_test_counts():
    s = format_risk(5, 2, 5)
    assert "2/5" in s and "5 missed tests" in s


def test_all_audits_have_misses():
    assert clopper_pearson_upper(5, 5) == 1.0
    assert clopper_pearson_upper(1, 1) == 1.0


def test_invalid_inputs():
    with pytest.raises(ValueError):
        clopper_pearson_upper(6, 5)

    with pytest.raises(ValueError):
        clopper_pearson_upper(-1, 5)

    with pytest.raises(ValueError):
        clopper_pearson_upper(0, -1)

    with pytest.raises(ValueError):
        clopper_pearson_upper(0, 5, alpha=0)


def test_canary_detection_probability():
    assert canary_detection_probability(100, 0, 10) == 0.0
    assert canary_detection_probability(100, 1, 0) == 0.0
    assert canary_detection_probability(100, 1, 100) == 1.0

    assert math.isclose(
        canary_detection_probability(1000, 1, 50),
        0.05
    )

    assert math.isclose(
        canary_detection_probability(10, 2, 3),
        8 / 15
    )


def test_minimum_canary_count():
    assert minimum_canary_count(1000, 1, 0.95) == 950
    assert minimum_canary_count(100, 1, 1.0) == 100
    assert minimum_canary_count(100, 100, 0.95) == 1


def test_canary_count_is_minimal():
    n, f, target = 1000, 5, 0.95
    k = minimum_canary_count(n, f, target)

    assert canary_detection_probability(n, f, k) >= target
    assert canary_detection_probability(n, f, k - 1) < target
