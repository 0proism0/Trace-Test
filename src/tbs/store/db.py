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
        self._migrate()

    def _migrate(self) -> None:
        """Add columns introduced after v1 to pre-existing databases."""
        cols = {r[1] for r in self.con.execute("PRAGMA table_info(test_stability)")}
        with self.con:
            if "union_json" not in cols:
                self.con.execute(
                    "ALTER TABLE test_stability ADD COLUMN union_json TEXT NOT NULL DEFAULT '[]'")
            if "inter_json" not in cols:
                self.con.execute(
                    "ALTER TABLE test_stability ADD COLUMN inter_json TEXT NOT NULL DEFAULT '[]'")
        acols = {r[1] for r in self.con.execute("PRAGMA table_info(audit_log)")}
        with self.con:
            if "flaky_missed_json" not in acols:
                self.con.execute(
                    "ALTER TABLE audit_log ADD COLUMN flaky_missed_json TEXT NOT NULL DEFAULT '[]'")

    def put_snapshot(self, record: TraceRecord) -> None:
        """Store a snapshot. If one already exists for this commit, MERGE by
        union (Phase 3): the stored trace is the union of all recording runs,
        which can only over-select — safe by construction. Per-test stability
        (Jaccard across runs) is tracked in test_stability."""
        existing = self.get_snapshot(record.commit)
        with self.con:
            # stability first: it must see THIS run's raw symbol sets
            # (_union_records mutates the record in place)
            self._update_stability(record)
        if existing is not None:
            record = _union_records(existing, record)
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
            # outcomes are append-only history (one row per run) — never merged
            self.con.executemany(
                "INSERT INTO outcomes VALUES (?, ?, ?, ?, ?)",
                [
                    (record.commit, t.test_id, t.outcome, t.duration_ms, time.time())
                    for t in record.tests.values()
                ],
            )

    def _update_stability(self, record: TraceRecord) -> None:
        """Track symbol-set Jaccard across runs of the same commit."""
        for t in record.tests.values():
            symset = {(f, s) for f, syms in t.symbols.items() for s in syms}
            row = self.con.execute(
                "SELECT runs, union_count, intersection_count, union_json, inter_json "
                "FROM test_stability WHERE commit_hash = ? AND test_id = ?",
                (record.commit, t.test_id),
            ).fetchone() if self._has_stability_sets() else None
            if row is None:
                self.con.execute(
                    "INSERT OR REPLACE INTO test_stability "
                    "(commit_hash, test_id, runs, union_count, intersection_count, "
                    " union_json, inter_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (record.commit, t.test_id, 1, len(symset), len(symset),
                     json.dumps(sorted(map(list, symset))),
                     json.dumps(sorted(map(list, symset)))),
                )
            else:
                runs, _, _, uj, ij = row
                union = {tuple(x) for x in json.loads(uj)} | symset
                inter = {tuple(x) for x in json.loads(ij)} & symset
                self.con.execute(
                    "UPDATE test_stability SET runs = ?, union_count = ?, "
                    "intersection_count = ?, union_json = ?, inter_json = ? "
                    "WHERE commit_hash = ? AND test_id = ?",
                    (runs + 1, len(union), len(inter),
                     json.dumps(sorted(map(list, union))),
                     json.dumps(sorted(map(list, inter))),
                     record.commit, t.test_id),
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

    # ---- Phase 3: flakiness, stability, audit ----

    def _has_stability_sets(self) -> bool:
        cols = {r[1] for r in self.con.execute("PRAGMA table_info(test_stability)")}
        return "union_json" in cols

    def flaky_tests(self, commit: str | None = None) -> list[tuple[str, int, int]]:
        """(test_id, passes, failures) for tests with BOTH pass and fail
        outcomes at the same commit — DeFlaker-style: same code, different
        result = flaky."""
        q = """
            SELECT test_id,
                   SUM(outcome = 'passed') AS p,
                   SUM(outcome IN ('failed','error')) AS f
            FROM outcomes {where}
            GROUP BY commit_hash, test_id
            HAVING p > 0 AND f > 0
        """.format(where="WHERE commit_hash = ?" if commit else "")
        rows = self.con.execute(q, (commit,) if commit else ()).fetchall()
        agg: dict[str, list[int]] = {}
        for tid, p, f in rows:
            a = agg.setdefault(tid, [0, 0])
            a[0] += p
            a[1] += f
        return sorted((tid, p, f) for tid, (p, f) in agg.items())

    def volatility(self, commit: str) -> list[tuple[str, int, float]]:
        """(test_id, runs, jaccard) sorted by ascending stability."""
        rows = self.con.execute(
            "SELECT test_id, runs, union_count, intersection_count "
            "FROM test_stability WHERE commit_hash = ?", (commit,),
        ).fetchall()
        out = [
            (tid, runs, (inter / union) if union else 1.0)
            for tid, runs, union, inter in rows
        ]
        return sorted(out, key=lambda x: x[2])

    def failing_tests_at(self, commit: str, repo: str | None = None,
                         max_walk: int = 50) -> set[str]:
        """Tests whose latest recorded outcome at `commit` (or its nearest
        snapshotted ancestor) was failed/error — the pre-existing failures."""
        target = commit
        if repo is not None:
            snap = self.nearest_snapshot(repo, commit, max_walk)
            if snap is None:
                return set()
            target = snap.commit
        rows = self.con.execute(
            "SELECT test_id, outcome FROM outcomes WHERE commit_hash = ? "
            "ORDER BY recorded_at", (target,),
        ).fetchall()
        latest: dict[str, str] = {}
        for tid, outcome in rows:
            latest[tid] = outcome
        return {tid for tid, o in latest.items() if o in ("failed", "error")}

    def put_audit(self, commit: str, range_desc: str, full_run: bool,
                  selected_count: int, failure_count: int, missed: list[str],
                  flaky_missed: list[str] | None = None) -> None:
        with self.con:
            self.con.execute(
                "INSERT INTO audit_log (commit_hash, range_desc, full_run, "
                "selected_count, failure_count, missed_json, flaky_missed_json, "
                "recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (commit, range_desc, int(full_run), selected_count,
                 failure_count, json.dumps(sorted(missed)),
                 json.dumps(sorted(flaky_missed or [])), time.time()),
            )

    def audit_summary(self) -> tuple[int, int]:
        """(number of audits, total missed tests)."""
        row = self.con.execute(
            "SELECT COUNT(*), COALESCE(SUM(json_array_length(missed_json)), 0) "
            "FROM audit_log WHERE full_run = 0"
        ).fetchone()
        return row[0], row[1]

    def get_cached_index(self, commit: str) -> dict | None:
        row = self.con.execute(
            "SELECT payload FROM index_cache WHERE commit_hash = ?", (commit,)
        ).fetchone()
        return json.loads(row[0]) if row else None

    def put_cached_index(self, commit: str, payload: dict) -> None:
        with self.con:
            self.con.execute(
                "INSERT OR REPLACE INTO index_cache VALUES (?, ?)",
                (commit, json.dumps(payload)),
            )

    def close(self) -> None:
        self.con.close()


def _union_records(old: TraceRecord, new: TraceRecord) -> TraceRecord:
    """Merge two recordings of the same commit by set union (safe direction)."""
    merged = new
    for tid, t in new.tests.items():
        if tid not in old.tests:
            continue
        o = old.tests[tid]
        for f, lines in o.coverage.items():
            t.coverage[f] = sorted(set(t.coverage.get(f, [])) | set(lines))
        for f, syms in o.symbols.items():
            t.symbols[f] = sorted(set(t.symbols.get(f, [])) | set(syms))
        t.file_deps = sorted(set(t.file_deps) | set(o.file_deps))
        t.duration_ms = max(t.duration_ms, o.duration_ms)
    for tid, o in old.tests.items():
        if tid not in merged.tests:
            merged.tests[tid] = o
    return merged
