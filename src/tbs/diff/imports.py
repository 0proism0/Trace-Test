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
import subprocess
from dataclasses import dataclass, field

from tbs.diff.symbols import MODULE_SYMBOL, line_to_symbol


def git_show(repo: str, commit: str, path: str) -> str | None:
    proc = subprocess.run(
        ["git", "-C", repo, "show", f"{commit}:{path}"],
        capture_output=True, text=True,
    )
    return proc.stdout if proc.returncode == 0 else None


def list_py_files(repo: str, commit: str) -> list[str]:
    proc = subprocess.run(
        ["git", "-C", repo, "ls-tree", "-r", "--name-only", commit],
        capture_output=True, text=True, check=True,
    )
    return [p for p in proc.stdout.splitlines() if p.endswith(".py")]


def _module_to_path(module: str, py_files: set[str]) -> str | None:
    """'app.constants' -> 'app/constants.py' (if that file exists in the commit)."""
    candidate = module.replace(".", "/") + ".py"
    if candidate in py_files:
        return candidate
    pkg_init = module.replace(".", "/") + "/__init__.py"
    return pkg_init if pkg_init in py_files else None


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

    def referencers_of(self, names: set[str],
                       exclude: str | None = None) -> set[tuple[str, str]]:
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


def _extract_names_and_imports(source: str, path: str,
                               py_files: set[str]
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
                module = f"{base.replace('/', '.')}.{node.module}" if node.module else base.replace("/", ".")
            else:
                module = node.module or ""
            target = _module_to_path(module, py_files) if module else None
            if target:
                imported_files.add(target)
            # `from app.constants import TAX_RATE` references TAX_RATE directly
            for alias in node.names:
                add(alias.name, node)

    return names, imported_files


def build_static_index(repo: str, commit: str) -> StaticIndex:
    py_files = list_py_files(repo, commit)
    py_set = set(py_files)
    index = StaticIndex(commit=commit, py_files=py_files)
    for path in py_files:
        source = git_show(repo, commit, path)
        if source is None:
            continue
        names, imported = _extract_names_and_imports(source, path, py_set)
        index.imports[path] = imported
        for n, syms in names.items():
            index.references.setdefault(n, set()).update(
                (path, s) for s in syms)
    return index
