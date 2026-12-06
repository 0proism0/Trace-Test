"""Selection engine v2: pure function of (diff, traces, static index) -> Selection.

Policy rules (each firing is logged into the explanation):

  R1  test_code changed          -> select that test file's tests
  R2  config change              -> tests with a recorded read-dependency on the
                                    file; .env*/settings stay select-all
  R2b data/unknown change        -> select ALL (no dependency info)
  R3  delete/rename of code      -> covering tests + static referencers
  R4  no snapshot / env change   -> full run (fallback)
  R5  collection-time file       -> static name-reference index: files that
      (uncovered by traces)         reference the changed names -> their coverers
  R6  semantic code change       -> symbol-level trace intersection
      (v2)                          - comment/format-only diffs select NOTHING
                                    - module-level w/o named constants -> importers
  R7  canaries                   -> sample of unselected tests, always run

Falls back to Phase-1 file-level behavior when the snapshot predates v2
(no symbol traces).
"""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass, field

from tbs.diff.classify import FileKind
from tbs.diff.git_diff import DiffResult
from tbs.diff.imports import StaticIndex, build_static_index, git_show_many, source_at
from tbs.diff.symbols import MODULE_SYMBOL, semantic_diff
from tbs.recorder.runner import env_fingerprint
from tbs.store.db import SQLiteTraceStore

CONSERVATIVE_CONFIG_PATTERNS = (".env",)


@dataclass
class Selection:
    tests: list[str]  # final sorted selection (incl. canaries)
    full_run: bool  # True => just run everything
    reasons: dict[str, list[str]]  # test_id -> why it was selected
    notes: list[str] = field(default_factory=list)
    canaries: list[str] = field(default_factory=list)
    snapshot_commit: str | None = None


class _Ctx:
    """Lazily-built per-selection context (static index, snapshot helpers)."""

    def __init__(self, diff: DiffResult, store: SQLiteTraceStore, repo: str, snapshot):
        self.diff = diff
        self.store = store
        self.repo = repo
        self.snapshot = snapshot
        self._static_index: StaticIndex | None = None
        # batch-prefetch changed sources: 2 git calls total instead of 2 per
        # changed file (dominant cost on wide diffs / deep bases)
        self._src_old: dict[str, str | None] = {}
        self._src_new: dict[str, str | None] = {}
        paths = [c.path for c in diff.by_kind(FileKind.CODE) if c.status not in {"D", "R"}]
        if paths:
            self._src_old = git_show_many(repo, diff.base, paths)
            self._src_new = (
                {p: source_at(repo, diff.head, p) for p in paths}
                if diff.head == "WORKTREE"
                else git_show_many(repo, diff.head, paths)
            )

    @property
    def all_tests(self) -> set[str]:
        return set(self.snapshot.tests.keys())

    @property
    def has_symbols(self) -> bool:
        return any(t.symbols for t in self.snapshot.tests.values())

    def _build_indexes(self) -> None:
        """Inverted indexes, built ONCE per selection. Scale note: previously
        every coverers_of_* call scanned all tests, so a K-file change on an
        N-test suite cost O(K x N) scans; now it's O(N) once + O(1) lookups."""
        self._by_file: dict[str, set[str]] = {}
        self._by_symbol: dict[tuple[str, str], set[str]] = {}
        self._by_dep: dict[str, set[str]] = {}
        self._by_testfile: dict[str, set[str]] = {}
        for tid, t in self.snapshot.tests.items():
            self._by_testfile.setdefault(tid.split("::")[0], set()).add(tid)
            for f in t.coverage:
                self._by_file.setdefault(f, set()).add(tid)
            for f, syms in t.symbols.items():
                for s in syms:
                    self._by_symbol.setdefault((f, s), set()).add(tid)
            for d in t.file_deps:
                self._by_dep.setdefault(d, set()).add(tid)

    def static_index(self) -> StaticIndex:
        if self._static_index is None:
            self._static_index = build_static_index(
                self.repo, self.snapshot.commit, store=self.store
            )
        return self._static_index

    def coverers_of_file(self, path: str) -> set[str]:
        if not hasattr(self, "_by_file"):
            self._build_indexes()
        return self._by_file.get(path, set())

    def coverers_of_symbol(self, path: str, symbol: str) -> set[str]:
        if not hasattr(self, "_by_symbol"):
            self._build_indexes()
        return self._by_symbol.get((path, symbol), set())

    def readers_of(self, path: str) -> set[str]:
        if not hasattr(self, "_by_dep"):
            self._build_indexes()
        return self._by_dep.get(path, set())

    def tests_in_file(self, path: str) -> set[str]:
        if not hasattr(self, "_by_testfile"):
            self._build_indexes()
        return self._by_testfile.get(path, set())

    def tests_touching_files(self, files: set[str]) -> set[str]:
        """Tests covering any of these files at runtime, plus tests defined in
        them (for test files in the set)."""
        out: set[str] = set()
        for f in files:
            out |= self.coverers_of_file(f)
            if f.endswith(".py"):
                out |= self.tests_in_file(f)
        return out

    def tests_touching_refs(self, refs: set[tuple[str, str]]) -> set[str]:
        """Symbol-precise reference resolution: select coverers of the exact
        symbols that reference a changed name. Falls back to file-level when
        the referencing symbol has no coverers (import-time reference)."""
        out: set[str] = set()
        for f, sym in refs:
            if sym != MODULE_SYMBOL:
                hit = self.coverers_of_symbol(f, sym)
                if hit:
                    out |= hit
                    continue
            out |= self.coverers_of_file(f)
            if f.endswith(".py"):
                out |= self.tests_in_file(f)
        return out


