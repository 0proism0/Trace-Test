"""Experimental direct-store PostgreSQL prototype (Phase 5).

Uses pg8000 (pure Python, no native deps) and zlib-compressed data. This is not
feature-compatible with the current SQLite CLI contract: the CLI deliberately
rejects TBS_PG_DSN rather than exposing partial recording, audit, or selection
semantics. Direct-store tests run only when a live DSN is available.
"""

from __future__ import annotations

import json
import subprocess
import time
import zlib
from urllib.parse import urlparse

from tbs.recorder.runner import TraceRecord
from tbs.store.db import TraceStore, _pack, _pack_strs, _union_records, _unpack, _unpack_strs

_DDL = """
CREATE TABLE IF NOT EXISTS snapshots (
    commit_hash TEXT PRIMARY KEY, env_fingerprint TEXT NOT NULL,
    recorded_at DOUBLE PRECISION NOT NULL, duration_ms INTEGER NOT NULL,
    record_json BYTEA NOT NULL);
CREATE TABLE IF NOT EXISTS trace_files (
    commit_hash TEXT NOT NULL, file_path TEXT NOT NULL, test_ids BYTEA NOT NULL,
    PRIMARY KEY (commit_hash, file_path));
CREATE INDEX IF NOT EXISTS idx_trace_files_file ON trace_files(file_path);
CREATE TABLE IF NOT EXISTS outcomes (
    commit_hash TEXT NOT NULL, test_id TEXT NOT NULL, outcome TEXT NOT NULL,
    duration_ms INTEGER, recorded_at DOUBLE PRECISION NOT NULL);
CREATE INDEX IF NOT EXISTS idx_outcomes_test ON outcomes(test_id);
CREATE TABLE IF NOT EXISTS test_stability (
    commit_hash TEXT NOT NULL, test_id TEXT NOT NULL,
    runs INTEGER NOT NULL, union_count INTEGER NOT NULL,
    intersection_count INTEGER NOT NULL,
    union_json BYTEA NOT NULL, inter_json BYTEA NOT NULL,
    PRIMARY KEY (commit_hash, test_id));
CREATE TABLE IF NOT EXISTS audit_log (
    id SERIAL PRIMARY KEY, commit_hash TEXT NOT NULL, range_desc TEXT NOT NULL,
    full_run INTEGER NOT NULL, selected_count INTEGER NOT NULL,
    failure_count INTEGER NOT NULL, missed_json TEXT NOT NULL,
    flaky_missed_json TEXT NOT NULL DEFAULT '[]',
    recorded_at DOUBLE PRECISION NOT NULL, prediction_time DOUBLE PRECISION);
ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS prediction_time DOUBLE PRECISION;
ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS flaky_missed_json TEXT NOT NULL DEFAULT '[]';
CREATE TABLE IF NOT EXISTS index_cache (
    commit_hash TEXT PRIMARY KEY, payload BYTEA NOT NULL);
"""


