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
from tbs.report.stats import recall_lower_bound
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
    # 评审性能 #2：预计算 range -> 位置，避免行循环里的 ranges.index
    # （否则 O(NR)）
    position = {r: i for i, r in enumerate(ranges)}

    eval_scores: list[float] = []
    eval_labels: list[int] = []
    for fold in range(1, n_folds + 1):
        cut_train = [
            i for i, (r, _) in enumerate(meta) if position[r] < len(ranges) * fold // (n_folds + 1)
        ]
        cut_test = [
            i
            for i, (r, _) in enumerate(meta)
            if len(ranges) * fold // (n_folds + 1)
            <= position[r]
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
        # 评审 #4：报告召回率的不确定度——N 个留出正样本全捕获也只有
        # 约 1 - 0.05^(1/N) 的单侧下界，不能宣称普遍 100% 召回。
        lb = recall_lower_bound(round(p.recall * n_eval_pos), n_eval_pos)
        lb_str = f" (lower bound {100 * lb:.0f}%)" if lb is not None else ""
        lines.append(f"{p.tau:>7} {100 * p.selection_rate:>10.1f}% {100 * p.recall:>8.1f}%{lb_str}")
    lines.append(
        "baseline (deterministic selector): recall 100% by "
        "construction on trace-visible changes; ML here is SHADOW "
        "ONLY (PLAN §4.7) — it ranks, it does not decide."
    )

    # 评审 #4（第二轮）：校准与评估必须独立，且按“审计”分组切分，
    # 防止同一次审计的行同时出现在训练与校准两侧。
    # 时间有序三段：60% 训练基模型 / 20% 拟合 Platt / 20% 独立评估。
    ranges: list[str] = []
    for r, _ in meta:
        if r not in ranges:
            ranges.append(r)
    if len(ranges) < 6:
        # 评审 #4：审计组太少时不做假独立校准——分组不足就没有独立
        # 校准/评估可言，直接训练最终模型并明确标注未校准。
        lines.append(
            f"only {len(ranges)} audit groups (< 6): skipping "
            f"Platt calibration — no independent cal/eval possible; "
            f"model is UNCALIBRATED"
        )
        model = LogisticModel(len(FEATURE_NAMES), FEATURE_NAMES)
        model.fit(X, y)
        model_path.parent.mkdir(parents=True, exist_ok=True)
        model_path.write_text(model.to_json())
        lines.append(f"model saved to {model_path} ({len(X)} examples)")
        return "\n".join(lines)
    n_train = max(1, int(len(ranges) * 0.6))
    n_cal = max(1, int(len(ranges) * 0.2))
    train_ranges = set(ranges[:n_train])
    cal_ranges = set(ranges[n_train : n_train + n_cal])
    eval_ranges = set(ranges[n_train + n_cal :])

    def idx(groups: set[str]) -> list[int]:
        return [i for i, (r, _) in enumerate(meta) if r in groups]

    ti, ci, ei = idx(train_ranges), idx(cal_ranges), idx(eval_ranges)
    base = LogisticModel(len(FEATURE_NAMES), FEATURE_NAMES)
    base.fit([X[i] for i in ti], [y[i] for i in ti])
    raw_cal = [base.predict_proba(X[i]) for i in ci]
    # 评审 #4：raw_eval 必须在启用校准之前计算，否则 raw 和 calibrated
    # 是同一个校准后预测，对比失去意义（raw == calibrated）。
    raw_eval = [base.predict_proba(X[i]) for i in ei]
    y_eval = [y[i] for i in ei]
    base.calibration = platt_fit(raw_cal, [y[i] for i in ci])
    # 独立评估集：既未参与训练，也未参与校准拟合
    cal_eval = [base.predict_proba(X[i]) for i in ei]
    if ei:
        lines.append(
            f"calibration (Platt, grouped by audit: 60/20/20 time-ordered): "
            f"Brier on INDEPENDENT eval raw={brier_score(raw_eval, y_eval):.4f} -> "
            f"calibrated={brier_score(cal_eval, y_eval):.4f}; "
            f"mean P(fail) raw={sum(raw_eval) / len(raw_eval):.4f} -> "
            f"{sum(cal_eval) / len(cal_eval):.4f} "
            f"(observed {sum(y_eval) / len(y_eval):.4f})"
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