class LazyCtx(_Ctx):
    """惰性选择原型：所有覆盖/依赖查询走持久倒排索引（SQL），
    不反序列化整份快照 record_json。"""

    def __init__(self, diff, store, repo, commit):
        from types import SimpleNamespace

        super().__init__(diff, store, repo, SimpleNamespace(commit=commit, tests={}))
        self._commit = commit

    @property
    def all_tests(self) -> set[str]:
        return self.store.all_tests(self._commit)

    @property
    def has_symbols(self) -> bool:
        return self.store.has_symbol_index(self._commit)

    def coverers_of_file(self, path: str) -> set[str]:
        return self.store.tests_covering_files(self._commit, [path])

    def coverers_of_symbol(self, path: str, symbol: str) -> set[str]:
        return self.store.tests_covering_symbol(self._commit, path, symbol)

    def readers_of(self, path: str) -> set[str]:
        return self.store.tests_reading_dep(self._commit, path)

    def tests_in_file(self, path: str) -> set[str]:
        return {t for t in self.all_tests if t.split("::")[0] == path}


def select(
    diff: DiffResult,
    store: SQLiteTraceStore,
    repo: str,
    canary_rate: float = 0.05,
    seed: int | None = None,
    rotate_canaries: bool = False,
    recent_canaries: set[str] | None = None,
    lazy: bool = False,
    as_of: float | None = None,
) -> Selection:
    if lazy:
        meta = store.nearest_snapshot_meta(repo, diff.base, as_of=as_of)
        if meta is None:
            return Selection(
                [],
                full_run=True,
                reasons={},
                notes=[f"R4: no snapshot within walk of {diff.base[:8]} -> full run"],
            )
        commit, env_fp = meta
        if env_fp != env_fingerprint(repo):
            return Selection(
                [], full_run=True, reasons={}, notes=["R4: env fingerprint changed -> full run"]
            )
        return _select_with_ctx(
            LazyCtx(diff, store, repo, commit),
            canary_rate,
            seed,
            rotate_canaries,
            recent_canaries,
            as_of=as_of,
        )
    # R4: snapshot resolution
    snapshot = store.nearest_snapshot(repo, diff.base)

    if as_of is not None and snapshot is not None and snapshot.recorded_at >= as_of:
        snapshot = None

    if snapshot is None:
        return Selection(
            [],
            full_run=True,
            reasons={},
            notes=[f"R4: no trace snapshot within walk distance of {diff.base[:8]} -> full run"],
        )
    if snapshot.env_fingerprint != env_fingerprint(repo):
        return Selection(
            [],
            full_run=True,
            reasons={},
            notes=["R4: env fingerprint changed -> full run"],
            snapshot_commit=snapshot.commit,
        )

    ctx = _Ctx(diff, store, repo, snapshot)
    return _select_with_ctx(ctx, canary_rate, seed, rotate_canaries, recent_canaries, as_of=as_of)


