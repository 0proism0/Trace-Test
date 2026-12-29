"""End-to-end coverage for the exact CI execution command."""

import sqlite3
import subprocess
import sys
from pathlib import Path

from tbs import cli


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_documented_ci_run_executes_new_test_without_snapshot(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "tests@example.com")
    _git(repo, "config", "user.name", "TBS Tests")
    tests = repo / "tests"
    tests.mkdir()
    (tests / "test_existing.py").write_text("def test_existing():\n    assert True\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD")

    # The published PR workflow must not mistake a new untracked test, or the
    # resulting full-run fallback, for an empty selection.
    (tests / "test_new.py").write_text("def test_new():\n    assert True\n")

    assert cli.main(["run", base, "--repo", str(repo), "--python", sys.executable]) == 0

    con = sqlite3.connect(repo / ".tbs" / "traces.db")
    try:
        outcomes = {
            row[0]
            for row in con.execute("SELECT test_id FROM outcomes WHERE commit_hash = ?", (base,))
        }
        assert outcomes == {
            "tests/test_existing.py::test_existing",
            "tests/test_new.py::test_new",
        }
        assert con.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 0
    finally:
        con.close()
