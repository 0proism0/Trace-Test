"""Tests for the fix batch: worktree support, index cache, deterministic
canaries, xdist recording."""

import sys
from pathlib import Path

import pytest

from tbs.diff.git_diff import get_diff
from tbs.diff.imports import build_static_index
from tbs.diff.symbols import semantic_diff
from tbs.recorder.runner import run_and_record
from tbs.select.engine import select
from tbs.store.db import SQLiteTraceStore

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


def test_worktree_diff_detects_uncommitted_change():
    target = FIXTURE / "app" / "cart.py"
    original = target.read_text()
    try:
        target.write_text(
            original.replace(
                "return round(sub * DISCOUNT_RATE, 2)", "return round(sub * DISCOUNT_RATE * 2, 2)"
            )
        )
        diff = get_diff(str(FIXTURE), "main", "WORKTREE")
        assert any(c.path == "app/cart.py" for c in diff.changes)
        assert diff.head == "WORKTREE"
        # semantic diff against the working tree finds the changed symbol
        change = semantic_diff(original, target.read_text())
        assert "discount" in change.modified
    finally:
        target.write_text(original)


def test_index_cache_roundtrip(tmp_path):
    store = SQLiteTraceStore(tmp_path / "t.db")
    idx1 = build_static_index(str(FIXTURE), "main", store=store)
    # wipe the in-process memo: second build must come from the DB cache
    from tbs.diff import imports as imports_mod

    imports_mod._INDEX_CACHE.clear()
    idx2 = build_static_index(str(FIXTURE), "main", store=store)
    assert idx1.py_files == idx2.py_files
    assert idx1.references == idx2.references
    assert idx1.imports == idx2.imports
    assert store.get_cached_index(idx1.commit) is not None
    store.close()


def test_canaries_deterministic_without_seed(tmp_path):
    record = run_and_record(str(FIXTURE), python=sys.executable)
    store = SQLiteTraceStore(tmp_path / "t.db")
    store.put_snapshot(record)
    diff = get_diff(str(FIXTURE), "main", "reg-03-lockout")
    s1 = select(diff, store, repo=str(FIXTURE))  # seed=None
    s2 = select(diff, store, repo=str(FIXTURE))
    assert s1.tests == s2.tests
    assert s1.canaries == s2.canaries
    store.close()


@pytest.mark.slow
def test_xdist_recording_captures_all_tests(tmp_path):
    pytest.importorskip("xdist", reason="pytest-xdist not installed")
    record = run_and_record(str(FIXTURE), python=sys.executable, pytest_args=["-n", "2"])
    assert len(record.tests) == 47, f"xdist recording lost tests: {len(record.tests)}/47"
    t = record.tests["tests/test_cart.py::test_discount_above_threshold"]
    assert "app/cart.py" in t.coverage
