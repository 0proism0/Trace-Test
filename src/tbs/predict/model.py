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
        # Platt 校准参数（评审 #5）：加权逻辑回归的输出不是原始概率。
        # q_cal = sigmoid(a * logit(q_raw) + b)，在校准集上拟合。
        self.calibration: tuple[float, float] | None = None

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
            # 评审 #5：n_neg=0 时 n_neg/n_pos=0，正样本权重为零会使模型
            # 完全停止学习（参数恒为零、输出恒为 0.5）。全正/全负样本时
            # 退化为等权训练。
            pos_weight = (n_neg / n_pos) if (n_pos and n_neg) else 1.0
        self._fit_scaler(X)
        Xs = [self._scale(row) for row in X]
        k = len(Xs[0])
        n = len(Xs)
        try:
            # 评审性能 #1：NumPy 向量化 + SciPy L-BFGS。数学目标完全相同，
            # 但热循环进入原生代码，而不是 Python 标量循环。
            self._fit_native(Xs, y, k, n, pos_weight, l2, epochs, lr)
        except ImportError:
            # 零依赖后备：纯 Python 全批量梯度下降（功能一致，较慢）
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

    def _fit_native(self, Xs, y, k, n, pos_weight, l2, epochs, lr) -> None:
        import numpy as np

        Xn = np.asarray(Xs, dtype=float)
        yn = np.asarray(y, dtype=float)
        sw = np.where(yn > 0, pos_weight, 1.0)

        def loss_and_grad(params):
            w, b = params[:k], params[k]
            z = Xn @ w + b
            # 稳定交叉熵：logaddexp(0, z) - y*z
            loss = np.sum(sw * (np.logaddexp(0.0, z) - yn * z)) / n + 0.5 * l2 * float(w @ w)
            p = 1.0 / (1.0 + np.exp(-np.clip(z, -35, 35)))
            err = (p - yn) * sw
            grad_w = Xn.T @ err / n + l2 * w
            grad_b = float(err.mean())
            return loss, np.concatenate([grad_w, [grad_b]])

        try:
            from scipy.optimize import minimize  # type: ignore[import-not-found]

            result = minimize(
                loss_and_grad,
                np.zeros(k + 1),
                jac=True,
                method="L-BFGS-B",
                options={"maxiter": 500},
            )
            w, b = result.x[:k], float(result.x[k])
        except ImportError:
            # 仅 NumPy：向量化全批量梯度下降
            w = np.zeros(k)
            b = 0.0
            for _ in range(epochs):
                z = Xn @ w + b
                p = 1.0 / (1.0 + np.exp(-np.clip(z, -35, 35)))
                err = (p - yn) * sw
                w -= lr * (Xn.T @ err / n + l2 * w)
                b -= lr * float(err.mean())
            b = float(b)
        self.weights = [float(v) for v in w]
        self.bias = float(b)

    def _sigmoid(self, xs: list[float]) -> float:
        z = self.bias + sum(w * v for w, v in zip(self.weights, xs))
        try:
            from scipy.special import expit  # type: ignore[import-not-found]  # 数值稳定（评审）

            return float(expit(z))
        except ImportError:
            pass
        if z < -35:
            return 0.0
        if z > 35:
            return 1.0
        return 1.0 / (1.0 + math.exp(-z))

    def predict_proba(self, x: list[float]) -> float:
        raw = self._sigmoid(self._scale(x))
        if self.calibration is None:
            return raw
        a, b = self.calibration
        z = math.log(min(max(raw, 1e-9), 1 - 1e-9) / (1 - min(max(raw, 1e-9), 1 - 1e-9)))
        return 1.0 / (1.0 + math.exp(-(a * z + b)))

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
                "calibration": self.calibration,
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
        m.calibration = tuple(d["calibration"]) if d.get("calibration") else None
        return m

    def explain(self) -> list[tuple[str, float]]:
        """Coefficients sorted by |weight| — readable reasons for trust."""
        return sorted(zip(self.feature_names, self.weights), key=lambda t: -abs(t[1]))


def platt_fit(
    raw_scores: list[float], labels: list[int], epochs: int = 400, lr: float = 0.05
) -> tuple[float, float] | None:
    """Fit Platt scaling, or return None when calibration is undefined.

    评审 #5：正样本权重 w 会改变概率含义（理想模型下 q = wp/(wp+1-p)）。
    只有在无泄漏、代表实际分布的校准集上拟合后，输出才可作为风险概率。
    Empty and single-class inputs are uncalibrated, never an identity fit.
    """
    a, b = 1.0, 0.0
    n = len(raw_scores)
    if n == 0 or sum(labels) == 0 or sum(labels) == n:
        return None
    zs = [
        math.log(min(max(q, 1e-9), 1 - 1e-9) / (1 - min(max(q, 1e-9), 1 - 1e-9)))
        for q in raw_scores
    ]
    for _ in range(epochs):
        ga = gb = 0.0
        for z, y in zip(zs, labels):
            p = 1.0 / (1.0 + math.exp(-(a * z + b)))
            err = p - y
            ga += err * z
            gb += err
        a -= lr * ga / n
        b -= lr * gb / n
    return a, b


def brier_score(probs: list[float], labels: list[int]) -> float:
    """概率质量指标：均方概率误差，越小越好。"""
    if not probs:
        return 0.0
    return sum((p - y) ** 2 for p, y in zip(probs, labels)) / len(probs)