def _select_with_ctx(
    ctx: _Ctx,
    canary_rate: float,
    seed: int | None,
    rotate_canaries: bool,
    recent_canaries: set[str] | None,
    as_of: float | None = None,
) -> Selection:
    diff = ctx.diff
    selected: dict[str, list[str]] = {}
    notes: list[str] = []

    def add(test_ids: set[str], reason: str) -> None:
        for t in test_ids:
            selected.setdefault(t, []).append(reason)

    # ---- R2/R2b: config / data / unknown changes --------------------------
    for c in diff.changes:
        if c.kind == FileKind.CONFIG:
            if any(c.path.startswith(p) or f"/{p}" in c.path for p in CONSERVATIVE_CONFIG_PATTERNS):
                notes.append(
                    f"R2: {c.path} is env-level config -> select all "
                    f"(framework machinery may read it before tests)"
                )
                add(ctx.all_tests, f"R2: env config changed ({c.path})")
            else:
                readers = ctx.readers_of(c.path)
                if readers:
                    add(readers, f"R2: reads changed config {c.path}")
                    notes.append(f"R2: {c.path} -> {len(readers)} recorded reader(s)")
                else:
                    notes.append(
                        f"R2: {c.path} has no recorded readers -> no selection beyond canaries"
                    )
        elif c.kind in (FileKind.DATA, FileKind.UNKNOWN):
            notes.append(f"R2b: non-code file {c.path} ({c.kind.value}) -> select all")
            add(ctx.all_tests, f"R2b: {c.kind.value} file changed ({c.path})")

    # ---- R1: changed tests select themselves ------------------------------
    for c in diff.by_kind(FileKind.TEST_CODE):
        if c.status == "D":
            notes.append(f"R1: test file {c.path} deleted -> nothing to select")
            continue
        add(ctx.tests_in_file(c.path), f"R1: test file changed ({c.path})")

    # ---- R3/R5/R6: code changes -------------------------------------------
    for c in diff.by_kind(FileKind.CODE):
        if c.status in {"D", "R"}:
            _select_delete_rename(ctx, c, add, notes)
        else:
            _select_modified(ctx, c, add, notes)

    # ---- R7: canaries ------------------------------------------------------
    # deterministic by default: seed derived from the diff itself, so the
    # same change always picks the same canaries (reproducible selections).
    # 评审 #3：固定种子意味着同一变更重复执行不会增加独立抽查样本。
    # rotate_canaries=True 时按天轮换种子：同一天内可复现，跨天获得新的
    # 探索样本。检测概率 P = 1 - C(N-F, K)/C(N, K)（无放回均匀抽样）。
    if seed is None:
        payload = f"{diff.base}|{diff.head}|" + ",".join(sorted(diff.changed_paths))
        if rotate_canaries:
            import time

            reference_time = as_of if as_of is not None else time.time()
            payload += f"|day:{int(reference_time // 86400)}"
        seed = int.from_bytes(hashlib.sha256(payload.encode()).digest()[:4], "big")
    unselected = sorted(ctx.all_tests - set(selected))
    canaries: list[str] = []
    if unselected and canary_rate > 0:
        rng = random.Random(seed)
        k = max(1, int(len(unselected) * canary_rate))
        # 评审：优先久未抽查的测试（recent_canaries 为近 7 天已抽查集合）。
        # 轮换种子不保证不重叠，靠历史偏好恢复跨轮探索覆盖。
        fresh = [t for t in unselected if not recent_canaries or t not in recent_canaries]
        recent = [t for t in unselected if recent_canaries and t in recent_canaries]
        chosen = rng.sample(fresh, min(k, len(fresh))) if fresh else []
        remaining = k - len(chosen)
        if remaining > 0 and recent:
            chosen += rng.sample(recent, min(remaining, len(recent)))
        canaries = sorted(chosen)
        for cn in canaries:
            selected.setdefault(cn, []).append("R7: canary (unselected, run for safety monitoring)")

    return Selection(
        tests=sorted(selected),
        full_run=False,
        reasons=selected,
        notes=notes,
        canaries=canaries,
        snapshot_commit=ctx.snapshot.commit,
    )


def _select_delete_rename(ctx: _Ctx, c, add, notes) -> None:
    """R3: deleted/renamed code file."""
    targets = ctx.coverers_of_file(c.path)
    if c.old_path:
        targets |= ctx.coverers_of_file(c.old_path)
    # static supplement: importers of the dead module
    idx = ctx.static_index()
    dead = c.old_path or c.path
    importers = idx.importers_of(dead, transitive_depth=2)
    targets |= ctx.tests_touching_files(importers)
    if targets:
        add(targets, f"R3: {c.status} of {c.path} -> coverers + importers (depth<=2)")
    else:
        notes.append(f"R3/R5: {c.status} file {c.path} unknown to traces -> select all")
        add(ctx.all_tests, f"R3: {c.status} of untraced file {c.path}")


