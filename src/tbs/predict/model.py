"""Pure-python logistic regression for failure prediction (PLAN §4.3:
"boring on purpose" — interpretable, zero deps, JSON-serializable)."""

from __future__ import annotations

import json
import math
import time


class LogisticModel:
    def __init__(self, n_features: int, feature_names: list[str] | None = None):
        self.weights = [0.0] * n_features
        self.bias = 0.0
        self.means = [0.0] * n_features
        self.stds = [1.0] * n_features
        self.feature_names = feature_names or [f"f{i}" for i in range(n_features)]
        self.trained_at: float = 0.0
        self.n_examples: int = 0

    # ---- standardization ----
    def _fit_scaler(self, X: list[list[float]]) -> None:
        n = len(X)
        k = len(X[0])
        self.means = [sum(row[j] for row in X) / n for j in range(k)]
        self.stds = []
        for j in range(k):
            var = sum((row[j] - self.means[j]) ** 2 for row in X) / n
            self.stds.append(math.sqrt(var) or 1.0)

    def _scale(self, x: list[float]) -> list[float]:
        return [(v - m) / s for v, m, s in zip(x, self.means, self.stds)]

    # ---- training (full-batch gradient descent with L2) ----
    def fit(
        self,
        X: list[list[float]],
        y: list[int],
        epochs: int = 800,
        lr: float = 0.5,
        l2: float = 1e-3,
        pos_weight: float | None = None,
    ) -> None:
        """pos_weight counteracts class imbalance (PLAN §4.3): the loss of a
        positive example is multiplied by it. Default: neg/pos ratio."""
        if not X:
            raise ValueError("empty training set")
        n_pos = sum(y)
        n_neg = len(y) - n_pos
        if pos_weight is None:
            pos_weight = (n_neg / n_pos) if n_pos else 1.0
        self._fit_scaler(X)
        Xs = [self._scale(row) for row in X]
        k = len(Xs[0])
        n = len(Xs)
        for _ in range(epochs):
            grad_w = [0.0] * k
            grad_b = 0.0
            for row, label in zip(Xs, y):
                w = pos_weight if label else 1.0
                p = self._sigmoid(row)
                err = (p - label) * w
                for j in range(k):
                    grad_w[j] += err * row[j]
                grad_b += err
            for j in range(k):
                self.weights[j] -= lr * (grad_w[j] / n + l2 * self.weights[j])
            self.bias -= lr * grad_b / n
        self.trained_at = time.time()
        self.n_examples = n

    def _sigmoid(self, xs: list[float]) -> float:
        z = self.bias + sum(w * v for w, v in zip(self.weights, xs))
        if z < -35:
            return 0.0
        if z > 35:
            return 1.0
        return 1.0 / (1.0 + math.exp(-z))

    def predict_proba(self, x: list[float]) -> float:
        return self._sigmoid(self._scale(x))

    # ---- persistence ----
    def to_json(self) -> str:
        return json.dumps(
            {
                "weights": self.weights,
                "bias": self.bias,
                "means": self.means,
                "stds": self.stds,
                "feature_names": self.feature_names,
                "trained_at": self.trained_at,
                "n_examples": self.n_examples,
            }
        )

    @staticmethod
    def from_json(text: str) -> LogisticModel:
        d = json.loads(text)
        m = LogisticModel(len(d["weights"]), d["feature_names"])
        m.weights, m.bias = d["weights"], d["bias"]
        m.means, m.stds = d["means"], d["stds"]
        m.trained_at = d["trained_at"]
        m.n_examples = d["n_examples"]
        return m

    def explain(self) -> list[tuple[str, float]]:
        """Coefficients sorted by |weight| — readable reasons for trust."""
        return sorted(zip(self.feature_names, self.weights), key=lambda t: -abs(t[1]))
