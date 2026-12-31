"""Trace store interface + SQLite implementation."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import time
import zlib
from abc import ABC, abstractmethod
from pathlib import Path

from tbs.recorder.runner import SCHEMA_VERSION, TestTrace, TraceRecord

_SCHEMA = (Path(__file__).parent / "schema.sql").read_text()


class TraceStoreCorruptionError(RuntimeError):
    """A published trace cannot be reconstructed without loss or ambiguity."""


def _pack(symset: set[tuple[str, str]]) -> bytes:
    """Compress a set of (file, symbol) pairs for storage."""
    return zlib.compress(json.dumps(sorted([list(p) for p in symset])).encode())


def _unpack(raw) -> set[tuple[str, str]]:
    """Read a packed set; tolerates legacy plain-JSON rows."""
    if isinstance(raw, bytes):
        raw = zlib.decompress(raw).decode()
    return {tuple(x) for x in json.loads(raw)}


def _pack_strs(items: set[str]) -> bytes:
    return zlib.compress(json.dumps(sorted(items)).encode())


def _unpack_strs(raw) -> set[str]:
    if isinstance(raw, bytes):
        raw = zlib.decompress(raw).decode()
    return set(json.loads(raw))


class TraceStore(ABC):
    """Storage interface. Everything above this line is storage-agnostic."""

    @abstractmethod
    def put_snapshot(self, record: TraceRecord) -> None: ...

    @abstractmethod
    def get_snapshot(self, commit: str, as_of: float | None = None) -> TraceRecord | None: ...

    @abstractmethod
    def nearest_snapshot(
        self, repo: str, commit: str, max_walk: int = 50, as_of: float | None = None
    ) -> TraceRecord | None:
        """Most recent snapshot at `commit` or a first-parent ancestor."""

    @abstractmethod
    def put_outcomes(
        self, commit: str, outcomes: dict[str, tuple[str, int]], audit_id: int | None = None
    ) -> None:
        """outcomes: test_id -> (outcome, duration_ms); audit_id 关联审计。"""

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
        with self.con:
            scols = {r[1] for r in self.con.execute("PRAGMA table_info(snapshots)")}
            if "manifest_id" not in scols:
                self.con.execute("ALTER TABLE snapshots ADD COLUMN manifest_id TEXT")
            gcols = {r[1] for r in self.con.execute("PRAGMA table_info(publication_generations)")}
            if "recorded_at" not in gcols:
                self.con.execute("ALTER TABLE publication_generations ADD COLUMN recorded_at REAL")
            pcols = {r[1] for r in self.con.execute("PRAGMA table_info(pending_snapshots)")}
            if "manifest_json" not in pcols:
                self.con.execute("ALTER TABLE pending_snapshots ADD COLUMN manifest_json TEXT")
            ocols = {r[1] for r in self.con.execute("PRAGMA table_info(outcomes)")}
            if "audit_id" not in ocols:
                self.con.execute("ALTER TABLE outcomes ADD COLUMN audit_id INTEGER")
            if "execution_id" not in ocols:
                self.con.execute("ALTER TABLE outcomes ADD COLUMN execution_id TEXT")
            rcols = {r[1] for r in self.con.execute("PRAGMA table_info(trace_runs)")}
            if "execution_id" not in rcols:
                self.con.execute("ALTER TABLE trace_runs ADD COLUMN execution_id TEXT")
            vcols = {r[1] for r in self.con.execute("PRAGMA table_info(snapshot_versions)")}
            if "run_id" not in vcols:
                self.con.execute("ALTER TABLE snapshot_versions ADD COLUMN run_id TEXT")
            dcols = {r[1] for r in self.con.execute("PRAGMA table_info(trace_delta)")}
            # 评审：必须检查真实主键，不能只查列是否存在——中间态数据库
            # 已有 manifest_id 列但旧主键仍在，需要同样重建。
            pk_cols = [r[1] for r in self.con.execute("PRAGMA table_info(trace_delta)") if r[5]]
            if "manifest_id" not in pk_cols:
                # Resolve legacy rows before changing any DDL. A commit hash is not
                # a generation identity, so only an unambiguous manifest may supply
                # a missing ID.
                id_expr = "manifest_id, " if "manifest_id" in dcols else ""
                old_rows = self.con.execute(
                    f"SELECT {id_expr}commit_hash, test_id, blob_hash FROM trace_delta"
                ).fetchall()
                migrated_rows: list[tuple[str, str, str, str]] = []
                for old_row in old_rows:
                    if "manifest_id" in dcols:
                        legacy_mid, commit, test_id, blob_hash = old_row
                    else:
                        legacy_mid = None
                        commit, test_id, blob_hash = old_row
                    if legacy_mid:
                        mid = legacy_mid
                    else:
                        candidates = [
                            r[0]
                            for r in self.con.execute(
                                "SELECT DISTINCT manifest_id FROM manifests WHERE commit_hash = ?",
                                (commit,),
                            )
                        ]
                        if len(candidates) != 1:
                            raise ValueError(
                                "cannot migrate trace_delta row with missing manifest_id: "
                                f"commit {commit!r}, test {test_id!r} has "
                                f"{len(candidates)} candidate manifests"
                            )
                        mid = candidates[0]
                    migrated_rows.append((mid, commit, test_id, blob_hash))

                self.con.execute("""
                    CREATE TABLE trace_delta_new (
                        manifest_id TEXT NOT NULL,
                        commit_hash TEXT NOT NULL,
                        test_id TEXT NOT NULL,
                        blob_hash TEXT NOT NULL,
                        PRIMARY KEY (manifest_id, test_id)
                    )
                """)
                self.con.executemany(
                    "INSERT INTO trace_delta_new "
                    "(manifest_id, commit_hash, test_id, blob_hash) VALUES (?, ?, ?, ?)",
                    migrated_rows,
                )
                self.con.execute("DROP TABLE trace_delta")
                self.con.execute("ALTER TABLE trace_delta_new RENAME TO trace_delta")
            mcols = {r[1] for r in self.con.execute("PRAGMA table_info(manifests)")}
            if "parent_commit" not in mcols:
                self.con.execute("ALTER TABLE manifests ADD COLUMN parent_commit TEXT")
            if "is_checkpoint" not in mcols:
                self.con.execute("ALTER TABLE manifests ADD COLUMN is_checkpoint INTEGER DEFAULT 0")
            # 唯一约束对已有重复数据的数据库跳过（新库必然成功）
            for ddl in (
                (
                    "CREATE UNIQUE INDEX IF NOT EXISTS ux_outcomes_exec "
                    "ON outcomes(execution_id) WHERE execution_id IS NOT NULL"
                ),
                (
                    "CREATE UNIQUE INDEX IF NOT EXISTS ux_trace_runs_exec "
                    "ON trace_runs(execution_id) WHERE execution_id IS NOT NULL"
                ),
            ):
                try:
                    self.con.execute(ddl)
                except sqlite3.OperationalError:
                    pass
            if "updated_at" not in pcols:
                self.con.execute("ALTER TABLE pending_snapshots ADD COLUMN updated_at REAL")
            acols = {r[1] for r in self.con.execute("PRAGMA table_info(audit_log)")}
            if "status" not in acols:
                # 旧数据视为已定稿；新审计 pending -> finalized
                self.con.execute(
                    "ALTER TABLE audit_log ADD COLUMN status TEXT NOT NULL DEFAULT 'finalized'"
                )
            for col, decl in (
                ("base_commit", "TEXT"),
                ("head_commit", "TEXT"),
                ("policy_version", "TEXT"),
                ("worktree_patch", "TEXT"),
            ):
                if col not in acols:
                    self.con.execute(f"ALTER TABLE audit_log ADD COLUMN {col} {decl}")
        cols = {r[1] for r in self.con.execute("PRAGMA table_info(test_stability)")}
        with self.con:
            if "union_json" not in cols:
                self.con.execute(
                    "ALTER TABLE test_stability ADD COLUMN union_json TEXT NOT NULL DEFAULT '[]'"
                )
            if "inter_json" not in cols:
                self.con.execute(
                    "ALTER TABLE test_stability ADD COLUMN inter_json TEXT NOT NULL DEFAULT '[]'"
                )
        acols = {r[1] for r in self.con.execute("PRAGMA table_info(audit_log)")}
        with self.con:
            if "flaky_missed_json" not in acols:
                self.con.execute(
                    "ALTER TABLE audit_log ADD COLUMN flaky_missed_json TEXT NOT NULL DEFAULT '[]'"
                )
            if "prediction_time" not in acols:
                self.con.execute("ALTER TABLE audit_log ADD COLUMN prediction_time REAL")

    def put_snapshot(
        self,
        record: TraceRecord,
        executed: set[str] | None = None,
        complete: bool = True,
        publish: bool = True,
        artifact: bool = True,
        merge_existing: bool = True,
    ) -> None:
        """Store one execution and, when requested, publish its union-merged view.

        Raw execution evidence is captured before ``_union_fresh_universe``
        mutates the incoming record.  A same-run retry is validated against its
        immutable generation before any write.
        """
        if not complete:
            raise ValueError("incomplete recording run: snapshot rejected")
        mid = _manifest_id(record)
        with self.con:
            publication_only = executed == set() and not artifact
            self._conflict_check(record, mid, use_raw=not publication_only)
            if self._manifest_published(mid):
                return
            fresh = set(record.tests) if executed is None else executed
            self._store_snapshot_version(record, artifact=artifact)
            existing = self.get_snapshot(record.commit) if publish and merge_existing else None

            # Stability must see this run's raw symbol sets, before union.
            self._update_stability(record, only=fresh)
            self._store_raw_runs(record, only=fresh)
            self._store_outcomes(record, only=fresh)
            if existing is not None and publish and merge_existing:
                record = _union_fresh_universe(existing, record)
            if not publish:
                return
            self._write_publication(record, mid, streaming=False)

    def _store_snapshot_version(self, record: TraceRecord, artifact: bool = True) -> None:
        """Persist the raw run once, before any publication union mutates it."""
        if not artifact:
            return
        run_key = _run_key(record)
        duplicate = self.con.execute(
            "SELECT 1 FROM snapshot_versions WHERE run_id = ? LIMIT 1", (run_key,)
        ).fetchone()
        if duplicate:
            return
        self.con.execute(
            "INSERT INTO snapshot_versions (commit_hash, env_fingerprint, "
            "recorded_at, duration_ms, record_json, run_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                record.commit,
                record.env_fingerprint,
                record.recorded_at,
                record.duration_ms_total,
                sqlite3.Binary(zlib.compress(record.to_json().encode())),
                run_key,
            ),
        )

    def _manifest_published(self, mid: str) -> bool:
        return (
            self.con.execute(
                "SELECT 1 FROM manifests WHERE manifest_id = ? AND status = 'published'",
                (mid,),
            ).fetchone()
            is not None
        )

    def _conflict_check(self, record: TraceRecord, mid: str, use_raw: bool = True) -> None:
        """Require same-run retries to reproduce their immutable raw evidence."""
        raw_row = (
            self.con.execute(
                "SELECT record_json FROM snapshot_versions WHERE run_id = ? ORDER BY id LIMIT 1",
                (_run_key(record),),
            ).fetchone()
            if use_raw
            else None
        )
        if raw_row is not None:
            stored_record = TraceRecord.from_json(zlib.decompress(raw_row[0]).decode())
            self._assert_exact_retry(record, stored_record.tests, mid, check_execution=True)
            if stored_record.commit != record.commit:
                raise ValueError(f"retry with conflicting commit for manifest {mid}")
            if stored_record.env_fingerprint != record.env_fingerprint:
                raise ValueError(f"retry with conflicting environment for manifest {mid}")
            if stored_record.schema_version != record.schema_version:
                raise ValueError(f"retry with conflicting schema version for manifest {mid}")
            return

        # Shard publication has already validated and recorded each raw shard.
        # Other databases written with artifact=False likewise have no raw
        # version. Exact generation equality remains safe; never accept subsets.
        row = self.con.execute(
            "SELECT test_universe_hash, environment_hash, schema_version "
            "FROM manifests WHERE manifest_id = ?",
            (mid,),
        ).fetchone()
        if row is None:
            return
        universe_hash, env, stored_schema = row
        incoming_universe = hashlib.sha256(json.dumps(sorted(record.tests)).encode()).hexdigest()
        if universe_hash != incoming_universe:
            raise ValueError(f"retry with conflicting universe for manifest {mid}")
        if env != record.env_fingerprint:
            raise ValueError(f"retry with conflicting environment for manifest {mid}")
        if stored_schema != record.schema_version:
            raise ValueError(f"retry with conflicting schema version for manifest {mid}")
        stored_rows = dict(
            self.con.execute(
                "SELECT test_id, blob_hash FROM manifest_entries WHERE manifest_id = ?",
                (mid,),
            ).fetchall()
        )
        if set(stored_rows) != set(record.tests):
            raise ValueError(f"corrupt manifest entries for generation {mid}")
        stored_tests: dict[str, TestTrace] = {}
        for tid, blob_hash in stored_rows.items():
            content = self._read_trace_blob(blob_hash, f"generation {mid}, test {tid}")
            stored_tests[tid] = TestTrace(
                test_id=tid,
                outcome="unknown",
                duration_ms=0,
                coverage=content["coverage"],
                symbols=content["symbols"],
                file_deps=content["file_deps"],
            )
        self._assert_exact_retry(record, stored_tests, mid)

    @staticmethod
    def _assert_exact_retry(
        record: TraceRecord,
        stored_tests: dict[str, TestTrace],
        mid: str,
        check_execution: bool = False,
    ) -> None:
        if set(record.tests) != set(stored_tests):
            raise ValueError(f"retry with conflicting universe for manifest {mid}")
        for tid, trace in record.tests.items():
            stored = stored_tests[tid]
            if trace.test_id != tid or stored.test_id != tid:
                raise ValueError(f"retry with conflicting ownership for {tid} on {mid}")
            if check_execution and trace.outcome != stored.outcome:
                raise ValueError(f"retry with conflicting outcome for {tid} on {mid}")
            if check_execution and trace.duration_ms != stored.duration_ms:
                raise ValueError(f"retry with conflicting duration for {tid} on {mid}")
            if _trace_blob(trace) != _trace_blob(stored):
                raise ValueError(f"retry with conflicting trace for {tid} on {mid}")

    def _write_publication(self, record: TraceRecord, mid: str, streaming: bool) -> None:
        """Write one complete hot view and its immutable generation, without committing."""
        self.con.execute(
            "INSERT OR IGNORE INTO publication_generations "
            "(generation_id, project_id, commit_hash, status, created_at, published_at, "
            "recorded_at) VALUES (?, 'default', ?, 'pending', ?, NULL, ?)",
            (mid, record.commit, time.time(), record.recorded_at),
        )
        payload = None if streaming else sqlite3.Binary(zlib.compress(record.to_json().encode()))
        self.con.execute(
            "INSERT OR REPLACE INTO snapshots "
            "(commit_hash, env_fingerprint, recorded_at, duration_ms, record_json, manifest_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                record.commit,
                record.env_fingerprint,
                record.recorded_at,
                record.duration_ms_total,
                payload,
                mid,
            ),
        )

        by_file: dict[str, set[str]] = {}
        by_sym: dict[tuple[str, str], set[str]] = {}
        by_dep: dict[str, set[str]] = {}
        for tid, trace in record.tests.items():
            for path in trace.coverage:
                by_file.setdefault(path, set()).add(tid)
            for path, symbols in trace.symbols.items():
                for symbol in symbols:
                    by_sym.setdefault((path, symbol), set()).add(tid)
            for dep in trace.file_deps:
                by_dep.setdefault(dep, set()).add(tid)
        self._write_indexes(record.commit, by_file, by_sym, by_dep, list(record.tests))

        self.con.execute("DELETE FROM trace_manifest WHERE commit_hash = ?", (record.commit,))
        artifact_hashes: list[str] = []
        for tid, trace in record.tests.items():
            body = _trace_blob(trace)
            blob_hash = hashlib.sha256(body).hexdigest()
            artifact_hashes.append(blob_hash)
            self.con.execute(
                "INSERT OR IGNORE INTO trace_blobs VALUES (?, ?)",
                (blob_hash, sqlite3.Binary(body)),
            )
            self.con.execute(
                "INSERT OR REPLACE INTO trace_manifest VALUES (?, ?, ?)",
                (record.commit, tid, blob_hash),
            )

        universe_hash = hashlib.sha256(json.dumps(sorted(record.tests)).encode()).hexdigest()
        cur = self.con.execute(
            "INSERT OR IGNORE INTO manifests (manifest_id, project_id, commit_hash, "
            "environment_hash, collection_manifest_hash, test_universe_hash, "
            "run_plan, artifacts_json, schema_version, policy_version, "
            "status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                mid,
                "default",
                record.commit,
                record.env_fingerprint,
                None,
                universe_hash,
                None,
                json.dumps(sorted(set(artifact_hashes))),
                record.schema_version,
                "v2",
                "published",
                time.time_ns(),
            ),
        )
        newly = cur.rowcount == 1
        if newly:
            self._write_manifest_entries(mid, record.commit)
        self._write_trace_delta(record.commit, mid, newly_published=newly)

        from tbs.store.publication import _publish_generation

        _publish_generation(self, mid, allow_older=True)

    def _store_outcomes(self, record: TraceRecord, only: set[str] | None = None) -> None:
        """Record each real execution at most once, independently of publication."""
        for trace in record.tests.values():
            if only is not None and trace.test_id not in only:
                continue
            exec_id = _execution_id(record, trace.test_id)
            if self.con.execute(
                "SELECT 1 FROM outcomes WHERE execution_id = ? LIMIT 1", (exec_id,)
            ).fetchone():
                continue
            self.con.execute(
                "INSERT INTO outcomes (commit_hash, test_id, outcome, "
                "duration_ms, recorded_at, execution_id) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    record.commit,
                    trace.test_id,
                    trace.outcome,
                    trace.duration_ms,
                    time.time(),
                    exec_id,
                ),
            )

    def _store_raw_runs(self, record: TraceRecord, only: set[str] | None = None) -> None:
        """保存每次运行的原始轨迹。execution_id 幂等：同一 run 的重试不重复。"""
        for t in record.tests.values():
            if only is not None and t.test_id not in only:
                continue
            # 评审 #12：execution_id 幂等——已计入的执行不再重复累计
            exec_id = _execution_id(record, t.test_id)
            if self.con.execute(
                "SELECT 1 FROM trace_runs WHERE execution_id = ? LIMIT 1",
                (exec_id,),
            ).fetchone():
                continue
            symset = {(f, s) for f, syms in t.symbols.items() for s in syms}
            run_id = self.con.execute(
                "SELECT COUNT(*) FROM trace_runs WHERE commit_hash = ? AND test_id = ?",
                (record.commit, t.test_id),
            ).fetchone()[0]
            self.con.execute(
                "INSERT INTO trace_runs (commit_hash, test_id, run_id, symbols, "
                "execution_id) VALUES (?, ?, ?, ?, ?)",
                (record.commit, t.test_id, run_id, _pack(symset), exec_id),
            )

    def _update_stability(self, record: TraceRecord, only: set[str] | None = None) -> None:
        """Track symbol-set Jaccard across runs of the same commit."""
        for t in record.tests.values():
            if only is not None and t.test_id not in only:
                continue
            # 评审 #12：execution_id 幂等——已计入的执行不再重复累计
            exec_id = _execution_id(record, t.test_id)
            if self.con.execute(
                "SELECT 1 FROM trace_runs WHERE execution_id = ? LIMIT 1",
                (exec_id,),
            ).fetchone():
                continue
            symset = {(f, s) for f, syms in t.symbols.items() for s in syms}
            row = (
                self.con.execute(
                    "SELECT runs, union_count, intersection_count, union_json, inter_json "
                    "FROM test_stability WHERE commit_hash = ? AND test_id = ?",
                    (record.commit, t.test_id),
                ).fetchone()
                if self._has_stability_sets()
                else None
            )
            # symbol sets are stored zlib-compressed (large on big suites)
            if row is None:
                self.con.execute(
                    "INSERT OR REPLACE INTO test_stability "
                    "(commit_hash, test_id, runs, union_count, intersection_count, "
                    " union_json, inter_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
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
                runs, _, _, uj, ij = row
                union = _unpack(uj) | symset
                inter = _unpack(ij) & symset
                self.con.execute(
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

    def _visible_generations(
        self, commit: str | None = None, as_of: float | None = None
    ) -> list[tuple]:
        """Published generations at or before the current reader pointer."""
        where = [
            "m.project_id = 'default'",
            "g.status = 'published'",
            "current.status = 'published'",
            (
                "(g.created_at < current.created_at OR "
                "(g.created_at = current.created_at AND g.rowid <= current.rowid))"
            ),
        ]
        params: list = []
        if commit is not None:
            where.append("m.commit_hash = ?")
            params.append(commit)
        if as_of is not None:
            where.append("g.recorded_at < ?")
            params.append(as_of)
        return self.con.execute(
            "SELECT m.manifest_id, m.commit_hash, m.environment_hash, "
            "m.schema_version, m.test_universe_hash, g.recorded_at "
            "FROM manifests AS m "
            "JOIN publication_generations AS g ON g.generation_id = m.manifest_id "
            "AND g.project_id = m.project_id "
            "JOIN current_generation AS pointer ON pointer.project_id = m.project_id "
            "JOIN publication_generations AS current "
            "ON current.generation_id = pointer.generation_id "
            "JOIN snapshots AS s ON s.commit_hash = m.commit_hash "
            f"WHERE {' AND '.join(where)} ORDER BY g.created_at DESC, g.rowid DESC",
            params,
        ).fetchall()

    def _snapshot_candidates(self, as_of: float | None = None) -> dict[str, str]:
        """Visible commit/environment pairs, including pre-generation databases."""
        candidates: dict[str, str] = {}
        for mid, commit, env, _, _, _ in self._visible_generations(as_of=as_of):
            candidates.setdefault(commit, env)
        sql = "SELECT commit_hash, env_fingerprint FROM snapshots WHERE manifest_id IS NULL"
        params: tuple = ()
        if as_of is not None:
            sql += " AND recorded_at < ?"
            params = (as_of,)
        for commit, env in self.con.execute(sql, params):
            candidates.setdefault(commit, env)
        return candidates

    def _hot_indexes_match_visible_generation(
        self, commit: str, as_of: float | None = None
    ) -> bool:
        row = self.con.execute(
            "SELECT manifest_id FROM snapshots WHERE commit_hash = ?", (commit,)
        ).fetchone()
        if row is None:
            return False
        visible = self._visible_generations(commit, as_of)
        return row[0] == (visible[0][0] if visible else None)

    def get_snapshot(self, commit: str, as_of: float | None = None) -> TraceRecord | None:
        row = self.con.execute(
            "SELECT record_json, manifest_id, recorded_at FROM snapshots WHERE commit_hash = ?",
            (commit,),
        ).fetchone()
        if not row:
            return None
        raw, hot_mid, hot_recorded_at = row
        visible = self._visible_generations(commit, as_of)
        if visible:
            mid, _, _, _, _, generation_recorded_at = visible[0]
            if mid == hot_mid and raw is not None:
                return self._decode_snapshot(raw)
            return self._reconstruct_from_blobs(
                commit, manifest_id=mid, recorded_at=generation_recorded_at
            )
        if hot_mid is not None or (as_of is not None and hot_recorded_at >= as_of):
            return None
        if raw is None:
            return self._reconstruct_from_blobs(commit)
        return self._decode_snapshot(raw)

    @staticmethod
    def _decode_snapshot(raw) -> TraceRecord:
        if isinstance(raw, bytes):
            return TraceRecord.from_json(zlib.decompress(raw).decode())
        return TraceRecord.from_json(raw)

    def ingest_stream(
        self, commit: str, env_fingerprint: str, run_id: str, records, publish: bool = True
    ) -> int:
        """Atomically consume and ingest a stream of ``(nodeid, entry)`` pairs.

        The file lock and explicit transaction include generator consumption.
        Nothing is written until the complete raw run has passed duplicate and
        same-generation conflict checks.  Distinct runs retain raw evidence and
        publish the union of surviving old/new traces under the fresh universe.
        """
        if not run_id:
            raise ValueError("ingest_stream requires a non-empty run_id")
        recorded_at = time.time()
        with self.publish_lock():
            self.con.execute("BEGIN IMMEDIATE")
            try:
                raw_tests: dict[str, TestTrace] = {}
                seen_entries: dict[str, str] = {}
                for tid, entry in records:
                    # Canonical JSON makes exact chunk retries idempotent while
                    # ensuring a conflicting duplicate cannot silently overwrite.
                    fingerprint = json.dumps(entry, sort_keys=True, separators=(",", ":"))
                    if tid in raw_tests:
                        if seen_entries[tid] != fingerprint:
                            raise ValueError(f"conflicting duplicate test ID in stream: {tid}")
                        continue
                    seen_entries[tid] = fingerprint
                    raw_tests[tid] = TestTrace(
                        test_id=tid,
                        outcome=entry.get("outcome", "unknown"),
                        duration_ms=int(entry.get("duration_s", 0.0) * 1000),
                        coverage={
                            path: list(lines) for path, lines in entry.get("coverage", {}).items()
                        },
                        symbols={
                            path: list(symbols)
                            for path, symbols in entry.get("symbols", {}).items()
                        },
                        file_deps=list(entry.get("file_deps", [])),
                    )

                record = TraceRecord(
                    schema_version=SCHEMA_VERSION,
                    commit=commit,
                    recorded_at=recorded_at,
                    env_fingerprint=env_fingerprint,
                    duration_ms_total=0,
                    tests=raw_tests,
                    run_id=run_id,
                )
                mid = _manifest_id(record)
                self._conflict_check(record, mid)
                if self._manifest_published(mid):
                    self.con.commit()
                    return len(raw_tests)
                self._store_snapshot_version(record)
                existing = self.get_snapshot(commit) if publish else None

                # Raw evidence and stability are deliberately captured before
                # _union_fresh_universe mutates the new record.
                self._update_stability(record)
                self._store_raw_runs(record)
                self._store_outcomes(record)

                if publish:
                    if existing is not None:
                        record = _union_fresh_universe(existing, record)
                    self._write_publication(record, mid, streaming=True)
                self.con.commit()
            except BaseException:
                self.con.rollback()
                raise
        return len(raw_tests)

    def reconstruct_manifest(self, commit: str) -> dict[str, str]:
        """从检查点 + delta 链重建清单。迭代实现 + 环检测（防御性）。
        入参可以是 commit 或 manifest_id（父引用存的是 manifest_id）。"""
        chain = []
        seen = set()
        cur = commit
        while cur and cur not in seen:
            seen.add(cur)
            if cur == commit:
                m = self.con.execute(
                    "SELECT parent_commit, is_checkpoint, commit_hash, manifest_id "
                    "FROM manifests WHERE commit_hash = ? ORDER BY created_at DESC LIMIT 1",
                    (cur,),
                ).fetchone()
                if m is None:
                    m = self.con.execute(
                        "SELECT parent_commit, is_checkpoint, commit_hash, manifest_id "
                        "FROM manifests WHERE manifest_id = ?",
                        (cur,),
                    ).fetchone()
            else:
                m = self.con.execute(
                    "SELECT parent_commit, is_checkpoint, commit_hash, manifest_id "
                    "FROM manifests WHERE manifest_id = ?",
                    (cur,),
                ).fetchone()
            if m is None:
                break
            parent, is_cp, commit_of_node, manifest_id_of_node = m
            chain.append((manifest_id_of_node, commit_of_node, is_cp))
            if is_cp:
                break
            cur = parent
        base: dict[str, str] = {}
        for mid_node, c, is_cp in reversed(chain):
            if is_cp:
                # 检查点内容来自不可变 manifest_entries（不是会被覆盖的
                # trace_manifest 热表）
                base = dict(
                    self.con.execute(
                        "SELECT test_id, blob_hash FROM manifest_entries WHERE manifest_id = ?",
                        (mid_node,),
                    ).fetchall()
                )
            else:
                for tid, bh in self.con.execute(
                    "SELECT test_id, blob_hash FROM trace_delta WHERE manifest_id = ?",
                    (mid_node,),
                ).fetchall():
                    if bh:
                        base[tid] = bh
                    else:
                        base.pop(tid, None)  # 删除墓碑
        return base

    def _write_manifest_entries(self, mid: str, commit: str) -> None:
        """Copy the hot view into immutable entries; the caller owns the transaction."""
        for tid, bh in self.con.execute(
            "SELECT test_id, blob_hash FROM trace_manifest WHERE commit_hash = ?",
            (commit,),
        ).fetchall():
            self.con.execute(
                "INSERT OR REPLACE INTO manifest_entries VALUES (?, ?, ?)",
                (mid, tid, bh),
            )

    def _write_trace_delta(self, commit: str, mid: str, newly_published: bool = True) -> None:
        """Write lineage/deltas without opening a nested transaction."""
        if not newly_published:
            return
        prev = self.con.execute(
            "SELECT manifest_id FROM manifests WHERE created_at < ? "
            "AND manifest_id != ? ORDER BY created_at DESC LIMIT 1",
            (time.time_ns(), mid),
        ).fetchone()
        parent = prev[0] if prev else None  # parent stores a manifest_id
        current = dict(
            self.con.execute(
                "SELECT test_id, blob_hash FROM trace_manifest WHERE commit_hash = ?",
                (commit,),
            ).fetchall()
        )
        base = self.reconstruct_manifest(parent) if parent else {}
        self.con.execute(
            "UPDATE manifests SET parent_commit = ?, is_checkpoint = ? WHERE manifest_id = ?",
            (parent, 1 if (self._manifest_count_before() - 1) % 10 == 0 else 0, mid),
        )
        if parent:
            for tid, bh in current.items():
                if base.get(tid) != bh:
                    self.con.execute(
                        "INSERT OR REPLACE INTO trace_delta "
                        "(manifest_id, commit_hash, test_id, blob_hash) "
                        "VALUES (?, ?, ?, ?)",
                        (mid, commit, tid, bh),
                    )
            for tid in set(base) - set(current):
                self.con.execute(
                    "INSERT OR REPLACE INTO trace_delta VALUES (?, ?, ?, '')",
                    (mid, commit, tid),
                )

    def _manifest_count_before(self) -> int:
        """已创建 manifest 数（检查点按创建顺序，不用字典序比较）。"""
        return self.con.execute(
            "SELECT COUNT(*) FROM manifests WHERE created_at < ?",
            (time.time_ns(),),
        ).fetchone()[0]

    def _write_indexes(self, commit, by_file, by_sym, by_dep, universe) -> None:
        self.con.execute("DELETE FROM trace_files WHERE commit_hash = ?", (commit,))
        self.con.executemany(
            "INSERT INTO trace_files VALUES (?, ?, ?)",
            [(commit, f, _pack_strs(tids)) for f, tids in by_file.items()],
        )
        self.con.execute("DELETE FROM symbol_index WHERE commit_hash = ?", (commit,))
        self.con.executemany(
            "INSERT INTO symbol_index VALUES (?, ?, ?, ?)",
            [(commit, f, s, _pack_strs(tids)) for (f, s), tids in by_sym.items()],
        )
        self.con.execute("DELETE FROM dep_index WHERE commit_hash = ?", (commit,))
        self.con.executemany(
            "INSERT INTO dep_index VALUES (?, ?, ?)",
            [(commit, d, _pack_strs(tids)) for d, tids in by_dep.items()],
        )
        self.con.execute("DELETE FROM test_universe WHERE commit_hash = ?", (commit,))
        self.con.executemany(
            "INSERT INTO test_universe VALUES (?, ?)",
            [(commit, tid) for tid in universe],
        )

    def _read_trace_blob(self, blob_hash: str, context: str) -> dict:
        """Read and authenticate one trace blob, never skipping damaged entries."""
        row = self.con.execute(
            "SELECT body FROM trace_blobs WHERE blob_hash = ?", (blob_hash,)
        ).fetchone()
        if row is None or row[0] is None:
            raise TraceStoreCorruptionError(f"corrupt trace store: missing blob for {context}")
        body = bytes(row[0])
        if hashlib.sha256(body).hexdigest() != blob_hash:
            raise TraceStoreCorruptionError(
                f"corrupt trace store: blob digest mismatch for {context}"
            )
        try:
            content = json.loads(zlib.decompress(body).decode())
            if not isinstance(content, dict):
                raise TypeError("trace payload is not an object")
            coverage = content["coverage"]
            symbols = content["symbols"]
            deps = content["file_deps"]
            if not isinstance(coverage, dict) or not isinstance(symbols, dict):
                raise TypeError("invalid coverage or symbols payload")
            if not isinstance(deps, list):
                raise TypeError("invalid file dependencies payload")
        except (KeyError, TypeError, ValueError, UnicodeDecodeError, zlib.error) as exc:
            raise TraceStoreCorruptionError(
                f"corrupt trace store: unreadable blob for {context}: {exc}"
            ) from exc
        return content

    def _reconstruct_from_blobs(
        self,
        commit: str,
        manifest_id: str | None = None,
        recorded_at: float | None = None,
    ) -> TraceRecord | None:
        if manifest_id is not None:
            generation = self.con.execute(
                "SELECT manifest_id, schema_version, test_universe_hash, environment_hash "
                "FROM manifests WHERE manifest_id = ? AND commit_hash = ? "
                "AND status = 'published'",
                (manifest_id, commit),
            ).fetchone()
        else:
            generation = self.con.execute(
                "SELECT manifest_id, schema_version, test_universe_hash, environment_hash "
                "FROM manifests WHERE commit_hash = ? AND status = 'published' "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (commit,),
            ).fetchone()
        if generation is not None:
            mid, schema_version, universe_hash, generation_env = generation
            rows = self.con.execute(
                "SELECT test_id, blob_hash FROM manifest_entries WHERE manifest_id = ?",
                (mid,),
            ).fetchall()
            actual_universe = hashlib.sha256(
                json.dumps(sorted(tid for tid, _ in rows)).encode()
            ).hexdigest()
            if actual_universe != universe_hash:
                raise TraceStoreCorruptionError(
                    f"corrupt trace store: incomplete manifest entries for generation {mid}"
                )
        else:
            if manifest_id is not None:
                raise TraceStoreCorruptionError(
                    f"corrupt trace store: missing generation {manifest_id} for {commit}"
                )
            # Only pre-generation databases use the mutable hot manifest.
            mid = None
            generation_env = None
            schema_version = SCHEMA_VERSION
            rows = self.con.execute(
                "SELECT test_id, blob_hash FROM trace_manifest WHERE commit_hash = ?",
                (commit,),
            ).fetchall()
            if not rows:
                return None
        meta = self.con.execute(
            "SELECT env_fingerprint, recorded_at FROM snapshots WHERE commit_hash = ?",
            (commit,),
        ).fetchone()
        tests: dict[str, TestTrace] = {}
        for tid, blob_hash in rows:
            context = (
                f"generation {mid}, test {tid}" if mid else f"legacy commit {commit}, test {tid}"
            )
            content = self._read_trace_blob(blob_hash, context)
            tests[tid] = TestTrace(
                test_id=tid,
                outcome="unknown",
                duration_ms=0,
                coverage=content["coverage"],
                symbols=content["symbols"],
                file_deps=content["file_deps"],
            )
        return TraceRecord(
            schema_version=schema_version,
            commit=commit,
            recorded_at=recorded_at if recorded_at is not None else (meta[1] if meta else 0.0),
            env_fingerprint=generation_env
            if generation_env is not None
            else (meta[0] if meta else ""),
            duration_ms_total=0,
            tests=tests,
        )

    def nearest_snapshot(
        self, repo: str, commit: str, max_walk: int = 50, as_of: float | None = None
    ) -> TraceRecord | None:
        """Walk first-parent history from `commit` until a snapshot exists.

        Scale note: fetch the set of snapshotted hashes ONCE (cheap) instead
        of SELECTing and JSON-parsing the full record for every ancestor —
        on deep history with large records the old way was O(walk x record
        size) of wasted parsing.
        """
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
        have = self._snapshot_candidates(as_of)
        for ancestor in out.stdout.split():
            if ancestor in have:
                return self.get_snapshot(ancestor, as_of=as_of)
        return None

    def nearest_snapshot_meta(
        self,
        repo: str,
        commit: str,
        max_walk: int = 50,
        as_of: float | None = None,
    ) -> tuple[str, str] | None:
        """(commit, env_fingerprint)，不加载 record_json（lazy 选择用）。
        as_of（评审 #3：lazy 也要有 eager 的时间检查）：仅接受
        recorded_at < as_of 的快照。"""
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
        have = self._snapshot_candidates(as_of)
        for ancestor in out.stdout.split():
            if ancestor in have:
                return ancestor, have[ancestor]
        return None

    def tests_covering_symbol(self, commit: str, path: str, symbol: str) -> set[str]:
        row = self.con.execute(
            "SELECT test_ids FROM symbol_index WHERE commit_hash = ? "
            "AND file_path = ? AND symbol = ?",
            (commit, path, symbol),
        ).fetchone()
        return _unpack_strs(row[0]) if row else set()

    def tests_reading_dep(self, commit: str, dep: str) -> set[str]:
        row = self.con.execute(
            "SELECT test_ids FROM dep_index WHERE commit_hash = ? AND dep_path = ?",
            (commit, dep),
        ).fetchone()
        return _unpack_strs(row[0]) if row else set()

    def has_symbol_index(self, commit: str) -> bool:
        return bool(
            self.con.execute(
                "SELECT 1 FROM symbol_index WHERE commit_hash = ? LIMIT 1", (commit,)
            ).fetchone()
        )

    # ---- 分片发布门（评审 #6）----
    def merge_pending_shard(
        self, record: TraceRecord, k: int, n: int, manifest: list[str] | None = None
    ) -> None:
        """分片合并必须绑定同一不可变计划与收集清单（评审 #7）：
        - 不同 shard_total（如 1/3 与 2/2）不得混入同一发布计划；
        - 收集清单（collected test ids）必须一致；违反即抛错，不合并。"""
        row = self.con.execute(
            "SELECT record_json, shards_done, shard_total, manifest_json "
            "FROM pending_snapshots WHERE commit_hash = ?",
            (record.commit,),
        ).fetchone()
        prev_manifest = None
        if row:
            prev = TraceRecord.from_json(zlib.decompress(row[0]).decode())
            prev_n = row[2]
            prev_manifest = row[3]
            if prev_n != n:
                raise ValueError(
                    f"mixed shard plans: pending N={prev_n}, new N={n}; "
                    f"refusing to merge into one publication plan"
                )
            if prev_manifest and manifest is not None and prev_manifest != json.dumps(manifest):
                raise ValueError("shard collection manifest changed between shards")
            record = _union_records(prev, record)
            done = set(json.loads(row[1])) | {k}
        else:
            done = {k}
        with self.con:
            self.con.execute(
                "INSERT OR REPLACE INTO pending_snapshots (commit_hash, "
                "record_json, shards_done, shard_total, manifest_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    record.commit,
                    sqlite3.Binary(zlib.compress(record.to_json().encode())),
                    json.dumps(sorted(done)),
                    n,
                    (json.dumps(manifest) if manifest is not None else prev_manifest),
                    time.time(),
                ),
            )

    def pending_manifest_complete(self, commit: str) -> bool:
        """清单完整性：分片覆盖的测试集合 == 收集清单（评审 #7）。"""
        row = self.con.execute(
            "SELECT record_json, manifest_json FROM pending_snapshots WHERE commit_hash = ?",
            (commit,),
        ).fetchone()
        if not row or not row[1]:
            return False
        record = TraceRecord.from_json(zlib.decompress(row[0]).decode())
        return set(record.tests) == set(json.loads(row[1]))

    def pending_shard_status(self, commit: str) -> tuple[int, int]:
        row = self.con.execute(
            "SELECT shards_done, shard_total FROM pending_snapshots WHERE commit_hash = ?",
            (commit,),
        ).fetchone()
        return (len(json.loads(row[0])), row[1]) if row else (0, 0)

    def pending_snapshot(self, commit: str) -> TraceRecord | None:
        row = self.con.execute(
            "SELECT record_json FROM pending_snapshots WHERE commit_hash = ?", (commit,)
        ).fetchone()
        return TraceRecord.from_json(zlib.decompress(row[0]).decode()) if row else None

    def delete_pending_snapshot(self, commit: str) -> None:
        with self.con:
            self.con.execute("DELETE FROM pending_snapshots WHERE commit_hash = ?", (commit,))

    def pop_pending_snapshot(self, commit: str) -> TraceRecord | None:
        record = self.pending_snapshot(commit)
        if record is not None:
            self.delete_pending_snapshot(commit)
        return record

    # ---- canary 历史（评审：跨轮探索覆盖）----
    def log_canaries(self, commit: str, test_ids: list[str]) -> None:
        with self.con:
            self.con.executemany(
                "INSERT INTO canary_log (commit_hash, test_id, sampled_at) VALUES (?, ?, ?)",
                [(commit, t, time.time()) for t in test_ids],
            )

    def recent_canaries(self, days: float = 7.0) -> set[str]:
        cutoff = time.time() - days * 86400
        rows = self.con.execute(
            "SELECT DISTINCT test_id FROM canary_log WHERE sampled_at > ?", (cutoff,)
        ).fetchall()
        return {r[0] for r in rows}

    def canary_coverage(self, commit: str) -> tuple[int, int]:
        """(累计抽查数 ∩ 当前全集, 当前全集大小)。
        评审 #4：分子必须是当前全集中的测试，删除/无关测试不计入，
        否则覆盖率可超过 100%。"""
        universe = self.all_tests(commit)
        if not universe:
            return 0, 0
        ever = {
            r[0] for r in self.con.execute("SELECT DISTINCT test_id FROM canary_log").fetchall()
        }
        return len(ever & universe), len(universe)

    # ---- 不可变审计身份 ----
    def create_audit(
        self,
        commit: str,
        range_desc: str,
        base_commit: str,
        head_commit: str,
        prediction_time: float,
        policy_version: str = "v2",
        worktree_patch: str | None = None,
    ) -> int:
        with self.con:
            cur = self.con.execute(
                "INSERT INTO audit_log (commit_hash, range_desc, full_run, "
                "selected_count, failure_count, missed_json, recorded_at, "
                "prediction_time, base_commit, head_commit, policy_version, "
                "worktree_patch, status) "
                "VALUES (?, ?, 0, 0, 0, '[]', ?, ?, ?, ?, ?, ?, 'pending')",
                (
                    commit,
                    range_desc,
                    time.time(),
                    prediction_time,
                    base_commit,
                    head_commit,
                    policy_version,
                    worktree_patch,
                ),
            )
            rid = cur.lastrowid
            assert rid is not None
            return rid

    def finalize_audit(
        self,
        audit_id: int,
        full_run: bool,
        selected_count: int,
        failure_count: int,
        missed: list[str],
        flaky_missed: list[str] | None = None,
    ) -> None:
        with self.con:
            self.con.execute(
                # 评审 #1：定稿时更新 recorded_at（当前运行结果已在此之前
                # 写入），否则标签窗口上界停留在 create 时刻，outcomes 全被
                # 排除；同时 status pending -> finalized。
                "UPDATE audit_log SET full_run = ?, selected_count = ?, "
                "failure_count = ?, missed_json = ?, flaky_missed_json = ?, "
                "status = 'finalized', recorded_at = ? WHERE id = ?",
                (
                    int(full_run),
                    selected_count,
                    failure_count,
                    json.dumps(sorted(missed)),
                    json.dumps(sorted(flaky_missed or [])),
                    time.time(),
                    audit_id,
                ),
            )

    def snapshot_version_for(self, commit: str) -> int | None:
        row = self.con.execute(
            "SELECT id FROM snapshot_versions WHERE commit_hash = ? ORDER BY id DESC LIMIT 1",
            (commit,),
        ).fetchone()
        return row[0] if row else None

    def put_outcomes(
        self, commit: str, outcomes: dict[str, tuple[str, int]], audit_id: int | None = None
    ) -> None:
        """audit_id（评审：不可变审计身份）：标签归属由 audit_id 决定，
        不再靠 commit 哈希 + 时间戳推断（同一 commit 并发/重复运行不歧义）。"""
        with self.con:
            self.con.executemany(
                "INSERT INTO outcomes (commit_hash, test_id, outcome, duration_ms, "
                "recorded_at, audit_id) VALUES (?, ?, ?, ?, ?, ?)",
                [(commit, tid, o, d, time.time(), audit_id) for tid, (o, d) in outcomes.items()],
            )

    def tests_covering_files(self, commit: str, files: list[str]) -> set[str]:
        """The hot query: which tests touched any of these files at this snapshot."""
        if not files:
            return set()
        placeholders = ",".join("?" for _ in files)
        rows = self.con.execute(
            f"SELECT test_ids FROM trace_files WHERE commit_hash = ? AND file_path IN ({placeholders})",
            [commit, *files],
        ).fetchall()
        out: set[str] = set()
        for (blob,) in rows:
            out |= _unpack_strs(blob)
        return out

    def files_with_no_coverage(self, commit: str, files: list[str]) -> set[str]:
        """Changed files no test ever covered -> collection-time deps -> select all."""
        if not files:
            return set()
        placeholders = ",".join("?" for _ in files)
        rows = self.con.execute(
            f"SELECT file_path FROM trace_files WHERE commit_hash = ? AND file_path IN ({placeholders})",
            [commit, *files],
        ).fetchall()
        covered = {r[0] for r in rows}
        return set(files) - covered

    def all_tests(self, commit: str) -> set[str]:
        """测试全集 = trace_files ∪ test_universe（含零覆盖测试；
        评审 #3：lazy 路径不能丢掉从未产生轨迹的测试）。"""
        rows = self.con.execute(
            "SELECT test_ids FROM trace_files WHERE commit_hash = ?", (commit,)
        ).fetchall()
        out: set[str] = set()
        for (blob,) in rows:
            out |= _unpack_strs(blob)
        out |= {
            r[0]
            for r in self.con.execute(
                "SELECT test_id FROM test_universe WHERE commit_hash = ?", (commit,)
            )
        }
        return out

    # ---- Phase 3: flakiness, stability, audit ----

    def _has_stability_sets(self) -> bool:
        cols = {r[1] for r in self.con.execute("PRAGMA table_info(test_stability)")}
        return "union_json" in cols

    def flaky_tests(
        self, commit: str | None = None, as_of: float | None = None
    ) -> list[tuple[str, int, int]]:
        """(test_id, passes, failures) for tests with BOTH pass and fail
        outcomes at the same commit — DeFlaker-style: same code, different
        result = flaky.

        as_of（评审 #4）：只统计 recorded_at < as_of 的结果，防止在训练
        特征中泄漏“未来”信息（例如被预测那次运行自己的结果）。
        """
        where: list[str] = []
        params: list = []
        if commit:
            where.append("commit_hash = ?")
            params.append(commit)
        if as_of is not None:
            where.append("recorded_at < ?")
            params.append(as_of)
        q = f"""
            SELECT test_id,
                   SUM(outcome = 'passed') AS p,
                   SUM(outcome IN ('failed','error')) AS f
            FROM outcomes {"WHERE " + " AND ".join(where) if where else ""}
            GROUP BY commit_hash, test_id
            HAVING p > 0 AND f > 0
        """
        rows = self.con.execute(q, params).fetchall()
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
            "FROM test_stability WHERE commit_hash = ?",
            (commit,),
        ).fetchall()
        out = [(tid, runs, (inter / union) if union else 1.0) for tid, runs, union, inter in rows]
        return sorted(out, key=lambda x: x[2])

    def failing_tests_at(
        self,
        commit: str,
        repo: str | None = None,
        max_walk: int = 50,
        as_of: float | None = None,
    ) -> set[str]:
        """Tests whose latest recorded outcome at `commit` (or its nearest
        snapshotted ancestor) was failed/error — the pre-existing failures.
        as_of: 只统计 recorded_at < as_of 的结果（时间截断，防泄漏）。"""
        target = commit
        if repo is not None:
            snap = self.nearest_snapshot(repo, commit, max_walk, as_of=as_of)
            if snap is None:
                return set()
            target = snap.commit
        if as_of is not None:
            rows = self.con.execute(
                "SELECT test_id, outcome FROM outcomes "
                "WHERE commit_hash = ? AND recorded_at < ? ORDER BY recorded_at",
                (target, as_of),
            ).fetchall()
        else:
            rows = self.con.execute(
                "SELECT test_id, outcome FROM outcomes WHERE commit_hash = ? ORDER BY recorded_at",
                (target,),
            ).fetchall()
        latest: dict[str, str] = {}
        for tid, outcome in rows:
            latest[tid] = outcome
        return {tid for tid, o in latest.items() if o in ("failed", "error")}

    def put_audit(
        self,
        commit: str,
        range_desc: str,
        full_run: bool,
        selected_count: int,
        failure_count: int,
        missed: list[str],
        flaky_missed: list[str] | None = None,
        recorded_at: float | None = None,
        prediction_time: float | None = None,
    ) -> None:
        """prediction_time（评审 #1）：特征截点（审计运行开始时刻）。
        只有带 prediction_time 的审计才进入训练集。"""
        with self.con:
            self.con.execute(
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
                    recorded_at if recorded_at is not None else time.time(),
                    prediction_time,
                ),
            )

    def audit_summary(self) -> tuple[int, int, int]:
        """只统计已定稿的审计：pending（崩溃/中途退出）的审计不得计入
        分母——否则崩溃的审计被当作零遗漏审计，人为压低风险上界。"""
        """(n_audits, n_audits_with_misses, total_missed_tests).

        统计口径修正（评审 #1）：二项模型的事件是“一次审计发生遗漏”，
        不是“遗漏的测试总数”。5 次审计分别遗漏 0/3/0/2/0 个测试，
        应记作 5 次中 2 次发生遗漏，而不是 5 次中 5 次失败。
        遗漏测试总数单独保留，供报告使用。
        """
        rows = self.con.execute(
            "SELECT missed_json FROM audit_log WHERE full_run = 0 AND status = 'finalized'"
        ).fetchall()
        n_audits = len(rows)
        n_with_miss = sum(1 for (m,) in rows if json.loads(m))
        total_missed = sum(len(json.loads(m)) for (m,) in rows)
        return n_audits, n_with_miss, total_missed

    def outcome_counts_at(
        self, commit: str, as_of: float | None = None
    ) -> dict[str, tuple[int, int]]:
        """Per-test (fail_count, pass_count) at a commit — for Fisher tests
        comparing failure proportions before/after a change (评审 #6)。
        as_of：只统计 recorded_at < as_of 的历史（工作区审计时，base 与 head
        常为同一 commit，必须用时间截点区分“之前”与“本次”）。"""
        if as_of is not None:
            rows = self.con.execute(
                "SELECT test_id, outcome FROM outcomes WHERE commit_hash = ? AND recorded_at < ?",
                (commit, as_of),
            ).fetchall()
        else:
            rows = self.con.execute(
                "SELECT test_id, outcome FROM outcomes WHERE commit_hash = ?", (commit,)
            ).fetchall()
        counts: dict[str, list[int]] = {}
        for tid, outcome in rows:
            c = counts.setdefault(tid, [0, 0])
            if outcome in ("failed", "error"):
                c[0] += 1
            elif outcome == "passed":
                c[1] += 1
        return {tid: (f, p) for tid, (f, p) in counts.items()}

    def prune_snapshots(self, keep: int = 10) -> int:
        """Delete all but the newest `keep` snapshots (and their traces/index
        cache). Outcomes are kept — they are small and feed the ML history.
        Returns the number of snapshots deleted."""
        rows = self.con.execute(
            "SELECT commit_hash FROM snapshots ORDER BY recorded_at DESC"
        ).fetchall()
        doomed = [r[0] for r in rows[keep:]]
        if not doomed:
            return 0
        with self.con:
            for c in doomed:
                for table in (
                    "snapshots",
                    "snapshot_versions",
                    "trace_files",
                    "test_stability",
                    "index_cache",
                    "symbol_index",
                    "dep_index",
                    "test_universe",
                    "trace_manifest",
                    "trace_runs",
                    "pending_snapshots",
                ):
                    self.con.execute(f"DELETE FROM {table} WHERE commit_hash = ?", (c,))
        return len(doomed)

    def publish_lock(self):
        """跨进程发布锁（TB-3）：pending 合并/弹出/发布在文件锁内串行。
        单写者事务 + flock，防止并发发布互相覆盖。"""
        import contextlib

        @contextlib.contextmanager
        def _lock():
            lock_path = self.path.parent / "publish.lock"
            try:
                import fcntl

                fd = os.open(lock_path, os.O_CREAT | os.O_RDWR)
                fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)
            except ImportError:
                yield  # 非 POSIX：退回单写者事务

        return _lock()

    def prune_pending(self, older_than_s: float = 7 * 86400) -> int:
        """清理过期 pending 计划（评审：pending-only 计划独立清理）。"""
        cutoff = time.time() - older_than_s
        rows = self.con.execute("SELECT commit_hash, updated_at FROM pending_snapshots").fetchall()
        doomed = [c for c, ts in rows if (ts or 0) < cutoff]
        with self.con:
            for c in doomed:
                self.con.execute("DELETE FROM pending_snapshots WHERE commit_hash = ?", (c,))
        return len(doomed)

    def get_cached_index(self, commit: str) -> dict | None:
        row = self.con.execute(
            "SELECT payload FROM index_cache WHERE commit_hash = ?", (commit,)
        ).fetchone()
        if not row:
            return None
        raw = row[0]
        if isinstance(raw, bytes):
            raw = zlib.decompress(raw).decode()
        return json.loads(raw)

    def put_cached_index(self, commit: str, payload: dict) -> None:
        with self.con:
            self.con.execute(
                "INSERT OR REPLACE INTO index_cache VALUES (?, ?)",
                (commit, sqlite3.Binary(zlib.compress(json.dumps(payload).encode()))),
            )

    def query(self, sql: str, params=()):
        """Execute a database-independent read query."""
        return self.con.execute(sql, tuple(params)).fetchall()

    def close(self) -> None:
        self.con.close()


