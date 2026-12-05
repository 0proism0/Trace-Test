"""Training + walk-forward evaluation for the failure predictor (PLAN §4.5).

Evaluation is walk-forward over audits sorted by time — never a random
split (temporal correlation would leak the future into the past).
The operating curve (recall vs selection rate at various thresholds) is the
deliverable, not any single number.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from tbs.predict.features import FEATURE_NAMES, build_dataset
from tbs.predict.model import LogisticModel, brier_score, platt_fit
from tbs.store.db import SQLiteTraceStore

MIN_EXAMPLES = 200
MIN_POSITIVES = 15


@dataclass
class CurvePoint:
    tau: float
    selection_rate: float
    recall: float


def walk_forward_eval(
    X: list[list[float]], y: list[int], meta: list[tuple[str, str]], n_folds: int = 4
) -> tuple[list[CurvePoint], int, int]:
    """Time-ordered k-fold: train on ranges[0..k), evaluate on fold k+1.
    Returns (operating curve, n_eval_pairs, n_eval_positives)."""
    ranges: list[str] = []
    for r, _ in meta:
        if r not in ranges:
            ranges.append(r)
    if len(ranges) < n_folds + 1:
        n_folds = max(1, len(ranges) - 1)

    eval_scores: list[float] = []
    eval_labels: list[int] = []
    for fold in range(1, n_folds + 1):
        cut_train = [
            i
            for i, (r, _) in enumerate(meta)
            if ranges.index(r) < len(ranges) * fold // (n_folds + 1)
        ]
        cut_test = [
            i
            for i, (r, _) in enumerate(meta)
            if len(ranges) * fold // (n_folds + 1)
            <= ranges.index(r)
            < len(ranges) * (fold + 1) // (n_folds + 1)
        ]
        if not cut_train or not cut_test or sum(y[i] for i in cut_train) == 0:
            continue
        model = LogisticModel(len(FEATURE_NAMES), FEATURE_NAMES)
        model.fit([X[i] for i in cut_train], [y[i] for i in cut_train])
        for i in cut_test:
            eval_scores.append(model.predict_proba(X[i]))
            eval_labels.append(y[i])

    n_pos = sum(eval_labels)
    curve: list[CurvePoint] = []
    for tau in (0.5, 0.2, 0.1, 0.05, 0.02, 0.01, 0.005, 0.001):
        selected = [i for i, s in enumerate(eval_scores) if s >= tau]
        caught = sum(1 for i in selected if eval_labels[i])
        curve.append(
            CurvePoint(
                tau=tau,
                selection_rate=len(selected) / len(eval_scores) if eval_scores else 0,
                recall=caught / n_pos if n_pos else 1.0,
            )
        )
    return curve, len(eval_labels), n_pos


def train(store: SQLiteTraceStore, repo: str, model_path: Path) -> str:
    X, y, meta = build_dataset(store, repo)
    n_pos = sum(y)
    lines = [
        (
            f"dataset: {len(X)} (change, test) pairs from audited history, "
            f"{n_pos} positives ({100 * n_pos / max(len(X), 1):.1f}%)"
        )
    ]

    if len(X) < MIN_EXAMPLES or n_pos < MIN_POSITIVES:
        lines.append(
            f"NOT ENOUGH DATA (need >= {MIN_EXAMPLES} pairs and "
            f">= {MIN_POSITIVES} positives). Keep the audit loop "
            f"running; the deterministic selector remains in charge."
        )
        return "\n".join(lines)

    curve, n_eval, n_eval_pos = walk_forward_eval(X, y, meta)
    lines.append(f"walk-forward eval: {n_eval} held-out pairs, {n_eval_pos} held-out positives")
    lines.append(f"{'tau':>7} {'selection%':>11} {'recall%':>9}")
    for p in curve:
        lines.append(f"{p.tau:>7} {100 * p.selection_rate:>10.1f}% {100 * p.recall:>8.1f}%")
    lines.append(
        "baseline (deterministic selector): recall 100% by "
        "construction on trace-visible changes; ML here is SHADOW "
        "ONLY (PLAN §4.7) — it ranks, it does not decide."
    )

    # 评审 #5：用时间有序的最后 20% 数据做 Platt 概率校准（该部分不参与
    # 基模型训练），使加权输出可解释为概率。校准前后用 Brier 分数对比。
    split = max(1, int(len(X) * 0.8))
    base = LogisticModel(len(FEATURE_NAMES), FEATURE_NAMES)
    base.fit(X[:split], y[:split])
    cal_X, cal_y = X[split:], y[split:]
    raw = [base.predict_proba(x) for x in cal_X]
    base.calibration = platt_fit(raw, cal_y)
    calibrated = [base.predict_proba(x) for x in cal_X]
    lines.append(
        f"calibration (Platt, last 20% time-ordered): "
        f"Brier raw={brier_score(raw, cal_y):.4f} -> "
        f"calibrated={brier_score(calibrated, cal_y):.4f}; "
        f"mean P(fail) raw={sum(raw) / max(len(raw), 1):.4f} -> "
        f"{sum(calibrated) / max(len(calibrated), 1):.4f} "
        f"(observed {sum(cal_y) / max(len(cal_y), 1):.4f})"
    )
    model = base
    model_path.parent.mkdir(parents=True, exist_ok=True)
    model_path.write_text(model.to_json())
    lines.append(f"model saved to {model_path} ({len(X)} examples). Top coefficients:")
    for name, w in model.explain()[:5]:
        lines.append(f"  {name:24} {w:+.3f}")
    return "\n".join(lines)


def load_model(model_path: Path) -> LogisticModel | None:
    if not model_path.exists():
        return None
    try:
        return LogisticModel.from_json(model_path.read_text())
    except (json.JSONDecodeError, KeyError):
        return None