def _select_modified(ctx: _Ctx, c, add, notes) -> None:
    """R5/R6: modified code file -> semantic (symbol-level) selection."""
    # v1 snapshot without symbols: Phase-1 file-level behavior
    if not ctx.has_symbols:
        coverers = ctx.coverers_of_file(c.path)
        if coverers:
            add(coverers, f"R6(v1): covers changed file {c.path}")
        else:
            notes.append(f"R5(v1): {c.path} uncovered (collection-time) -> select all")
            add(ctx.all_tests, f"R5(v1): collection-time file changed ({c.path})")
        return

    old_src = ctx._src_old.get(c.path)
    new_src = ctx._src_new.get(c.path)
    change = semantic_diff(old_src, new_src)

    if change.parse_error:
        notes.append(f"R6: {c.path} unparseable (syntax error?) -> file-level selection")
        add(ctx.coverers_of_file(c.path), f"R6: parse error in {c.path}")
        return

    if not change.changed_symbols and not change.added:
        notes.append(
            f"R6: {c.path} changed textually but not semantically "
            f"(comments/formatting) -> no selection"
        )
        return

    # module-level changes (imports, constants)
    if change.module_level_changed:
        _select_module_level(ctx, c, change, add, notes)

    # symbol-level changes
    for sym in sorted(change.changed_symbols - {MODULE_SYMBOL}):
        coverers = ctx.coverers_of_symbol(c.path, sym)
        add(coverers, f"R6: executes changed symbol {c.path}:{sym}")
        if not coverers:
            # No runtime coverers. For CLASS symbols this usually means the
            # changed code runs at import time (class body / config dict) —
            # the collection-time blind spot, one level down. Post-mortem
            # 0001: fall back to static references on the changed member
            # names, then to the importers (depth<=2). Never silently skip.
            member_names = change.changed_names_by_symbol.get(sym, set())
            handled = False
            if member_names:
                refs = ctx.static_index().referencers_of(member_names, exclude=c.path)
                targets = ctx.tests_touching_refs(refs)
                if targets:
                    add(
                        targets,
                        f"R5: references changed member of {sym}: "
                        f"{', '.join(sorted(member_names))}",
                    )
                    notes.append(
                        f"R5: {c.path}:{sym} members "
                        f"[{', '.join(sorted(member_names))}] -> "
                        f"{len(targets)} test(s) via reference index"
                    )
                    handled = True
            if not handled and member_names:
                # members changed but nobody references them by name: stay
                # conservative via importers (depth<=2) of the file
                importers = ctx.static_index().importers_of(c.path, transitive_depth=2)
                targets = ctx.tests_touching_files(importers)
                if targets:
                    add(
                        targets, f"R6: import-time change in {c.path}:{sym} -> importers (depth<=2)"
                    )
                    handled = True
            if not handled:
                notes.append(
                    f"R6: changed symbol {sym} in {c.path} has no covering "
                    f"test (dead code or untested)"
                )
        if sym in change.deleted:
            # static supplement: who references the dead name?
            short_name = sym.rsplit(".", 1)[-1]
            refs = ctx.static_index().referencers_of({short_name}, exclude=c.path)
            targets = ctx.tests_touching_refs(refs)
            add(targets, f"R3: references deleted symbol {sym}")

    # pure additions: nothing can call new code yet; the diff's own test
    # changes (if any) were selected by R1.


def _select_module_level(ctx: _Ctx, c, change, add, notes) -> None:
    idx = ctx.static_index()
    if change.changed_module_names:
        # precise path: who references the changed constant(s)?
        refs = idx.referencers_of(change.changed_module_names, exclude=c.path)
        # expand through uncovered (collection-time) referencers one hop
        expanded_files = {f for f, _ in refs}
        extra: set[str] = set()
        for f in expanded_files:
            if not ctx.coverers_of_file(f):
                extra |= idx.importers_of(f, transitive_depth=1)
        targets = ctx.tests_touching_refs(refs) | ctx.tests_touching_files(extra)
        names = ", ".join(sorted(change.changed_module_names))
        if targets:
            add(targets, f"R5: references changed module-level name(s): {names}")
            notes.append(
                f"R5: {c.path} names [{names}] -> {len(targets)} test(s) via static reference index"
            )
        else:
            notes.append(
                f"R5: changed names [{names}] in {c.path} have no "
                f"referencers -> select all (unknown risk)"
            )
            add(ctx.all_tests, f"R5: unreferenced module-level change in {c.path}")
    else:
        # import statements / non-assignment module code changed
        importers = idx.importers_of(c.path, transitive_depth=2)
        targets = ctx.tests_touching_files(importers)
        if targets:
            add(targets, f"R6: module-level change in {c.path} -> importers (depth<=2)")
        else:
            notes.append(f"R6: module-level change in {c.path}, no importers found -> select all")
            add(ctx.all_tests, f"R6: untraced module-level change in {c.path}")

            add(ctx.all_tests, f"R6: untraced module-level change in {c.path}")
