"""Static reference index and import graph for a commit.

Used for the cases runtime traces cannot see:
  - collection-time files (constants modules): who *references* the changed name?
  - deleted/renamed symbols: who references the dead name?
  - module-level changes with no named constants: who *imports* this module?

Everything is computed from `git show <commit>:<path>` so results reflect the
commit being analyzed, not the working tree.
"""

from __future__ import annotations

import ast
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from tbs.diff.symbols import MODULE_SYMBOL, line_to_symbol


def git_show(repo: str, commit: str, path: str) -> str | None:
    proc = subprocess.run(
        ["git", "-C", repo, "show", f"{commit}:{path}"],
        check=False,
        capture_output=True,
        text=True,
    )
    return proc.stdout if proc.returncode == 0 else None


def git_show_many(repo: str, commit: str, paths: list[str]) -> dict[str, str | None]:
    """Read many files at one commit via a SINGLE `git cat-file --batch`
    process. Scale note: spawning one `git show` per file costs ~5-10 ms
    each — seconds on large repos; batching does it in one round trip.
    Responses arrive in query order; headers carry the resolved sha, so we
    consume blobs sequentially per the query list."""
    if not paths:
        return {}
    proc = subprocess.run(
        ["git", "-C", repo, "cat-file", "--batch"],
        input="".join(f"{commit}:{p}\n" for p in paths).encode(),
        check=False,
        capture_output=True,
    )
    out = proc.stdout
    result: dict[str, str | None] = {}
    pos = 0
    for path in paths:
        try:
            end = out.index(b"\n", pos)
        except ValueError:
            result[path] = None
            continue
        header = out[pos:end].decode()
        pos = end + 1
        if header.endswith(" missing"):
            result[path] = None
            continue
        try:
            size = int(header.rsplit(" ", 1)[1])
        except (ValueError, IndexError):
            result[path] = None
            continue
        result[path] = out[pos : pos + size].decode("utf-8", errors="replace")
        pos += size + 1  # skip blob + trailing newline
    return result


def source_at(repo: str, ref: str | None, path: str) -> str | None:
    """Source of `path` at `ref` — or the working tree when ref is WORKTREE/None."""
    if ref in (None, "", "WORKTREE"):
        p = Path(repo) / path
        return p.read_text() if p.exists() else None
    return git_show(repo, ref, path)


def list_py_files(repo: str, commit: str) -> list[str]:
    proc = subprocess.run(
        ["git", "-C", repo, "ls-tree", "-r", "--name-only", commit],
        capture_output=True,
        text=True,
        check=True,
    )
    return [p for p in proc.stdout.splitlines() if p.endswith(".py")]


def _module_to_path(module: str, py_files: frozenset[str] | set[str]) -> str | None:
    """Resolve a module in flat or src-layout, if it exists in the commit."""
    module_path = module.replace(".", "/")
    for root in ("", "src/"):
        candidate = f"{root}{module_path}.py"
        if candidate in py_files:
            return candidate
        pkg_init = f"{root}{module_path}/__init__.py"
        if pkg_init in py_files:
            return pkg_init
    return None


@dataclass
class StaticIndex:
    commit: str
    py_files: list[str]
    # name -> {(file, enclosing_symbol)} referencing it — symbol-level
    # precision so a config-key reference selects only the consuming
    # function's coverers, not every test touching the file
    references: dict[str, set[tuple[str, str]]] = field(default_factory=dict)
    # file -> set of repo files it imports
    imports: dict[str, set[str]] = field(default_factory=dict)

    def referencers_of(self, names: set[str], exclude: str | None = None) -> set[tuple[str, str]]:
        out: set[tuple[str, str]] = set()
        for n in names:
            out |= self.references.get(n, set())
        return {(f, s) for f, s in out if f != exclude}

    def importers_of(self, path: str, transitive_depth: int = 1) -> set[str]:
        """Files importing `path`, optionally following the chain upwards."""
        result: set[str] = set()
        frontier = {path}
        for _ in range(transitive_depth):
            next_frontier: set[str] = set()
            for f, deps in self.imports.items():
                if deps & frontier and f not in result:
                    result.add(f)
                    next_frontier.add(f)
            frontier = next_frontier
            if not frontier:
                break
        return result


