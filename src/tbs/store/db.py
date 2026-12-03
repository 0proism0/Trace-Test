"""Trace store interface + SQLite implementation."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import time
from abc import ABC, abstractmethod
from pathlib import Path

from tbs.recorder.runner import TraceRecord

_SCHEMA = (Path(__file__).parent / "schema.sql").read_text()


class TraceStore(ABC):
    """Storage interface. Everything above this line is storage-agnostic."""

    @abstractmethod
    def put_snapshot(self, record: TraceRecord) -> None: ...

    @abstractmethod
    def get_snapshot(self, commit: str) -> TraceRecord | None: ...

    @abstractmethod
    def nearest_snapshot(self, repo: str, commit: str, max_walk: int = 50) -> TraceRecord | None:
        """Most recent snapshot at `commit` or a first-parent ancestor."""

    @abstractmethod
    def put_outcomes(self, commit: str, outcomes: dict[str, tuple[str, int]]) -> None:
        """outcomes: test_id -> (outcome, duration_ms)"""

    @abstractmethod
    def close(self) -> None: ...


class SQLiteTraceStore(TraceStore):
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(self.path)
        self.con.executescript(_SCHEMA)

    def put_snapshot(self, record: TraceRecord) -> None:
        with self.con:
            self.con.execute(
                "INSERT OR REPLACE INTO snapshots VALUES (?, ?, ?, ?, ?)",
                (record.commit, record.env_fingerprint, record.recorded_at,
                 record.duration_ms_total, record.to_json()),
            )
            self.con.execute("DELETE FROM traces WHERE commit_hash = ?", (record.commit,))
            self.con.executemany(
                "INSERT INTO traces VALUES (?, ?, ?, ?)",
                [
                    (record.commit, t.test_id, fpath, json.dumps(lines))
                    for t in record.tests.values()
                    for fpath, lines in t.coverage.items()
                ],
            )
            self.con.executemany(
                "INSERT INTO outcomes VALUES (?, ?, ?, ?, ?)",
                [
                    (record.commit, t.test_id, t.outcome, t.duration_ms, time.time())
                    for t in record.tests.values()
                ],
            )

    def get_snapshot(self, commit: str) -> TraceRecord | None:
        row = self.con.execute(
            "SELECT record_json FROM snapshots WHERE commit_hash = ?", (commit,)
        ).fetchone()
        return TraceRecord.from_json(row[0]) if row else None

    def nearest_snapshot(self, repo: str, commit: str, max_walk: int = 50) -> TraceRecord | None:
        """Walk first-parent history from `commit` until a snapshot exists."""
        try:
            out = subprocess.run(
                ["git", "-C", repo, "rev-list", "--first-parent", f"--max-count={max_walk}", commit],
                check=True, capture_output=True, text=True,
            )
        except subprocess.CalledProcessError:
            return None
        for ancestor in out.stdout.split():
            rec = self.get_snapshot(ancestor)
            if rec is not None:
                return rec
        return None

    def put_outcomes(self, commit: str, outcomes: dict[str, tuple[str, int]]) -> None:
        with self.con:
            self.con.executemany(
                "INSERT INTO outcomes VALUES (?, ?, ?, ?, ?)",
                [(commit, tid, o, d, time.time()) for tid, (o, d) in outcomes.items()],
            )

    def tests_covering_files(self, commit: str, files: list[str]) -> set[str]:
        """The hot query: which tests touched any of these files at this snapshot."""
        if not files:
            return set()
        placeholders = ",".join("?" for _ in files)
        rows = self.con.execute(
            f"SELECT DISTINCT test_id FROM traces WHERE commit_hash = ? AND file_path IN ({placeholders})",
            [commit, *files],
        ).fetchall()
        return {r[0] for r in rows}

    def files_with_no_coverage(self, commit: str, files: list[str]) -> set[str]:
        """Changed files no test ever covered -> collection-time deps -> select all."""
        if not files:
            return set()
        placeholders = ",".join("?" for _ in files)
        rows = self.con.execute(
            f"SELECT DISTINCT file_path FROM traces WHERE commit_hash = ? AND file_path IN ({placeholders})",
            [commit, *files],
        ).fetchall()
        covered = {r[0] for r in rows}
        return set(files) - covered

    def all_tests(self, commit: str) -> set[str]:
        rows = self.con.execute(
            "SELECT DISTINCT test_id FROM traces WHERE commit_hash = ?", (commit,)
        ).fetchall()
        return {r[0] for r in rows}

    def close(self) -> None:
        self.con.close()