def _union_fresh_universe(old: TraceRecord, new: TraceRecord) -> TraceRecord:
    """与 _union_records 相同，但旧快照中独有的测试被丢弃（已删除测试
    不得复活）。新鲜记录定义测试全集。"""
    # 先固定新鲜全集：_union_records 会就地修改 new，事后过滤会失效
    universe = set(new.tests)
    merged = _union_records(old, new)
    merged.tests = {tid: t for tid, t in merged.tests.items() if tid in universe}
    return merged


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


def _run_key(record: TraceRecord) -> str:
    """Stable identity shared by manifests, raw versions, and executions."""
    return record.run_id or f"{record.commit}:{record.recorded_at}"


def _manifest_id(record: TraceRecord) -> str:
    return f"m-{record.commit[:8]}-{_run_key(record)}"


def _execution_id(record: TraceRecord, test_id: str) -> str:
    """The same execution identity for outcomes, raw runs, and stability."""
    return f"{_run_key(record)}:{test_id}"


def _trace_blob(trace: TestTrace) -> bytes:
    """Canonical content-addressed trace payload (outcomes are deliberately excluded)."""
    return zlib.compress(
        json.dumps(
            {
                "coverage": trace.coverage,
                "symbols": trace.symbols,
                "file_deps": trace.file_deps,
            },
            sort_keys=True,
        ).encode()
    )
