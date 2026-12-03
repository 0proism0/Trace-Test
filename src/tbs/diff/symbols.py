"""AST-based symbol tables and semantic diffs.

A *symbol* is a qualified function/method/class name, plus the pseudo-symbol
"<module>" for module-level code (imports, constants, top-level statements).

Semantic diff compares AST hashes (immune to comments/whitespace, sensitive
to logic), so a reformat selects nothing while a decorator change selects
everything the decorated function touches.
"""

from __future__ import annotations

import ast
import hashlib
from dataclasses import dataclass, field

MODULE_SYMBOL = "<module>"

_DEF_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


@dataclass(frozen=True)
class Symbol:
    qualname: str
    start: int          # 1-based first line
    end: int            # 1-based last line (inclusive)
    ast_hash: str


@dataclass
class SemanticChange:
    modified: set[str] = field(default_factory=set)
    added: set[str] = field(default_factory=set)
    deleted: set[str] = field(default_factory=set)
    moved: set[str] = field(default_factory=set)     # same hash, new location (safe)
    parse_error: bool = False
    changed_module_names: set[str] = field(default_factory=set)
    """Top-level names (constants/assignments) whose value changed — used by the
    reference index to find affected files precisely."""
    changed_names_by_symbol: dict[str, set[str]] = field(default_factory=dict)
    """For modified class/module symbols: the member names and dict-literal
    string keys whose values changed (e.g. a config dict key). Consumed by the
    reference index when the symbol itself has no runtime coverers (class
    bodies execute at import time — the collection-time blind spot)."""

    @property
    def module_level_changed(self) -> bool:
        return MODULE_SYMBOL in self.modified or self.parse_error

    @property
    def changed_symbols(self) -> set[str]:
        return self.modified | self.deleted


def _hash(node: ast.AST) -> str:
    return hashlib.sha256(ast.dump(node).encode()).hexdigest()[:16]


def _signature_stub(node: ast.AST) -> ast.AST:
    """Copy of a def/class node with child def/class bodies removed, so a
    parent's hash covers only its own logic (signature, decorators, bases,
    class-level statements) — child symbols are hashed separately."""
    import copy

    stub = copy.deepcopy(node)
    body = []
    for stmt in stub.body:  # type: ignore[attr-defined]
        if isinstance(stmt, _DEF_TYPES):
            empty = copy.deepcopy(stmt)
            empty.body = [ast.Pass()]
            if isinstance(empty, (ast.FunctionDef, ast.AsyncFunctionDef)):
                empty.decorator_list = stmt.decorator_list  # keep signature-level info
            body.append(empty)
        else:
            body.append(stmt)
    stub.body = body  # type: ignore[attr-defined]
    return stub


