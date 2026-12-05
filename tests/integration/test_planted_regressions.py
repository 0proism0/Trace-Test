"""THE GATE: every planted regression's expected failures must be selected.

Runs `tbs record` once against the fixture repo's main branch, then checks
selection for each reg-* branch against the ground-truth manifest.
A failure here means the selector would have shipped a regression: never merge.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tbs.diff.git_diff import get_diff
from tbs.recorder.runner import run_and_record
from tbs.select.engine import select
from tbs.store.db import SQLiteTraceStore

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"
MANIFEST = json.loads(
    (Path(__file__).resolve().parent.parent / "fixtures" / "manifest.json").read_text()
)


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    """Record traces on main once, store in a temp db."""
    subprocess.run(["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True)
    record = run_and_record(str(FIXTURE), python=sys.executable)
    db_path = tmp_path_factory.mktemp("tbs") / "traces.db"
    s = SQLiteTraceStore(db_path)
    s.put_snapshot(record)
    yield s
    s.close()


def _select(store, branch: str):
    diff = get_diff(str(FIXTURE), "main", branch)
    return select(diff, store, repo=str(FIXTURE), canary_rate=0.05, seed=42)


@pytest.mark.parametrize("branch", sorted(MANIFEST["regressions"].keys()))
def test_expected_failures_are_selected(store, branch):
    spec = MANIFEST["regressions"][branch]
    sel = _select(store, branch)
    if sel.full_run:
        return  # full run is always safe
    missing = set(spec["expected_failures"]) - set(sel.tests)
    assert not missing, (
        f"FALSE SKIP on {branch}: selector missed {sorted(missing)}. Notes: {sel.notes}"
    )


def test_constants_change_selects_all(store):
    """reg-01 touches an import-time file: must trigger select-all (R5)."""
    sel = _select(store, "reg-01-discount-rate")
    assert sel.full_run or any("R5" in n for n in sel.notes)


def test_env_config_change_selects_all(store):
    """reg-07 changes .env.example: Phase 1 conservatism must select all."""
    sel = _select(store, "reg-07-config-env")
    assert sel.full_run or len(sel.tests) == len(store.all_tests(sel.snapshot_commit))


def test_selection_is_deterministic(store):
    s1 = _select(store, "reg-03-lockout")
    s2 = _select(store, "reg-03-lockout")
    assert s1.tests == s2.tests


def test_auth_change_does_not_select_everything(store):
    """Sanity: selection should actually save work on a narrow change."""
    sel = _select(store, "reg-03-lockout")
    total = len(store.all_tests(sel.snapshot_commit))
    assert len(sel.tests) < total, "narrow change selected the entire suite"


@pytest.mark.parametrize(
    "branch",
    [
        "reg-11-item-count",
        "reg-12-available",
        "reg-13-sent-to",
        "reg-14-order-history",
    ],
)
def test_symbol_level_savings(store, branch):
    """Symbol-level selection must beat file-level: a one-function change in a
    multi-function module must not select every test covering that file."""
    sel = _select(store, branch)
    assert not sel.full_run
    total = len(store.all_tests(sel.snapshot_commit))
    assert len(sel.tests) <= total // 3, (
        f"{branch}: symbol-level selection picked {len(sel.tests)}/{total} "
        f"— no better than file-level"
    )


def test_comment_only_change_selects_almost_nothing(store):
    """reg-15 is a comment-only change: AST-hash diff must yield no selection
    beyond canaries."""
    sel = _select(store, "reg-15-comment-only")
    assert not sel.full_run
    non_canary = set(sel.tests) - set(sel.canaries)
    assert not non_canary, f"comment-only change selected {sorted(non_canary)}"
