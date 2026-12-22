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
    recall: float | None


def _groups_in_time_order(meta: list[tuple[str, str]]) -> list[str]:
    groups: list[str] = []
    for group, _ in meta:
        if group not in groups:
            groups.append(group)
    return groups


def _indices_for_groups(meta: list[tuple[str, str]], groups: set[str]) -> list[int]:
    return [i for i, (group, _) in enumerate(meta) if group in groups]


def _has_two_classes(labels: list[int]) -> bool:
    return 0 < sum(labels) < len(labels)


def walk_forward_eval(
    X: list[list[float]], y: list[int], meta: list[tuple[str, str]], n_folds: int = 4
) -> tuple[list[CurvePoint], int, int, int]:
    """Time-ordered folds with a chronological fit/calibration subsplit.

    The later part of each fold's training groups fits Platt calibration; the
    still-later evaluation groups remain untouched. A fold without two classes
    in its calibration groups contributes raw scores and is counted explicitly.
    Returns (curve, n_eval_pairs, n_eval_positives, n_uncalibrated_folds).
    """
    ranges = _groups_in_time_order(meta)
    if len(ranges) < n_folds + 1:
        n_folds = max(1, len(ranges) - 1)

    eval_scores: list[float] = []
    eval_labels: list[int] = []
    n_uncalibrated_folds = 0
    for fold in range(1, n_folds + 1):
        train_end = len(ranges) * fold // (n_folds + 1)
        test_end = len(ranges) * (fold + 1) // (n_folds + 1)
        train_groups = ranges[:train_end]
        test_groups = ranges[train_end:test_end]
        cut_train = _indices_for_groups(meta, set(train_groups))
        cut_test = _indices_for_groups(meta, set(test_groups))
        if not cut_train or not cut_test:
            continue

        # Fit and calibration groups are disjoint and chronologically ordered.
        # With only one training group there is no honest calibration subsplit.
        n_fit_groups = max(1, int(len(train_groups) * 0.8))
        if n_fit_groups == len(train_groups) and len(train_groups) > 1:
            n_fit_groups -= 1
        fit_groups = set(train_groups[:n_fit_groups])
        cal_groups = set(train_groups[n_fit_groups:])
        fit_idx = _indices_for_groups(meta, fit_groups)
        cal_idx = _indices_for_groups(meta, cal_groups)

        model = LogisticModel(len(FEATURE_NAMES), FEATURE_NAMES)
        model.fit([X[i] for i in fit_idx], [y[i] for i in fit_idx])
        cal_labels = [y[i] for i in cal_idx]
        if cal_idx and _has_two_classes(cal_labels):
            raw_cal = [model.predict_proba(X[i]) for i in cal_idx]
            model.calibration = platt_fit(raw_cal, cal_labels)
        else:
            # platt_fit returns identity for one-class input. That is not a
            # fitted calibration and must not be reported as one.
            n_uncalibrated_folds += 1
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
                recall=caught / n_pos if n_pos else None,
            )
        )
    return curve, len(eval_labels), n_pos, n_uncalibrated_folds


