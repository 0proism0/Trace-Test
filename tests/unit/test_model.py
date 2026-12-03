import random

from tbs.predict.model import LogisticModel


def _separable_data(n: int, seed: int = 1):
    """Two clusters: label 1 when feature 0 is high."""
    rng = random.Random(seed)
    X, y = [], []
    for _ in range(n):
        label = rng.randint(0, 1)
        x0 = rng.gauss(2.0 if label else -2.0, 0.5)
        x1 = rng.gauss(0.0, 1.0)          # noise feature
        X.append([x0, x1])
        y.append(label)
    return X, y


def test_learns_separable_data():
    X, y = _separable_data(300)
    m = LogisticModel(2)
    m.fit(X, y)
    correct = sum(
        1 for x, label in zip(X, y)
        if (m.predict_proba(x) > 0.5) == bool(label)
    )
    assert correct / len(X) > 0.95


def test_probabilities_in_range():
    X, y = _separable_data(50)
    m = LogisticModel(2)
    m.fit(X, y)
    for x in X + [[100.0, 100.0], [-100.0, -100.0]]:
        p = m.predict_proba(x)
        assert 0.0 <= p <= 1.0


def test_signal_feature_dominates_noise():
    X, y = _separable_data(300)
    m = LogisticModel(2, ["signal", "noise"])
    m.fit(X, y)
    ranking = dict(m.explain())
    assert abs(ranking["signal"]) > abs(ranking["noise"])


def test_json_roundtrip():
    X, y = _separable_data(100)
    m = LogisticModel(2, ["a", "b"])
    m.fit(X, y)
    m2 = LogisticModel.from_json(m.to_json())
    for x in X[:10]:
        assert abs(m.predict_proba(x) - m2.predict_proba(x)) < 1e-12
    assert m2.feature_names == ["a", "b"]
    assert m2.n_examples == 100


def test_imbalance_pos_weight():
    """With 5% positives, pos_weight should keep recall reasonable."""
    rng = random.Random(3)
    X, y = [], []
    for _ in range(400):
        label = 1 if rng.random() < 0.05 else 0
        X.append([rng.gauss(1.5 if label else -0.5, 1.0)])
        y.append(label)
    m = LogisticModel(1)
    m.fit(X, y)   # default pos_weight = neg/pos ratio
    pos_scores = [m.predict_proba(x) for x, label in zip(X, y) if label]
    assert sum(p > 0.3 for p in pos_scores) / len(pos_scores) > 0.7