def _extract_names_and_imports(
    source: str, path: str, py_files: frozenset[str] | set[str]
) -> tuple[dict[str, set[str]], set[str]]:
    """Returns ({name: {enclosing symbols}}, imported repo files)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}, set()

    lmap = line_to_symbol(source)

    def sym_of(node: ast.AST) -> str:
        return lmap.get(getattr(node, "lineno", 0), MODULE_SYMBOL)

    names: dict[str, set[str]] = {}

    def add(name: str, node: ast.AST) -> None:
        names.setdefault(name, set()).add(sym_of(node))

    imported_files: set[str] = set()
    package = path.rsplit("/", 1)[0] if "/" in path else ""

    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            add(node.id, node)
        elif isinstance(node, ast.Attribute):
            add(node.attr, node)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            # identifier-like string literals: config-dict keys are consumed
            # via subscript (app.config["SOME_KEY"]), invisible to Name/
            # Attribute indexing — index them as references too.
            v = node.value
            if 3 <= len(v) <= 64 and v.replace("_", "a").isalnum() and not v[0].isdigit():
                add(v, node)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                target = _module_to_path(alias.name, py_files)
                if target:
                    imported_files.add(target)
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # relative import
                base_parts = package.split("/") if package else []
                up = node.level - 1
                base = "/".join(base_parts[: len(base_parts) - up]) if up <= len(base_parts) else ""
                module = (
                    f"{base.replace('/', '.')}.{node.module}"
                    if node.module
                    else base.replace("/", ".")
                )
            else:
                module = node.module or ""
            target = _module_to_path(module, py_files) if module else None
            if target:
                imported_files.add(target)
            for alias in node.names:
                # `from pkg import submodule` imports both pkg/__init__.py and
                # pkg/submodule.py. Trying the longer module first is safe for
                # `from pkg.mod import name`: no pkg/mod/name.py normally exists.
                if module and alias.name != "*":
                    submodule = _module_to_path(f"{module}.{alias.name}", py_files)
                    if submodule:
                        imported_files.add(submodule)
                # `from app.constants import TAX_RATE` references TAX_RATE directly.
                add(alias.name, node)

    return names, imported_files


# per-process memo + optional DB cache (Fix 2): the index is a pure
# function of (repo, commit), so it is computed at most once per commit.
_INDEX_CACHE: dict[tuple[str, str, str], StaticIndex] = {}

# --- multiprocess parsing (10GB-scale: AST parse is CPU-bound) ---
_WORKER_PY_FILES: frozenset[str] = frozenset()


def _init_parse_worker(py_files: frozenset[str]) -> None:
    global _WORKER_PY_FILES
    _WORKER_PY_FILES = py_files


def _parse_worker(args: tuple[str, str]) -> tuple[str, dict, set]:
    path, source = args
    names, imported = _extract_names_and_imports(source, path, _WORKER_PY_FILES)
    return path, names, imported


def _parse_all(
    items: list[tuple[str, str]], py_files: frozenset[str], workers: int
) -> list[tuple[str, dict, set]]:
    if workers > 1 and len(items) > 200:
        from multiprocessing import Pool

        with Pool(workers, initializer=_init_parse_worker, initargs=(py_files,)) as pool:
            return pool.map(_parse_worker, items, chunksize=16)
    _init_parse_worker(py_files)
    return [_parse_worker(a) for a in items]


# Import resolution depends on both this parser and the commit's file universe.
# Bump this to invalidate stale whole-index and per-blob analysis caches.
PARSER_VERSION = "v3"


def list_py_files_with_hashes(repo: str, commit: str) -> dict[str, str]:
    """一次 ls-tree 调用取所有 .py 文件的 blob 哈希（P2.4 增量索引依据）。"""
    out = subprocess.run(
        ["git", "-C", repo, "ls-tree", "-r", commit],
        capture_output=True,
        text=True,
        check=True,
    )
    result: dict[str, str] = {}
    for line in out.stdout.splitlines():
        meta, _, path = line.partition("\t")
        if path.endswith(".py"):
            result[path] = meta.split()[2]
    return result


def build_static_index(repo: str, commit: str, store=None) -> StaticIndex:
    key = (str(Path(repo).resolve()), commit, PARSER_VERSION)
    if key in _INDEX_CACHE:
        return _INDEX_CACHE[key]
    if store is not None:
        cached = store.get_cached_index(commit)
        if cached is not None and cached.get("parser_version") == PARSER_VERSION:
            index = StaticIndex(
                commit=commit,
                py_files=cached["py_files"],
                references={
                    n: {(f, s) for f, s in pairs} for n, pairs in cached["references"].items()
                },
                imports={f: set(v) for f, v in cached["imports"].items()},
            )
            _INDEX_CACHE[key] = index
            return index

    py_files = list_py_files(repo, commit)
    py_set = frozenset(py_files)
    sources = git_show_many(repo, commit, py_files)  # one batched git call
    index = StaticIndex(commit=commit, py_files=py_files)
    items = [(p, s) for p in py_files if (s := sources.get(p)) is not None]
    # P2.4：blob 级缓存——同一 blob 哈希永不重解析（未变文件不重读）
    blob_hashes = list_py_files_with_hashes(repo, commit) if store else {}
    to_parse: list[tuple[str, str]] = []
    cached_results: list[tuple[str, dict, set]] = []
    for path, source in items:
        bh = blob_hashes.get(path)
        if bh and store is not None:
            row = store.con.execute(
                "SELECT payload FROM blob_analysis WHERE blob_hash = ? AND parser_version = ?",
                (bh, PARSER_VERSION),
            ).fetchone()
            if row:
                import json as _json

                payload = _json.loads(row[0])
                cached_results.append(
                    (
                        path,
                        {n: set(syms) for n, syms in payload["names"].items()},
                        set(payload["imports"]),
                    )
                )
                continue
        to_parse.append((path, source))

    worker_count = min(8, os.cpu_count() or 1)
    parsed = _parse_all(to_parse, py_set, worker_count)
    for path, names, imported in parsed:
        if store is not None and blob_hashes.get(path):
            import json as _json

            payload = _json.dumps(
                {
                    "names": {n: sorted(syms) for n, syms in names.items()},
                    "imports": sorted(imported),
                }
            )
            store.con.execute(
                "INSERT OR REPLACE INTO blob_analysis VALUES (?, ?, ?)",
                (blob_hashes[path], PARSER_VERSION, payload),
            )
    for path, names, imported in cached_results + parsed:
        index.imports[path] = imported
        for n, syms in names.items():
            index.references.setdefault(n, set()).update((path, s) for s in syms)

    if store is not None:
        store.put_cached_index(
            commit,
            {
                "parser_version": PARSER_VERSION,
                "py_files": py_files,
                "references": {
                    n: sorted([list(p) for p in pairs]) for n, pairs in index.references.items()
                },
                "imports": {f: sorted(v) for f, v in index.imports.items()},
            },
        )
    _INDEX_CACHE[key] = index
    return index
