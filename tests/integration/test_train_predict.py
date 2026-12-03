"""Phase 4 integration: dataset building, training gate, shadow prediction."""

import subprocess
import sys
from pathlib import Path

import pytest

from tbs.predict.features import FEATURE_NAMES, FeatureExtractor, build_dataset
from tbs.predict.train import load_model, train
from tbs.diff.git_diff import get_diff
from tbs.store.db import SQLiteTraceStore

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    subprocess.run(["git", "-C", str(FIXTURE), "checkout", "-q", "main"],
                   check=True)
    s = SQLiteTraceStore(tmp_path_factory.mktemp("tbs4") / "traces.db")
    yield s
    s.close()


def test_dataset_empty_without_audits(store):
    X, y, meta = build_dataset(store, str(FIXTURE))
    assert X == [] and y == [] and meta == []


def test_train_refuses_without_data(store, tmp_path):
    out = train(store, str(FIXTURE), tmp_path / "model.json")
    assert "NOT ENOUGH DATA" in out
    assert not (tmp_path / "model.json").exists()


def test_feature_vector_shape_and_values(store):
    diff = get_diff(str(FIXTURE), "main", "reg-03-lockout")
    # snapshot may be absent in this fresh store; features must still work
    extractor = FeatureExtractor(store, str(FIXTURE), diff)
    vec = extractor.features_for("tests/test_auth.py::test_login_success")
    assert len(vec) == len(FEATURE_NAMES)
    assert all(isinstance(v, float) for v in vec)


def test_load_model_missing(tmp_path):
    assert load_model(tmp_path / "nope.json") is None