def symbol_table(source: str) -> dict[str, Symbol] | None:
    """Parse source into {qualname: Symbol}. None on syntax error."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None

    symbols: dict[str, Symbol] = {}

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, _DEF_TYPES):
                qual = f"{prefix}{child.name}"
                symbols[qual] = Symbol(
                    qualname=qual,
                    start=child.lineno,
                    end=child.end_lineno or child.lineno,
                    ast_hash=_hash(_signature_stub(child)),
                )
                visit(child, prefix=f"{qual}.")
            else:
                visit(child, prefix)

    visit(tree, "")

    # module-level pseudo-symbol: imports/constants/top-level statements only.
    # Top-level def/class nodes are EXCLUDED entirely: their names, signatures
    # and bodies are all captured by their own symbols, so a function rename
    # or class-attr change must not look like a module-level change.
    module_stub = ast.Module(
        body=[s for s in tree.body if not isinstance(s, _DEF_TYPES)],
        type_ignores=[],
    )
    symbols[MODULE_SYMBOL] = Symbol(
        qualname=MODULE_SYMBOL,
        start=1,
        end=len(source.splitlines()) or 1,
        ast_hash=_hash(module_stub),
    )
    return symbols


def line_to_symbol(source: str) -> dict[int, str]:
    """Map every line number to its innermost enclosing symbol."""
    table = symbol_table(source)
    if table is None:
        return {}
    intervals = sorted(
        (s for q, s in table.items() if q != MODULE_SYMBOL),
        key=lambda s: (s.start, -(s.end - s.start)),   # outer first, then inner overrides
    )
    mapping: dict[int, str] = {}
    for line in range(1, max((s.end for s in table.values()), default=1) + 1):
        mapping[line] = MODULE_SYMBOL
    for sym in intervals:
        for line in range(sym.start, sym.end + 1):
            mapping[line] = sym.qualname
    return mapping


def _assignment_names(stmts: list[ast.stmt]) -> dict[str, str]:
    """Assignments in a statement list: name -> hash of value expression.
    Also indexes identifier-like string keys of dict literals, so a change to
    one config key inside a big dict is attributed to the KEY (which is what
    consumers reference via subscript), not just the dict variable."""
    names: dict[str, str] = {}
    for stmt in stmts:
        value: ast.AST | None = None
        targets: list[ast.expr] = []
        if isinstance(stmt, ast.Assign):
            value, targets = stmt.value, list(stmt.targets)
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            value, targets = stmt.value, [stmt.target]
        if value is None:
            continue
        # dict literals — including dicts wrapped in a call, e.g.
        # default_config = ImmutableDict({"KEY": ...}): index the string KEYS
        # (that's what consumers reference: app.config["KEY"]), and hash the
        # variable itself WITHOUT dict contents, so a single-key change
        # attributes to the key, not to every referencer of the variable.
        dicts: list[ast.Dict] = []
        if isinstance(value, ast.Dict):
            dicts.append(value)
        elif isinstance(value, ast.Call):
            dicts.extend(a for a in value.args if isinstance(a, ast.Dict))
            dicts.extend(kw.value for kw in value.keywords
                         if isinstance(kw.value, ast.Dict))
        for target in targets:
            if isinstance(target, ast.Name):
                if dicts:
                    shell_src = type(value).__name__ + (
                        getattr(getattr(value, "func", None), "id", "")
                        or getattr(getattr(value, "func", None), "attr", ""))
                    names[target.id] = hashlib.sha256(
                        shell_src.encode()).hexdigest()[:16]
                else:
                    names[target.id] = _hash(value)
        for d in dicts:
            for k, v in zip(d.keys, d.values):
                if isinstance(k, ast.Constant) and isinstance(k.value, str):
                    names[k.value] = _hash(v)
    return names


def _find_symbol_body(tree: ast.Module, qualname: str) -> list[ast.stmt] | None:
    """Statement list of the symbol's own body (class body or module body)."""
    if qualname == MODULE_SYMBOL:
        return tree.body
    node: ast.AST = tree
    for part in qualname.split("."):
        found = None
        for child in ast.iter_child_nodes(node):
            if isinstance(child, _DEF_TYPES) and child.name == part:
                found = child
                break
        if found is None:
            return None
        node = found
    return getattr(node, "body", None)


def _changed_names(old_source: str, new_source: str, qualname: str) -> set[str]:
    """Member/dict-key names whose values changed inside a class/module body."""
    try:
        old_tree, new_tree = ast.parse(old_source), ast.parse(new_source)
    except SyntaxError:
        return set()
    old_body = _find_symbol_body(old_tree, qualname)
    new_body = _find_symbol_body(new_tree, qualname)
    if old_body is None or new_body is None:
        return set()
    old_names = _assignment_names(old_body)
    new_names = _assignment_names(new_body)
    return {n for n in set(old_names) | set(new_names)
            if old_names.get(n) != new_names.get(n)}


def semantic_diff(old_source: str | None, new_source: str | None) -> SemanticChange:
    """Compare two versions of a Python file at symbol granularity."""
    change = SemanticChange()
    old_table = symbol_table(old_source) if old_source is not None else {}
    new_table = symbol_table(new_source) if new_source is not None else {}
    if old_table is None or new_table is None:
        change.parse_error = True
        return change

    for qual, sym in new_table.items():
        if qual not in old_table:
            change.added.add(qual)
        elif old_table[qual].ast_hash != sym.ast_hash:
            change.modified.add(qual)
        elif old_table[qual].start != sym.start:
            change.moved.add(qual)
    for qual in old_table:
        if qual not in new_table:
            change.deleted.add(qual)

    # which top-level constant/variable names changed value?
    if MODULE_SYMBOL in change.modified:
        change.changed_module_names = _changed_names(
            old_source or "", new_source or "", MODULE_SYMBOL)
        # if non-assignment module code changed (imports etc.) we can't name it:
        # changed_module_names stays possibly-empty and callers stay conservative

    # for modified CLASS symbols: which members / config-dict keys changed?
    # (class bodies execute at import time -> no runtime coverers -> the
    # selector needs these names for the static-reference fallback)
    for qual in change.modified:
        if qual == MODULE_SYMBOL:
            continue
        # only class-like symbols (their body holds assignments); functions
        # rarely do, and _assignment_names simply finds nothing there
        names = _changed_names(old_source or "", new_source or "", qual)
        if names:
            change.changed_names_by_symbol[qual] = names
    return change
