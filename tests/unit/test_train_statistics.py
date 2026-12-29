"""Focused statistical checks for shadow-model training and calibration."""

import json

import tbs.predict.train as train_module
from tbs.predict.features import FEATURE_NAMES
from tbs.predict.model import platt_fit
from tbs.predict.train import train, walk_forward_eval


def _synthetic_dataset(
    n_groups: int,
    rows_per_group: int,
    positives_per_group: int,
    one_class_groups: set[int] | None = None,
):
    one_class_groups = one_class_groups or set()
    X, y, meta = [], [], []
    for group in range(n_groups):
        for row in range(rows_per_group):
            label = int(group not in one_class_groups and row < positives_per_group)
            X.append([float(label), float(group)] + [0.0] * (len(FEATURE_NAMES) - 2))
            y.append(label)
            meta.append((f"audit-{group}", f"test-{row}"))
    return X, y, meta


def test_single_class_platt_calibration_is_undefined():
    assert platt_fit([], []) is None
    assert platt_fit([0.2, 0.8], [0, 0]) is None
    assert platt_fit([0.2, 0.8], [1, 1]) is None


def test_zero_positive_recall_is_na_and_raw_folds_are_counted(monkeypatch, tmp_path):
    X, y, meta = _synthetic_dataset(6, 2, 0)

    def unexpected_platt_fit(*args):
        raise AssertionError("one-class calibration must not call platt_fit")

    monkeypatch.setattr(train_module, "platt_fit", unexpected_platt_fit)
    curve, n_eval, n_pos, n_uncalibrated = walk_forward_eval(X, y, meta, n_folds=2)

    assert n_eval == 8
    assert n_pos == 0
    assert n_uncalibrated == 2
    assert curve and all(point.recall is None for point in curve)

    monkeypatch.setattr(train_module, "MIN_EXAMPLES", 1)
    monkeypatch.setattr(train_module, "MIN_POSITIVES", 0)
    monkeypatch.setattr(train_module, "build_dataset", lambda store, repo: (X, y, meta))
    output = train(None, "synthetic", tmp_path / "model.json")
    assert "N/A" in output
    assert "lower bound" not in output
    assert "RAW on 4 fold(s)" in output


def test_walk_forward_fit_calibration_and_eval_groups_are_separate(monkeypatch):
    X, y, meta = _synthetic_dataset(6, 2, 1)
    fit_calls = []
    calibration_calls = []

    def fake_fit(self, rows, labels):
        fit_calls.append({int(row[1]) for row in rows})

    def fake_predict(self, row):
        return row[1]

    def fake_platt(raw_scores, labels):
        calibration_calls.append(({int(score) for score in raw_scores}, set(labels)))
        return (1.0, 0.0)

    monkeypatch.setattr(train_module.LogisticModel, "fit", fake_fit)
    monkeypatch.setattr(train_module.LogisticModel, "predict_proba", fake_predict)
    monkeypatch.setattr(train_module, "platt_fit", fake_platt)

    _, n_eval, _, n_uncalibrated = walk_forward_eval(X, y, meta, n_folds=2)

    # Fold 1: fit audit 0, calibrate audit 1, evaluate audits 2..3.
    # Fold 2: fit audits 0..2, calibrate audit 3, evaluate audits 4..5.
    assert fit_calls == [{0}, {0, 1, 2}]
    assert calibration_calls == [({1}, {0, 1}), ({3}, {0, 1})]
    assert n_eval == 8
    assert n_uncalibrated == 0


def test_saved_model_has_fresh_eighty_twenty_fit_and_calibration_counts(monkeypatch, tmp_path):
    dataset = _synthetic_dataset(10, 20, 2)
    monkeypatch.setattr(train_module, "build_dataset", lambda store, repo: dataset)
    model_path = tmp_path / "model.json"

    output = train(None, "synthetic", model_path)
    payload = json.loads(model_path.read_text())

    # Evaluation remains 120/40/40; only the subsequently saved model is 160/40.
    assert "fit=120, calibration=40, eval=40" in output
    assert "fit on 160 examples; Platt calibration on 40 examples" in output
    assert payload["n_examples"] == 160
    assert payload["n_calibration_examples"] == 40
    assert payload["calibration"] is not None
    assert payload["calibration"] != [1.0, 0.0]
    assert "recall 100% by construction" not in output
    assert "SHADOW ONLY" in output


def test_small_group_fallback_is_serialized_as_uncalibrated(monkeypatch, tmp_path):
    dataset = _synthetic_dataset(5, 40, 4)
    monkeypatch.setattr(train_module, "build_dataset", lambda store, repo: dataset)
    model_path = tmp_path / "model.json"

    output = train(None, "synthetic", model_path)
    payload = json.loads(model_path.read_text())

    assert "model is UNCALIBRATED" in output
    assert payload["n_examples"] == 200
    assert payload["n_calibration_examples"] == 0
    assert payload["calibration"] is None


def test_one_class_independent_calibration_is_not_reported_as_fitted(monkeypatch, tmp_path):
    # Group 3 is the 20% calibration split for the six-group evaluation.
    dataset = _synthetic_dataset(6, 40, 4, one_class_groups={3})
    monkeypatch.setattr(train_module, "build_dataset", lambda store, repo: dataset)

    output = train(None, "synthetic", tmp_path / "model.json")

    assert "calibration evaluation: UNCALIBRATED" in output
    assert "calibration split lacks two classes" in output