class PostgresTraceStore(TraceStore):
    def __init__(self, dsn: str):
        import pg8000.dbapi  # type: ignore[import-not-found]

        u = urlparse(dsn)
        self.con = pg8000.dbapi.connect(
            user=u.username,
            password=u.password,
            host=u.hostname or "localhost",
            port=u.port or 5432,
            database=u.path.lstrip("/"),
        )
        self.con.autocommit = True
        for statement in _DDL.split(";"):
            if statement.strip():
                self._exec(statement)

    # pg8000 uses %s; keep SQL in the SQLite-ish style for readability
    @staticmethod
    def _q(sql: str) -> str:
        return sql.replace("?", "%s")

    def _exec(self, sql: str, params=()):
        cur = self.con.cursor()
        try:
            cur.execute(self._q(sql), tuple(params))
            return cur.fetchall() if cur.description else []
        finally:
            cur.close()

    def query(self, sql: str, params=()):
        """Execute a database-independent read query."""
        return self._exec(sql, params)

    # ---- snapshots ----
    def put_snapshot(self, record: TraceRecord) -> None:
        existing = self.get_snapshot(record.commit)
        self._update_stability(record)
        if existing is not None:
            record = _union_records(existing, record)
        self._exec(
            "INSERT INTO snapshots VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (commit_hash) DO UPDATE SET "
            "env_fingerprint=EXCLUDED.env_fingerprint, "
            "recorded_at=EXCLUDED.recorded_at, duration_ms=EXCLUDED.duration_ms, "
            "record_json=EXCLUDED.record_json",
            (
                record.commit,
                record.env_fingerprint,
                record.recorded_at,
                record.duration_ms_total,
                zlib.compress(record.to_json().encode()),
            ),
        )
        self._exec("DELETE FROM trace_files WHERE commit_hash = ?", (record.commit,))
        by_file: dict[str, set[str]] = {}
        for t in record.tests.values():
            for fpath in t.coverage:
                by_file.setdefault(fpath, set()).add(t.test_id)
        for fpath, tids in by_file.items():
            self._exec(
                "INSERT INTO trace_files VALUES (?, ?, ?)", (record.commit, fpath, _pack_strs(tids))
            )
        for t in record.tests.values():
            self._exec(
                "INSERT INTO outcomes VALUES (?, ?, ?, ?, ?)",
                (record.commit, t.test_id, t.outcome, t.duration_ms, time.time()),
            )

    def get_snapshot(self, commit: str, as_of: float | None = None) -> TraceRecord | None:
        sql = "SELECT record_json FROM snapshots WHERE commit_hash = ?"
        params: tuple = (commit,)
        if as_of is not None:
            sql += " AND recorded_at < ?"
            params = (commit, as_of)
        rows = self._exec(sql, params)
        return TraceRecord.from_json(zlib.decompress(bytes(rows[0][0])).decode()) if rows else None

    def nearest_snapshot(
        self, repo: str, commit: str, max_walk: int = 50, as_of: float | None = None
    ) -> TraceRecord | None:
        try:
            out = subprocess.run(
                [
                    "git",
                    "-C",
                    repo,
                    "rev-list",
                    "--first-parent",
                    f"--max-count={max_walk}",
                    commit,
                ],
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError:
            return None
        if as_of is not None:
            have = {
                r[0]
                for r in self._exec(
                    "SELECT commit_hash FROM snapshots WHERE recorded_at < ?", (as_of,)
                )
            }
        else:
            have = {r[0] for r in self._exec("SELECT commit_hash FROM snapshots")}
        for ancestor in out.stdout.split():
            if ancestor in have:
                return self.get_snapshot(ancestor, as_of=as_of)
        return None

    # ---- file index ----
    def tests_covering_files(self, commit: str, files: list[str]) -> set[str]:
        out: set[str] = set()
        for f in files:
            for (blob,) in self._exec(
                "SELECT test_ids FROM trace_files WHERE commit_hash = ? AND file_path = ?",
                (commit, f),
            ):
                out |= _unpack_strs(bytes(blob))
        return out

    def files_with_no_coverage(self, commit: str, files: list[str]) -> set[str]:
        covered = {
            r[0]
            for r in self._exec(
                "SELECT file_path FROM trace_files WHERE commit_hash = ?", (commit,)
            )
        }
        return set(files) - covered

    def all_tests(self, commit: str) -> set[str]:
        out: set[str] = set()
        for (blob,) in self._exec(
            "SELECT test_ids FROM trace_files WHERE commit_hash = ?", (commit,)
        ):
            out |= _unpack_strs(bytes(blob))
        return out

    # ---- outcomes / stability / audit ----
    def put_outcomes(
        self, commit: str, outcomes: dict[str, tuple[str, int]], audit_id: int | None = None
    ) -> None:
        for tid, (o, d) in outcomes.items():
            self._exec(
                "INSERT INTO outcomes VALUES (?, ?, ?, ?, ?)", (commit, tid, o, d, time.time())
            )

    def _update_stability(self, record: TraceRecord) -> None:
        for t in record.tests.values():
            symset = {(f, s) for f, syms in t.symbols.items() for s in syms}
            rows = self._exec(
                "SELECT runs, union_json, inter_json FROM test_stability "
                "WHERE commit_hash = ? AND test_id = ?",
                (record.commit, t.test_id),
            )
            if not rows:
                self._exec(
                    "INSERT INTO test_stability VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        record.commit,
                        t.test_id,
                        1,
                        len(symset),
                        len(symset),
                        _pack(symset),
                        _pack(symset),
                    ),
                )
            else:
                runs, uj, ij = rows[0]
                union = _unpack(bytes(uj)) | symset
                inter = _unpack(bytes(ij)) & symset
                self._exec(
                    "UPDATE test_stability SET runs = ?, union_count = ?, "
                    "intersection_count = ?, union_json = ?, inter_json = ? "
                    "WHERE commit_hash = ? AND test_id = ?",
                    (
                        runs + 1,
                        len(union),
                        len(inter),
                        _pack(union),
                        _pack(inter),
                        record.commit,
                        t.test_id,
                    ),
                )

    def flaky_tests(
        self, commit: str | None = None, as_of: float | None = None
    ) -> list[tuple[str, int, int]]:
        where: list[str] = []
        params: list = []
        if commit:
            where.append("commit_hash = ?")
            params.append(commit)
        if as_of is not None:
            where.append("recorded_at < ?")
            params.append(as_of)
        q = (
            "SELECT test_id, "
            "SUM(CASE WHEN outcome = 'passed' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN outcome IN ('failed','error') THEN 1 ELSE 0 END) "
            "FROM outcomes "
        )
        if where:
            q += "WHERE " + " AND ".join(where) + " "
        q += "GROUP BY commit_hash, test_id"
        agg: dict[str, list[int]] = {}
        for tid, p, f in self._exec(q, params):
            if p and f:
                a = agg.setdefault(tid, [0, 0])
                a[0] += p
                a[1] += f
        return sorted((tid, p, f) for tid, (p, f) in agg.items())

    def volatility(self, commit: str):
        rows = self._exec(
            "SELECT test_id, runs, union_count, intersection_count "
            "FROM test_stability WHERE commit_hash = ?",
            (commit,),
        )
        return sorted(
            [(tid, runs, (inter / union) if union else 1.0) for tid, runs, union, inter in rows],
            key=lambda x: x[2],
        )

    def put_audit(
        self,
        commit: str,
        range_desc: str,
        full_run: bool,
        selected_count: int,
        failure_count: int,
        missed: list[str],
        flaky_missed: list[str] | None = None,
        prediction_time: float | None = None,
    ) -> None:
        self._exec(
            "INSERT INTO audit_log (commit_hash, range_desc, full_run, "
            "selected_count, failure_count, missed_json, flaky_missed_json, "
            "recorded_at, prediction_time) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                commit,
                range_desc,
                int(full_run),
                selected_count,
                failure_count,
                json.dumps(sorted(missed)),
                json.dumps(sorted(flaky_missed or [])),
                time.time(),
                prediction_time,
            ),
        )

    def audit_summary(self) -> tuple[int, int, int]:
        rows = self._exec("SELECT missed_json FROM audit_log WHERE full_run = 0")
        n_with_miss = sum(1 for r in rows if json.loads(r[0]))
        total = sum(len(json.loads(r[0])) for r in rows)
        return len(rows), n_with_miss, total

    def failing_tests_at(
        self,
        commit: str,
        repo: str | None = None,
        max_walk: int = 50,
        as_of: float | None = None,
    ) -> set[str]:
        """Return failures known before the specified cutoff."""
        target = commit
        # 评审：as_of 与符号解析正交——传 as_of 时也必须解析 base
        if repo is not None:
            snap = self.nearest_snapshot(repo, commit, max_walk, as_of=as_of)
            if snap is None:
                return set()
            target = snap.commit
        query = "SELECT test_id, outcome FROM outcomes WHERE commit_hash = ?"
        params: list = [target]
        if as_of is not None:
            query += " AND recorded_at < ?"
            params.append(as_of)
        query += " ORDER BY recorded_at"
        latest: dict[str, str] = {}
        for tid, outcome in self._exec(query, params):
            latest[tid] = outcome
        return {tid for tid, o in latest.items() if o in ("failed", "error")}

    def outcome_counts_at(self, commit: str) -> dict[str, tuple[int, int]]:
        """Per-test (fail_count, pass_count) at a commit."""
        rows = self._exec("SELECT test_id, outcome FROM outcomes WHERE commit_hash = ?", (commit,))
        counts: dict[str, list[int]] = {}
        for tid, outcome in rows:
            c = counts.setdefault(tid, [0, 0])
            if outcome in ("failed", "error"):
                c[0] += 1
            elif outcome == "passed":
                c[1] += 1
        return {tid: (f, p) for tid, (f, p) in counts.items()}

    # ---- cache / retention ----
    def get_cached_index(self, commit: str) -> dict | None:
        rows = self._exec("SELECT payload FROM index_cache WHERE commit_hash = ?", (commit,))
        return json.loads(zlib.decompress(bytes(rows[0][0])).decode()) if rows else None

    def put_cached_index(self, commit: str, payload: dict) -> None:
        self._exec(
            "INSERT INTO index_cache VALUES (?, ?) ON CONFLICT (commit_hash) "
            "DO UPDATE SET payload = EXCLUDED.payload",
            (commit, zlib.compress(json.dumps(payload).encode())),
        )

    def prune_snapshots(self, keep: int = 10) -> int:
        rows = self._exec("SELECT commit_hash FROM snapshots ORDER BY recorded_at DESC")
        doomed = [r[0] for r in rows[keep:]]
        for c in doomed:
            for table in ("snapshots", "trace_files", "test_stability", "index_cache"):
                self._exec(f"DELETE FROM {table} WHERE commit_hash = ?", (c,))
        return len(doomed)

    def close(self) -> None:
        self.con.close()
