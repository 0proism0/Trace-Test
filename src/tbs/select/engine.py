"""Selection engine v2: pure function of (diff, traces, static index) -> Selection.

Policy rules (each firing is logged into the explanation):

  R1  test_code changed          -> select that test file's tests
  R2  config change              -> tests with a recorded read-dependency on the
                                    file; .env*/settings stay select-all
  R2b data/unknown change        -> full run (collection may also change)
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

import ast
import copy
import hashlib
import random
import subprocess
from dataclasses import dataclass, field

from tbs.diff.classify import FileKind
from tbs.diff.git_diff import DiffResult
from tbs.diff.imports import StaticIndex, build_static_index, git_show_many, source_at
from tbs.diff.symbols import MODULE_SYMBOL, semantic_diff
from tbs.recorder.runner import collect_test_ids, env_fingerprint
from tbs.store.db import SQLiteTraceStore, TraceStoreCorruptionError

CONSERVATIVE_CONFIG_PATTERNS = (".env",)


def _git_tree(repo: str, revision: str) -> str | None:
    out = subprocess.run(
        ["git", "-C", repo, "rev-parse", "--verify", f"{revision}^{{tree}}"],
        check=False,
        capture_output=True,
        text=True,
    )
    return out.stdout.strip() if out.returncode == 0 else None


def _snapshot_has_base_tree(repo: str, base: str, snapshot_commit: str) -> bool:
    """Only identical-tree ancestors have the same collection/trace universe."""
    base_tree = _git_tree(repo, base)
    return base_tree is not None and base_tree == _git_tree(repo, snapshot_commit)


@dataclass
class Selection:
    tests: list[str]  # final sorted selection (incl. canaries)
    full_run: bool  # True => just run everything
    reasons: dict[str, list[str]]  # test_id -> why it was selected
    notes: list[str] = field(default_factory=list)
    canaries: list[str] = field(default_factory=list)
    snapshot_commit: str | None = None


def full_run_selection(note: str, snapshot_commit: str | None = None) -> Selection:
    """Conservative execution decision used by every safety fallback."""
    return Selection([], full_run=True, reasons={}, notes=[note], snapshot_commit=snapshot_commit)


class _Ctx:
    """Lazily-built per-selection context (static index, snapshot helpers)."""

    def __init__(
        self,
        diff: DiffResult,
        store: SQLiteTraceStore,
        repo: str,
        snapshot,
        python: str | None = None,
    ):
        self.diff = diff
        self.store = store
        self.repo = repo
        self.snapshot = snapshot
        self.python = python
        self._static_index: StaticIndex | None = None
        # batch-prefetch changed sources: 2 git calls total instead of 2 per
        # changed file (dominant cost on wide diffs / deep bases)
        self._src_old: dict[str, str | None] = {}
        self._src_new: dict[str, str | None] = {}
        paths = [
            c.path
            for c in diff.changes
            if c.kind in {FileKind.CODE, FileKind.TEST_CODE} and c.status not in {"D", "R"}
        ]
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
            # Traces may come from an ancestor, but references must describe
            # the tree to which this diff applies (including newer files).
            self._static_index = build_static_index(self.repo, self.diff.base, store=self.store)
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

    def __init__(self, diff, store, repo, commit, python: str | None = None):
        from types import SimpleNamespace

        super().__init__(diff, store, repo, SimpleNamespace(commit=commit, tests={}), python=python)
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
    python: str | None = None,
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
        if not _snapshot_has_base_tree(repo, diff.base, commit):
            return Selection(
                [],
                full_run=True,
                reasons={},
                notes=["R4: snapshot commit tree differs from diff.base tree -> full run"],
                snapshot_commit=commit,
            )
        try:
            current_env = (
                env_fingerprint(repo) if python is None else env_fingerprint(repo, python=python)
            )
        except (OSError, RuntimeError, ValueError) as exc:
            return Selection(
                [],
                full_run=True,
                reasons={},
                notes=[f"R4: env fingerprint probe failed ({exc}) -> full run"],
                snapshot_commit=commit,
            )
        if env_fp != current_env:
            return Selection(
                [],
                full_run=True,
                reasons={},
                notes=["R4: env fingerprint changed -> full run"],
                snapshot_commit=commit,
            )
        if store._hot_indexes_match_visible_generation(commit, as_of):
            return _select_with_ctx(
                LazyCtx(diff, store, repo, commit, python=python),
                canary_rate,
                seed,
                rotate_canaries,
                recent_canaries,
                as_of=as_of,
            )
    # R4: snapshot resolution.  A damaged generation is never a partial trace:
    # fail closed to a full run while direct store readers get the corruption detail.
    try:
        snapshot = store.nearest_snapshot(repo, diff.base, as_of=as_of)
    except TraceStoreCorruptionError as exc:
        return Selection(
            [],
            full_run=True,
            reasons={},
            notes=[f"R4: {exc} -> full run"],
        )

    if snapshot is None:
        return Selection(
            [],
            full_run=True,
            reasons={},
            notes=[f"R4: no trace snapshot within walk distance of {diff.base[:8]} -> full run"],
        )
    if not _snapshot_has_base_tree(repo, diff.base, snapshot.commit):
        return Selection(
            [],
            full_run=True,
            reasons={},
            notes=["R4: snapshot commit tree differs from diff.base tree -> full run"],
            snapshot_commit=snapshot.commit,
        )
    try:
        current_env = (
            env_fingerprint(repo) if python is None else env_fingerprint(repo, python=python)
        )
    except (OSError, RuntimeError, ValueError) as exc:
        return Selection(
            [],
            full_run=True,
            reasons={},
            notes=[f"R4: env fingerprint probe failed ({exc}) -> full run"],
            snapshot_commit=snapshot.commit,
        )
    if snapshot.env_fingerprint != current_env:
        return Selection(
            [],
            full_run=True,
            reasons={},
            notes=["R4: env fingerprint changed -> full run"],
            snapshot_commit=snapshot.commit,
        )

    ctx = _Ctx(diff, store, repo, snapshot, python=python)
    return _select_with_ctx(ctx, canary_rate, seed, rotate_canaries, recent_canaries, as_of=as_of)


class _FullRun(Exception):
    """Internal control flow for a safety fallback from any selection rule."""


def _require_full_run(note: str) -> None:
    raise _FullRun(note)


def _select_with_ctx(
    ctx: _Ctx,
    canary_rate: float,
    seed: int | None,
    rotate_canaries: bool,
    recent_canaries: set[str] | None,
    as_of: float | None = None,
) -> Selection:
    try:
        return _select_rules(ctx, canary_rate, seed, rotate_canaries, recent_canaries, as_of=as_of)
    except _FullRun as exc:
        return Selection(
            [],
            full_run=True,
            reasons={},
            notes=[str(exc)],
            snapshot_commit=ctx.snapshot.commit,
        )


def _select_rules(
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
                _require_full_run(
                    f"R2: {c.path} is env-level config -> full run "
                    f"(framework machinery may read it before tests)"
                )
            else:
                readers = ctx.readers_of(c.path)
                if readers:
                    add(readers, f"R2: reads changed config {c.path}")
                    notes.append(f"R2: {c.path} -> {len(readers)} recorded reader(s)")
                else:
                    _require_full_run(f"R2: {c.path} has no recorded readers -> full run")
        elif c.kind in (FileKind.DATA, FileKind.UNKNOWN):
            _require_full_run(
                f"R2b: non-code file {c.path} ({c.kind.value}) may affect "
                "test collection -> full run"
            )

    # ---- R1: changed tests select themselves ------------------------------
    for c in diff.by_kind(FileKind.TEST_CODE):
        if c.path.rsplit("/", 1)[-1] == "conftest.py":
            _require_full_run(f"R1: collection configuration changed ({c.path}) -> full run")
        if c.status in {"A", "D", "R"}:
            _require_full_run(f"R1: test universe changed ({c.status} {c.path}) -> full run")
        _select_changed_test(ctx, c)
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


def _test_universe(source: str | None) -> dict[str, tuple[str, ...]] | None:
    """Return collection-relevant test definitions, excluding test bodies.

    A body edit is handled by R1, while added/removed tests and decorator or
    signature edits can change pytest's node ids and invalidate the snapshot's
    test universe. None denotes a collection/parse failure.
    """
    if source is None:
        return None
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None

    universe: dict[str, tuple[str, ...]] = {}

    def visit(body: list[ast.stmt], prefix: str, class_context: tuple[str, ...]) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                qualname = f"{prefix}{node.name}"
                signature_node = copy.deepcopy(node)
                signature_node.body = []
                signature = ast.dump(signature_node)
                visit(node.body, f"{qualname}.", (*class_context, signature))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qualname = f"{prefix}{node.name}"
                if node.name.startswith("test_"):
                    universe[qualname] = (
                        *class_context,
                        ast.dump(node.args),
                        *(ast.dump(d) for d in node.decorator_list),
                    )
                visit(node.body, f"{qualname}.", class_context)

    visit(tree.body, "", ())
    return universe


def _select_changed_test(ctx: _Ctx, c) -> None:
    try:
        collected = set(collect_test_ids(ctx.repo, python=ctx.python, paths=[c.path]))
    except (OSError, RuntimeError):
        _require_full_run(f"R1: pytest collection failed for {c.path} -> full run")
    if collected != ctx.tests_in_file(c.path):
        _require_full_run(
            f"R1: collected test node IDs differ from snapshot for {c.path} -> full run"
        )

    old_src = ctx._src_old.get(c.path)
    new_src = ctx._src_new.get(c.path)
    if old_src is None or new_src is None:
        _require_full_run(f"R1: missing source evidence for {c.path} -> full run")
    change = semantic_diff(old_src, new_src)
    if change.parse_error:
        _require_full_run(f"R1: test collection may fail ({c.path} is unparseable) -> full run")
    if _test_universe(old_src) != _test_universe(new_src):
        _require_full_run(f"R1: test universe changed in {c.path} -> full run")
    if change.module_level_changed:
        _require_full_run(f"R1: module-level test collection inputs changed ({c.path}) -> full run")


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
        _require_full_run(
            f"R3/R5: {c.status} file {c.path} has no reliable referencers -> full run"
        )


def _select_modified(ctx: _Ctx, c, add, notes) -> None:
    """R5/R6: modified code file -> semantic (symbol-level) selection."""
    # v1 snapshot without symbols: Phase-1 file-level behavior
    if not ctx.has_symbols:
        coverers = ctx.coverers_of_file(c.path)
        if coverers:
            add(coverers, f"R6(v1): covers changed file {c.path}")
        else:
            _require_full_run(
                f"R5(v1): {c.path} has no reliable coverers or referencers -> full run"
            )
        return

    old_src = ctx._src_old.get(c.path)
    new_src = ctx._src_new.get(c.path)
    if new_src is None or (c.status != "A" and old_src is None):
        _require_full_run(f"R6: missing source evidence for {c.path} ({c.status}) -> full run")
    change = semantic_diff(old_src, new_src)

    if change.parse_error:
        _require_full_run(f"R6: {c.path} unparseable (syntax error?) -> full run")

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
                _require_full_run(
                    f"R6: changed symbol {sym} in {c.path} has no reliable "
                    f"coverers or referencers -> full run"
                )
        if sym in change.deleted:
            # static supplement: who references the dead name?
            short_name = sym.rsplit(".", 1)[-1]
            refs = ctx.static_index().referencers_of({short_name}, exclude=c.path)
            targets = ctx.tests_touching_refs(refs)
            add(targets, f"R3: references deleted symbol {sym}")

    # Definitions can execute decorators, defaults, metaclasses, and class
    # bodies while the module is imported, even when their bodies are never called.
    if change.added:
        importers = ctx.static_index().importers_of(c.path, transitive_depth=2)
        targets = ctx.coverers_of_file(c.path) | ctx.tests_touching_files(importers)
        if targets:
            add(
                targets,
                f"R6: added definitions in {c.path} execute at import -> "
                "coverers + importers (depth<=2)",
            )
        else:
            _require_full_run(
                f"R6: added definitions in {c.path} have no reliable importers -> full run"
            )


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
            _require_full_run(
                f"R5: changed names [{names}] in {c.path} have no reliable referencers -> full run"
            )
    else:
        # import statements / non-assignment module code changed
        importers = idx.importers_of(c.path, transitive_depth=2)
        targets = ctx.tests_touching_files(importers)
        if targets:
            add(targets, f"R6: module-level change in {c.path} -> importers (depth<=2)")
        else:
            _require_full_run(
                f"R6: module-level change in {c.path} has no reliable importers -> full run"
            )
