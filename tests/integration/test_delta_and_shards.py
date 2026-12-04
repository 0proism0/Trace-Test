"""Phase 5 integration: delta recording and sharded recording."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tbs.diff.git_diff import get_diff
from tbs.recorder.delta import record
from tbs.recorder.runner import run_and_record
from tbs.select.engine import select
from tbs.store.db import SQLiteTraceStore

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


def _on_main() -> None:
    subprocess.run(["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True)


@pytest.fixture
def store(tmp_path):
    _on_main()
    s = SQLiteTraceStore(tmp_path / "t.db")
    s.put_snapshot(run_and_record(str(FIXTURE), python=sys.executable))
    yield s
    s.close()
    _on_main()


def test_delta_rerecords_only_affected_tests(store):
    subprocess.run(["git", "-C", str(FIXTURE), "checkout", "-q", "reg-03-lockout"],
                   check=True)
    stats = record(str(FIXTURE), store, python=sys.executable, delta=True)
    assert stats.mode == "delta"
    assert stats.rerecorded < 47, "delta re-recorded the whole suite"
    assert stats.total == 47, "delta snapshot must contain ALL tests"
    # fresh traces exist for the changed area
    snap = store.get_snapshot(stats.commit)
    assert "tests/test_auth.py::test_login_success" in snap.tests


def test_delta_noop_when_nothing_affected(store):
    subprocess.run(["git", "-C", str(FIXTURE), "checkout", "-q", "reg-15-comment-only"],
                   check=True)
    stats = record(str(FIXTURE), store, python=sys.executable, delta=True)
    assert stats.mode == "delta"
    assert stats.rerecorded == 0
    assert stats.total == 47


def test_delta_already_recorded_is_noop(store):
    stats = record(str(FIXTURE), store, python=sys.executable, delta=True)
    assert stats.mode == "noop"
    assert stats.rerecorded == 0


def test_shards_union_into_full_snapshot(store, tmp_path):
    s = SQLiteTraceStore(tmp_path / "sharded.db")
    record(str(FIXTURE), s, python=sys.executable, shard=(1, 2))
    record(str(FIXTURE), s, python=sys.executable, shard=(2, 2))
    snap = s.nearest_snapshot(str(FIXTURE), "HEAD")
    assert len(snap.tests) == 47, f"shards produced {len(snap.tests)} tests"
    # selection still works on the sharded snapshot
    diff = get_diff(str(FIXTURE), "main", "reg-03-lockout")
    sel = select(diff, s, repo=str(FIXTURE), seed=42)
    assert "tests/test_auth.py::test_account_locks_after_max_attempts" in sel.tests
    s.close()


@pytest.mark.skipif(not os.environ.get("TBS_PG_DSN"),
                    reason="set TBS_PG_DSN to run the Postgres backend test")
def test_postgres_backend_roundtrip(tmp_path):
    from tbs.store.pg import PostgresTraceStore

    s = PostgresTraceStore(os.environ["TBS_PG_DSN"])
    s.put_snapshot(run_and_record(str(FIXTURE), python=sys.executable))
    snap = s.nearest_snapshot(str(FIXTURE), "HEAD")
    assert len(snap.tests) == 47
    assert s.all_tests(snap.commit) == set(snap.tests)
    s.prune_snapshots(keep=0)   # cleanup after the test
    s.close()
