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
    def get_snapshot(self, commit: str) -> TraceRecord | None: ...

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
            pk_cols: list[str] = []
            for idx in self.con.execute("PRAGMA index_list(trace_delta)"):
                for col in self.con.execute(f"PRAGMA index_info({idx[1]})"):
                    pk_cols.append(col[2])
            if "manifest_id" not in pk_cols:
                # 评审：只追加列不够——旧主键按 commit 塌缩代际且位置插入
                # 会写错列。重建为新主键表并显式列名拷贝。
                self.con.executescript("""
                    CREATE TABLE trace_delta_new (
                        manifest_id TEXT NOT NULL,
                        commit_hash TEXT NOT NULL,
                        test_id TEXT NOT NULL,
                        blob_hash TEXT NOT NULL,
                        PRIMARY KEY (manifest_id, test_id)
                    );
                    INSERT INTO trace_delta_new (manifest_id, commit_hash, test_id, blob_hash)
                        SELECT commit_hash, commit_hash, test_id, blob_hash FROM trace_delta;
                    DROP TABLE trace_delta;
                    ALTER TABLE trace_delta_new RENAME TO trace_delta;
                """)
            dcols = {r[1] for r in self.con.execute("PRAGMA table_info(trace_delta)")}
            if "manifest_id" not in dcols:
                # 评审：旧三列表必须迁移，否则写入报 4 values supplied
                self.con.execute("ALTER TABLE trace_delta ADD COLUMN manifest_id TEXT")
                self.con.execute(
                    "UPDATE trace_delta SET manifest_id = commit_hash WHERE manifest_id IS NULL"
                )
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
        if not complete:
            # 评审 Phase 0：不完整的录制不得发布快照
            raise ValueError("incomplete recording run: snapshot rejected")
        """Store a snapshot. If one already exists for this commit, MERGE by
        union (Phase 3): the stored trace is the union of all recording runs,
        which can only over-select — safe by construction. Per-test stability
        (Jaccard across runs) is tracked in test_stability.

        executed（评审 #6）：只有真正执行过的测试才能计入原始运行证据
        （trace_runs / test_stability / outcomes）。None 表示全部为新执行；
        delta 继承的快照传 executed=set() 或仅含新录测试的子集，
        防止继承记录被当成独立执行证据。
        """
        self._conflict_check(
            sorted(record.tests),
            _artifact_hashes_of(record),
            record.env_fingerprint,
            record.schema_version,
            f"m-{record.commit[:8]}-{record.run_id or time.time_ns()}",
        )
        fresh = set(record.tests) if executed is None else executed
        existing = self.get_snapshot(record.commit)
        # 不可变版本（评审：审计引用固定快照版本，不覆盖历史）
        # artifact=False：发布已齐分片时不重复写版本制品（评审 #7）
        # 评审 #12：版本制品按 run_id 幂等——同一执行重试不新增版本。
        if artifact and record.run_id:
            dup = self.con.execute(
                "SELECT 1 FROM snapshot_versions WHERE run_id = ? LIMIT 1",
                (record.run_id,),
            ).fetchone()
            if dup:
                artifact = False
        if artifact:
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
                    record.run_id,
                ),
            )
        with self.con:
            # stability first: it must see THIS run's raw symbol sets
            # (_union_records mutates the record in place)
            self._update_stability(record, only=fresh)
            self._store_raw_runs(record, only=fresh)
            # 评审 #8：outcomes 属于真实执行证据，与是否发布无关——
            # 每次真实执行恰好记录一次；pending 分片也必须记录。
            # 评审 TB-3：执行 ID 幂等。execution_id = run_id:test_id；
            # 同一 TraceRecord 的重试不会重复产生 outcome。
            for t in record.tests.values():
                if t.test_id not in fresh:
                    continue
                exec_id = f"{record.run_id or (record.commit + ':' + str(record.recorded_at))}:{t.test_id}"
                exists = self.con.execute(
                    "SELECT 1 FROM outcomes WHERE execution_id = ? LIMIT 1",
                    (exec_id,),
                ).fetchone()
                if exists:
                    continue  # 幂等重试：同一执行不重复记录
                self.con.execute(
                    "INSERT INTO outcomes (commit_hash, test_id, outcome, "
                    "duration_ms, recorded_at, execution_id) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (record.commit, t.test_id, t.outcome, t.duration_ms, time.time(), exec_id),
                )
        if existing is not None and publish and merge_existing:
            # 评审 #8：pending 分片不得与旧快照合并。
            # 评审 #9：已通过清单校验的分片发布也不再与旧快照合并——
            # 否则已删除的测试会被重新引入，发布全集 ≠ 通过校验的全集。
            record = _union_fresh_universe(existing, record)
        if not publish:
            return  # 制品与运行证据已写；可选择视图与索引等发布时再写
        with self.con:
            # zlib-compress the JSON record: ~10x smaller. Scale note: the
            # full per-test record dominated store size (~29 MB/snapshot at
            # 800 tests uncompressed -> few MB compressed).
            payload = sqlite3.Binary(zlib.compress(record.to_json().encode()))
            self.con.execute(
                "INSERT OR REPLACE INTO snapshots VALUES (?, ?, ?, ?, ?)",
                (
                    record.commit,
                    record.env_fingerprint,
                    record.recorded_at,
                    record.duration_ms_total,
                    payload,
                ),
            )
            self.con.execute("DELETE FROM trace_files WHERE commit_hash = ?", (record.commit,))
            by_file: dict[str, set[str]] = {}
            for t in record.tests.values():
                for fpath in t.coverage:
                    by_file.setdefault(fpath, set()).add(t.test_id)
            self.con.executemany(
                "INSERT INTO trace_files VALUES (?, ?, ?)",
                [(record.commit, fpath, _pack_strs(tids)) for fpath, tids in by_file.items()],
            )
            # 持久符号倒排索引 + 读依赖索引（lazy 选择原型）
            by_sym: dict[tuple[str, str], set[str]] = {}
            by_dep: dict[str, set[str]] = {}
            for t in record.tests.values():
                for fpath, syms in t.symbols.items():
                    for s in syms:
                        by_sym.setdefault((fpath, s), set()).add(t.test_id)
                for d in t.file_deps:
                    by_dep.setdefault(d, set()).add(t.test_id)
            self.con.execute("DELETE FROM symbol_index WHERE commit_hash = ?", (record.commit,))
            self.con.executemany(
                "INSERT INTO symbol_index VALUES (?, ?, ?, ?)",
                [(record.commit, f, s, _pack_strs(tids)) for (f, s), tids in by_sym.items()],
            )
            self.con.execute("DELETE FROM dep_index WHERE commit_hash = ?", (record.commit,))
            self.con.executemany(
                "INSERT INTO dep_index VALUES (?, ?, ?)",
                [(record.commit, d, _pack_strs(tids)) for d, tids in by_dep.items()],
            )
            # 测试全集（含零覆盖测试）
            self.con.execute("DELETE FROM test_universe WHERE commit_hash = ?", (record.commit,))
            self.con.executemany(
                "INSERT INTO test_universe VALUES (?, ?)",
                [(record.commit, tid) for tid in record.tests],
            )
            # 内容寻址制品在合并**之后**写入（P1.3：清单 blob 必须与发布的
            # 合并轨迹一致）；blob 只含轨迹内容（P1.4：不含 outcome/duration）。
            universe_hash = hashlib.sha256(json.dumps(sorted(record.tests)).encode()).hexdigest()
            artifact_hashes = []
            # 评审：发布清单 == 发布全集——先删本 commit 旧清单行，
            # 已删除测试不得留在清单/导出中。
            self.con.execute("DELETE FROM trace_manifest WHERE commit_hash = ?", (record.commit,))
            for tid, t in record.tests.items():
                body = zlib.compress(
                    json.dumps(
                        {
                            "coverage": t.coverage,
                            "symbols": t.symbols,
                            "file_deps": t.file_deps,
                        },
                        sort_keys=True,
                    ).encode()
                )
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
            mid = f"m-{record.commit[:8]}-{record.run_id or time.time_ns()}"
            # 评审：重试携带冲突内容时拒绝（manifest 已存在但全集不同）
            existing = self.con.execute(
                "SELECT test_universe_hash FROM manifests WHERE manifest_id = ?", (mid,)
            ).fetchone()
            if existing and existing[0] != universe_hash:
                raise ValueError(f"retry with conflicting content for manifest {mid}")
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
            if cur.rowcount == 1:  # 只有新发布才写不可变清单条目
                self._write_manifest_entries(mid, record.commit)
            newly = cur.rowcount == 1  # 直接从 manifest 插入游标判定
            self._write_trace_delta(record.commit, mid, newly_published=newly)

    def _conflict_check(
        self, test_ids: list[str], artifacts: list[str], env_fp: str, schema_version: int, mid: str
    ) -> None:
        """评审：重试/冲突检测必须在任何热写之前完成，且比较内容不止
        全集哈希——制品哈希集合、环境指纹、schema/policy 版本全部参与。"""
        universe_hash = hashlib.sha256(json.dumps(sorted(test_ids)).encode()).hexdigest()
        artifacts = list(artifacts)
        row = self.con.execute(
            "SELECT test_universe_hash, artifacts_json, environment_hash, "
            "schema_version FROM manifests WHERE manifest_id = ?",
            (mid,),
        ).fetchone()
        if row is None:
            return
        uh, aj, env, sv = row
        if uh != universe_hash:
            raise ValueError(f"retry with conflicting universe for manifest {mid}")
        if set(json.loads(aj)) != set(artifacts):
            raise ValueError(f"retry with conflicting trace artifacts for manifest {mid}")
        if env != env_fp:
            raise ValueError(f"retry with conflicting environment for manifest {mid}")
        if sv != schema_version:
            raise ValueError(f"retry with conflicting schema version for manifest {mid}")

    def _store_raw_runs(self, record: TraceRecord, only: set[str] | None = None) -> None:
        """保存每次运行的原始轨迹。execution_id 幂等：同一 run 的重试不重复。"""
        for t in record.tests.values():
            if only is not None and t.test_id not in only:
                continue
            # 评审 #12：execution_id 幂等——已计入的执行不再重复累计
            exec_id = (
                f"{record.run_id or (record.commit + ':' + str(record.recorded_at))}:{t.test_id}"
            )
            if self.con.execute(
                "SELECT 1 FROM trace_runs WHERE execution_id = ? LIMIT 1",
                (exec_id,),
            ).fetchone():
                continue
            symset = {(f, s) for f, syms in t.symbols.items() for s in syms}
            exec_id = (
                f"{record.run_id or (record.commit + ':' + str(record.recorded_at))}:{t.test_id}"
            )
            exists = self.con.execute(
                "SELECT 1 FROM trace_runs WHERE execution_id = ? LIMIT 1",
                (exec_id,),
            ).fetchone()
            if exists:
                continue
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
            exec_id = (
                f"{record.run_id or (record.commit + ':' + str(record.recorded_at))}:{t.test_id}"
            )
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

    def get_snapshot(self, commit: str) -> TraceRecord | None:
        row = self.con.execute(
            "SELECT record_json FROM snapshots WHERE commit_hash = ?", (commit,)
        ).fetchone()
        if not row:
            return None
        raw = row[0]
        if raw is None:
            # P2.1：流式存储的快照没有整份 JSON——按清单从 blob 重建，
            # 不反序列化整份记录（协调者内存由块大小有界）
            return self._reconstruct_from_blobs(commit)
        if isinstance(raw, bytes):  # compressed (new format)
            return TraceRecord.from_json(zlib.decompress(raw).decode())
        return TraceRecord.from_json(raw)  # legacy plain-text JSON

    def ingest_stream(
        self, commit: str, env_fingerprint: str, run_id: str, records, publish: bool = True
    ) -> int:
        """P2.1：流式摄入——逐条消费 (nodeid, entry)，只累积索引映射，
        不构造完整 TraceRecord。返回摄入的测试数。
        发布视图 snapshots.record_json 为 NULL（读取时从 blob 重建）。"""
        by_file: dict[str, set[str]] = {}
        by_sym: dict[tuple[str, str], set[str]] = {}
        by_dep: dict[str, set[str]] = {}
        universe: list[str] = []
        artifact_hashes: list[str] = []
        n = 0
        for tid, entry in records:
            n += 1
            universe.append(tid)
            cov = entry.get("coverage", {})
            syms = entry.get("symbols", {})
            deps = entry.get("file_deps", [])
            for f in cov:
                by_file.setdefault(f, set()).add(tid)
            for f, ss in syms.items():
                for s in ss:
                    by_sym.setdefault((f, s), set()).add(tid)
            for d in deps:
                by_dep.setdefault(d, set()).add(tid)
            body = zlib.compress(
                json.dumps(
                    {
                        "coverage": cov,
                        "symbols": syms,
                        "file_deps": deps,
                    },
                    sort_keys=True,
                ).encode()
            )
            bh = hashlib.sha256(body).hexdigest()
            artifact_hashes.append(bh)
            outcome = entry.get("outcome", "unknown")
            duration_ms = int(entry.get("duration_s", 0.0) * 1000)
            trace = TestTrace(
                test_id=tid,
                outcome=outcome,
                duration_ms=duration_ms,
                coverage=cov,
                symbols=syms,
                file_deps=deps,
            )
            self._ingest_single_blob(commit, tid, bh, body, trace, run_id)
        if not publish:
            return n
        with self.con:
            self.con.execute(
                "INSERT OR REPLACE INTO snapshots VALUES (?, ?, ?, ?, NULL)",
                (commit, env_fingerprint, time.time(), 0),
            )
            self._write_indexes(commit, by_file, by_sym, by_dep, universe)
            universe_hash = hashlib.sha256(json.dumps(sorted(universe)).encode()).hexdigest()
            mid = f"m-{commit[:8]}-{run_id or time.time_ns()}"
            self._conflict_check(universe, artifact_hashes, env_fingerprint, SCHEMA_VERSION, mid)
            cur = self.con.execute(
                "INSERT OR IGNORE INTO manifests (manifest_id, project_id, "
                "commit_hash, environment_hash, collection_manifest_hash, "
                "test_universe_hash, run_plan, artifacts_json, schema_version, "
                "policy_version, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    mid,
                    "default",
                    commit,
                    env_fingerprint,
                    None,
                    universe_hash,
                    None,
                    json.dumps(sorted(set(artifact_hashes))),
                    SCHEMA_VERSION,
                    "v2",
                    "published",
                    time.time_ns(),
                ),
            )
            if cur.rowcount == 1:  # 只有新发布才写不可变清单条目
                self._write_manifest_entries(mid, commit)
            newly = cur.rowcount == 1  # 直接从 manifest 插入游标判定
            self._write_trace_delta(commit, mid, newly_published=newly)
        return n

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
        """每次发布把完整清单写入不可变 manifest_entries（重构的权威来源，
        不被后续发布覆盖——与可变的 trace_manifest 热表分离）。"""
        with self.con:
            for tid, bh in self.con.execute(
                "SELECT test_id, blob_hash FROM trace_manifest WHERE commit_hash = ?",
                (commit,),
            ).fetchall():
                self.con.execute(
                    "INSERT OR REPLACE INTO manifest_entries VALUES (?, ?, ?)",
                    (mid, tid, bh),
                )

    def _write_trace_delta(self, commit: str, mid: str, newly_published: bool = True) -> None:
        """P2.3：只记录相对父清单变化的条目；每第 10 个快照为检查点。
        父清单由重建函数沿 delta 链回溯，重构深度有界。"""
        # 父代际按 manifest 创建顺序（严格递增），不能用可变快照的墙钟
        # 时间——否则重复发布会形成 A<->B 环，重构栈溢出。
        # 父代际 = 创建顺序上的前一个 manifest（可以是同一 commit 的
        # 前一次发布；不排除同 commit，否则重复发布的重构链断裂）。
        # 排除当前 manifest 自身（其 created_at 早于本次调用，否则
        # parent = 自己，重构自环）
        # 评审：只有真正的新发布才分配父代际。重试旧 manifest 直接返回，
        # 不改写 parent、不重置 checkpoint（此前守卫行从未落到函数体）。
        if not newly_published:
            return
        # 评审：只有真正的新发布才分配父代际。重试旧 manifest 直接返回。
        if not newly_published:
            return
        prev = self.con.execute(
            "SELECT manifest_id FROM manifests WHERE created_at < ? "
            "AND manifest_id != ? ORDER BY created_at DESC LIMIT 1",
            (time.time_ns(), mid),
        ).fetchone()
        parent = prev[0] if prev else None  # parent 存的是 manifest_id
        current = dict(
            self.con.execute(
                "SELECT test_id, blob_hash FROM trace_manifest WHERE commit_hash = ?",
                (commit,),
            ).fetchall()
        )
        if parent:
            base = self.reconstruct_manifest(parent)
        else:
            base = {}
        with self.con:
            self.con.execute(
                "UPDATE manifests SET parent_commit = ?, is_checkpoint = ? WHERE manifest_id = ?",
                (
                    parent,
                    # 检查点按创建顺序计数（不是字典序哈希比较！）
                    # 当前 manifest 已被插入：计数需扣除自身，否则首个快照
                    # 永远成不了检查点（评审实测重构返回空）
                    1 if (self._manifest_count_before() - 1) % 10 == 0 else 0,
                    mid,
                ),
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
                # 删除墓碑：父清单有而当前没有的测试，必须显式删除，
                # 否则重构会复活已删除测试（评审）。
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

    def _ingest_single_blob(self, commit, tid, bh, body, trace, run_id) -> None:
        with self.con:
            self.con.execute(
                "INSERT OR IGNORE INTO trace_blobs VALUES (?, ?)", (bh, sqlite3.Binary(body))
            )
            self.con.execute(
                "INSERT OR REPLACE INTO trace_manifest VALUES (?, ?, ?)", (commit, tid, bh)
            )
            exec_id = f"{run_id}:{tid}"
            if not self.con.execute(
                "SELECT 1 FROM outcomes WHERE execution_id = ?", (exec_id,)
            ).fetchone():
                self.con.execute(
                    "INSERT INTO outcomes (commit_hash, test_id, outcome, "
                    "duration_ms, recorded_at, execution_id) VALUES (?, ?, ?, ?, ?, ?)",
                    (commit, tid, trace.outcome, trace.duration_ms, time.time(), exec_id),
                )
            if not self.con.execute(
                "SELECT 1 FROM trace_runs WHERE execution_id = ?", (exec_id,)
            ).fetchone():
                symset = {(f, s) for f, ss in trace.symbols.items() for s in ss}
                run_num = self.con.execute(
                    "SELECT COUNT(*) FROM trace_runs WHERE commit_hash = ? AND test_id = ?",
                    (commit, tid),
                ).fetchone()[0]
                self.con.execute(
                    "INSERT INTO trace_runs (commit_hash, test_id, run_id, symbols, "
                    "execution_id) VALUES (?, ?, ?, ?, ?)",
                    (commit, tid, run_num, _pack(symset), exec_id),
                )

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

    def _reconstruct_from_blobs(self, commit: str) -> TraceRecord | None:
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
        for tid, bh in rows:
            body = self.con.execute(
                "SELECT body FROM trace_blobs WHERE blob_hash = ?", (bh,)
            ).fetchone()
            if not body:
                continue
            content = json.loads(zlib.decompress(bytes(body[0])).decode())
            tests[tid] = TestTrace(
                test_id=tid,
                outcome="unknown",
                duration_ms=0,
                coverage=content["coverage"],
                symbols=content["symbols"],
                file_deps=content["file_deps"],
            )
        return TraceRecord(
            schema_version=SCHEMA_VERSION,
            commit=commit,
            recorded_at=meta[1] if meta else 0.0,
            env_fingerprint=meta[0] if meta else "",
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
        if as_of is not None:
            have = {
                r[0]
                for r in self.con.execute(
                    "SELECT commit_hash FROM snapshots WHERE recorded_at < ?", (as_of,)
                )
            }
        else:
            have = {r[0] for r in self.con.execute("SELECT commit_hash FROM snapshots")}
        for ancestor in out.stdout.split():
            if ancestor in have:
                return self.get_snapshot(ancestor)  # parse exactly one record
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
        if as_of is not None:
            have = {
                r[0]
                for r in self.con.execute(
                    "SELECT commit_hash FROM snapshots WHERE recorded_at < ?", (as_of,)
                )
            }
        else:
            have = {r[0] for r in self.con.execute("SELECT commit_hash FROM snapshots")}
        for ancestor in out.stdout.split():
            if ancestor in have:
                row = self.con.execute(
                    "SELECT env_fingerprint FROM snapshots WHERE commit_hash = ?",
                    (ancestor,),
                ).fetchone()
                return (ancestor, row[0]) if row else None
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

    def pop_pending_snapshot(self, commit: str) -> TraceRecord | None:
        row = self.con.execute(
            "SELECT record_json FROM pending_snapshots WHERE commit_hash = ?", (commit,)
        ).fetchone()
        if not row:
            return None
        with self.con:
            self.con.execute("DELETE FROM pending_snapshots WHERE commit_hash = ?", (commit,))
        return TraceRecord.from_json(zlib.decompress(row[0]).decode())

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
            snap = self.nearest_snapshot(repo, commit, max_walk)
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


def _artifact_hashes_of(record: TraceRecord) -> list[str]:
    out = []
    for t in record.tests.values():
        body = zlib.compress(
            json.dumps(
                {
                    "coverage": t.coverage,
                    "symbols": t.symbols,
                    "file_deps": t.file_deps,
                },
                sort_keys=True,
            ).encode()
        )
        out.append(hashlib.sha256(body).hexdigest())
    return out
