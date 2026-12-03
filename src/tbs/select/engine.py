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
from tbs.diff.imports import StaticIndex, build_static_index, source_at
from tbs.diff.symbols import MODULE_SYMBOL, semantic_diff
from tbs.recorder.runner import TestTrace, env_fingerprint
from tbs.store.db import SQLiteTraceStore

CONSERVATIVE_CONFIG_PATTERNS = (".env",)


@dataclass
class Selection:
    tests: list[str]                     # final sorted selection (incl. canaries)
    full_run: bool                       # True => just run everything
    reasons: dict[str, list[str]]        # test_id -> why it was selected
    notes: list[str] = field(default_factory=list)
    canaries: list[str] = field(default_factory=list)
    snapshot_commit: str | None = None


class _Ctx:
    """Lazily-built per-selection context (static index, snapshot helpers)."""

    def __init__(self, diff: DiffResult, store: SQLiteTraceStore, repo: str,
                 snapshot):
        self.diff = diff
        self.store = store
        self.repo = repo
        self.snapshot = snapshot
        self._static_index: StaticIndex | None = None

    @property
    def all_tests(self) -> set[str]:
        return set(self.snapshot.tests.keys())

    @property
    def has_symbols(self) -> bool:
        return any(t.symbols for t in self.snapshot.tests.values())

    def static_index(self) -> StaticIndex:
        if self._static_index is None:
            self._static_index = build_static_index(
                self.repo, self.snapshot.commit, store=self.store)
        return self._static_index

    def coverers_of_file(self, path: str) -> set[str]:
        return {tid for tid, t in self.snapshot.tests.items() if path in t.coverage}

    def coverers_of_symbol(self, path: str, symbol: str) -> set[str]:
        return {
            tid for tid, t in self.snapshot.tests.items()
            if symbol in t.symbols.get(path, [])
        }

    def readers_of(self, path: str) -> set[str]:
        return {tid for tid, t in self.snapshot.tests.items() if path in t.file_deps}

    def tests_in_file(self, path: str) -> set[str]:
        return {tid for tid in self.snapshot.tests if tid.split("::")[0] == path}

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


def select(diff: DiffResult, store: SQLiteTraceStore, repo: str,
           canary_rate: float = 0.05, seed: int | None = None) -> Selection:
    # R4: snapshot resolution
    snapshot = store.nearest_snapshot(repo, diff.base)
    if snapshot is None:
        return Selection([], full_run=True, reasons={},
                         notes=[f"R4: no trace snapshot within walk distance of "
                                f"{diff.base[:8]} -> full run"])
    if snapshot.env_fingerprint != env_fingerprint(repo):
        return Selection([], full_run=True, reasons={},
                         notes=[f"R4: env fingerprint changed -> full run"],
                         snapshot_commit=snapshot.commit)

    ctx = _Ctx(diff, store, repo, snapshot)
    selected: dict[str, list[str]] = {}
    notes: list[str] = []

    def add(test_ids: set[str], reason: str) -> None:
        for t in test_ids:
            selected.setdefault(t, []).append(reason)

    # ---- R2/R2b: config / data / unknown changes --------------------------
    for c in diff.changes:
        if c.kind == FileKind.CONFIG:
            if any(c.path.startswith(p) or f"/{p}" in c.path
                   for p in CONSERVATIVE_CONFIG_PATTERNS):
                notes.append(f"R2: {c.path} is env-level config -> select all "
                             f"(framework machinery may read it before tests)")
                add(ctx.all_tests, f"R2: env config changed ({c.path})")
            else:
                readers = ctx.readers_of(c.path)
                if readers:
                    add(readers, f"R2: reads changed config {c.path}")
                    notes.append(f"R2: {c.path} -> {len(readers)} recorded reader(s)")
                else:
                    notes.append(f"R2: {c.path} has no recorded readers -> "
                                 f"no selection beyond canaries")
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
    # same change always picks the same canaries (reproducible selections)
    if seed is None:
        payload = f"{diff.base}|{diff.head}|" + ",".join(sorted(diff.changed_paths))
        seed = int.from_bytes(hashlib.sha256(payload.encode()).digest()[:4], "big")
    unselected = sorted(ctx.all_tests - set(selected))
    canaries: list[str] = []
    if unselected and canary_rate > 0:
        rng = random.Random(seed)
        k = max(1, int(len(unselected) * canary_rate))
        canaries = sorted(rng.sample(unselected, min(k, len(unselected))))
        for cn in canaries:
            selected.setdefault(cn, []).append(
                "R7: canary (unselected, run for safety monitoring)")

    return Selection(
        tests=sorted(selected),
        full_run=False,
        reasons=selected,
        notes=notes,
        canaries=canaries,
        snapshot_commit=snapshot.commit,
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
        add(targets, f"R3: {c.status} of {c.path} -> coverers + importer closure")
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

    old_src = source_at(ctx.repo, ctx.diff.base, c.path)
    new_src = source_at(ctx.repo, ctx.diff.head, c.path)
    change = semantic_diff(old_src, new_src)

    if change.parse_error:
        notes.append(f"R6: {c.path} unparseable (syntax error?) -> file-level selection")
        add(ctx.coverers_of_file(c.path), f"R6: parse error in {c.path}")
        return

    if not change.changed_symbols and not change.added:
        notes.append(f"R6: {c.path} changed textually but not semantically "
                     f"(comments/formatting) -> no selection")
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
            # names, then to the importer closure. Never silently skip.
            member_names = change.changed_names_by_symbol.get(sym, set())
            handled = False
            if member_names:
                refs = ctx.static_index().referencers_of(member_names, exclude=c.path)
                targets = ctx.tests_touching_refs(refs)
                if targets:
                    add(targets, f"R5: references changed member of {sym}: "
                                 f"{', '.join(sorted(member_names))}")
                    notes.append(f"R5: {c.path}:{sym} members "
                                 f"[{', '.join(sorted(member_names))}] -> "
                                 f"{len(targets)} test(s) via reference index")
                    handled = True
            if not handled and member_names:
                # members changed but nobody references them by name: stay
                # conservative via importer closure of the file
                importers = ctx.static_index().importers_of(c.path, transitive_depth=2)
                targets = ctx.tests_touching_files(importers)
                if targets:
                    add(targets, f"R6: import-time change in {c.path}:{sym} "
                                 f"-> importer closure")
                    handled = True
            if not handled:
                notes.append(f"R6: changed symbol {sym} in {c.path} has no covering "
                             f"test (dead code or untested)")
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
            notes.append(f"R5: {c.path} names [{names}] -> {len(targets)} test(s) "
                         f"via static reference index")
        else:
            notes.append(f"R5: changed names [{names}] in {c.path} have no "
                         f"referencers -> select all (unknown risk)")
            add(ctx.all_tests, f"R5: unreferenced module-level change in {c.path}")
    else:
        # import statements / non-assignment module code changed
        importers = idx.importers_of(c.path, transitive_depth=2)
        targets = ctx.tests_touching_files(importers)
        if targets:
            add(targets, f"R6: module-level change in {c.path} -> importer closure")
        else:
            notes.append(f"R6: module-level change in {c.path}, no importers found "
                         f"-> select all")
            add(ctx.all_tests, f"R6: untraced module-level change in {c.path}")