def _write_model(model_path: Path, model: LogisticModel, n_calibration_examples: int) -> None:
    """Persist training counts alongside the model without changing its format reader."""
    payload = json.loads(model.to_json())
    payload["n_calibration_examples"] = n_calibration_examples
    model_path.parent.mkdir(parents=True, exist_ok=True)
    model_path.write_text(json.dumps(payload))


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

    curve, n_eval, n_eval_pos, n_uncalibrated_folds = walk_forward_eval(X, y, meta)
    lines.append(f"walk-forward eval: {n_eval} held-out pairs, {n_eval_pos} held-out positives")
    if not n_eval:
        lines.append("walk-forward curve scores: N/A (no evaluable folds)")
    elif n_uncalibrated_folds:
        lines.append(
            f"walk-forward curve scores: RAW on {n_uncalibrated_folds} fold(s) "
            "without usable two-class calibration; other folds are Platt-calibrated "
            "(mixed raw/calibrated curve)"
        )
    else:
        lines.append("walk-forward curve scores: Platt-calibrated on every evaluated fold")
    lines.append(f"{'tau':>7} {'selection%':>11} {'recall%':>9}")
    for p in curve:
        if p.recall is None:
            lines.append(f"{p.tau:>7} {100 * p.selection_rate:>10.1f}% {'N/A':>9}")
            continue
        # 评审 #4：报告召回率的不确定度——N 个留出正样本全捕获也只有
        # 约 1 - 0.05^(1/N) 的单侧下界，不能宣称普遍 100% 召回。
        lb = recall_lower_bound(round(p.recall * n_eval_pos), n_eval_pos)
        lb_str = f" (lower bound {100 * lb:.0f}%)" if lb is not None else ""
        lines.append(f"{p.tau:>7} {100 * p.selection_rate:>10.1f}% {100 * p.recall:>8.1f}%{lb_str}")
    lines.append("ML here is SHADOW ONLY (PLAN §4.7) — it ranks, it does not decide.")

    # 校准与评估必须独立，且按“审计”分组切分，防止同一次审计的行同时
    # 出现在训练与校准两侧。60% 拟合 / 20% Platt / 20% 独立评估。
    ranges = _groups_in_time_order(meta)
    if len(ranges) < 6:
        # 分组不足就没有独立校准/评估可言，明确保留未校准模型。
        lines.append(
            f"only {len(ranges)} audit groups (< 6): skipping "
            f"Platt calibration — no independent cal/eval possible; "
            f"model is UNCALIBRATED"
        )
        model = LogisticModel(len(FEATURE_NAMES), FEATURE_NAMES)
        model.fit(X, y)
        _write_model(model_path, model, n_calibration_examples=0)
        lines.append(f"model saved to {model_path} (fit on {len(X)} examples; UNCALIBRATED)")
        return "\n".join(lines)

    n_train = max(1, int(len(ranges) * 0.6))
    n_cal = max(1, int(len(ranges) * 0.2))
    train_ranges = set(ranges[:n_train])
    cal_ranges = set(ranges[n_train : n_train + n_cal])
    eval_ranges = set(ranges[n_train + n_cal :])
    ti = _indices_for_groups(meta, train_ranges)
    ci = _indices_for_groups(meta, cal_ranges)
    ei = _indices_for_groups(meta, eval_ranges)

    # This model is used only for the independent 60/20/20 evaluation.
    base = LogisticModel(len(FEATURE_NAMES), FEATURE_NAMES)
    base.fit([X[i] for i in ti], [y[i] for i in ti])
    y_cal = [y[i] for i in ci]
    y_eval = [y[i] for i in ei]
    raw_eval = [base.predict_proba(X[i]) for i in ei]
    eval_calibrated = bool(ci) and _has_two_classes(y_cal)
    if eval_calibrated:
        raw_cal = [base.predict_proba(X[i]) for i in ci]
        base.calibration = platt_fit(raw_cal, y_cal)
        cal_eval = [base.predict_proba(X[i]) for i in ei]
    else:
        cal_eval = raw_eval
    if ei:
        lines.append(
            f"independent 60/20/20 eval counts: fit={len(ti)}, "
            f"calibration={len(ci)}, eval={len(ei)}"
        )
        if eval_calibrated:
            lines.append(
                f"calibration (Platt, grouped by audit: 60/20/20 time-ordered): "
                f"Brier on INDEPENDENT eval raw={brier_score(raw_eval, y_eval):.4f} -> "
                f"calibrated={brier_score(cal_eval, y_eval):.4f}; "
                f"mean P(fail) raw={sum(raw_eval) / len(raw_eval):.4f} -> "
                f"{sum(cal_eval) / len(cal_eval):.4f} "
                f"(observed {sum(y_eval) / len(y_eval):.4f})"
            )
        else:
            lines.append(
                "calibration evaluation: UNCALIBRATED (calibration split lacks "
                f"two classes); Brier on INDEPENDENT eval raw="
                f"{brier_score(raw_eval, y_eval):.4f}"
            )

    # The saved artifact gets fresh weights on the first 80% of groups. Only
    # the final 20% fits Platt; the independent evaluation above is not reused.
    final_fit_idx = _indices_for_groups(meta, train_ranges | cal_ranges)
    final_cal_idx = ei
    final_y_cal = y_eval
    model = LogisticModel(len(FEATURE_NAMES), FEATURE_NAMES)
    model.fit([X[i] for i in final_fit_idx], [y[i] for i in final_fit_idx])
    final_calibrated = bool(final_cal_idx) and _has_two_classes(final_y_cal)
    if final_calibrated:
        raw_final_cal = [model.predict_proba(X[i]) for i in final_cal_idx]
        model.calibration = platt_fit(raw_final_cal, final_y_cal)
    n_calibration_examples = len(final_cal_idx) if final_calibrated else 0
    _write_model(model_path, model, n_calibration_examples)
    calibration_detail = (
        f"Platt calibration on {n_calibration_examples} examples"
        if final_calibrated
        else f"UNCALIBRATED (final {len(final_cal_idx)} calibration examples lack two classes)"
    )
    lines.append(
        f"model saved to {model_path} (fit on {len(final_fit_idx)} examples; "
        f"{calibration_detail}). Top coefficients:"
    )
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
