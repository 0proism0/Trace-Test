"""Classify changed files into categories that drive selection policy."""

from __future__ import annotations

from enum import Enum
from pathlib import PurePosixPath


class FileKind(Enum):
    CODE = "code"  # source .py
    TEST_CODE = "test_code"  # test .py (a changed test always selects itself)
    CONFIG = "config"  # yaml/toml/ini/env — may affect behavior, not in coverage
    DATA = "data"  # json/csv/sql/fixtures
    UNKNOWN = "unknown"  # anything else -> conservative


CONFIG_SUFFIXES = {".yaml", ".yml", ".toml", ".ini", ".cfg"}
DATA_SUFFIXES = {".json", ".csv", ".sql", ".xml"}
TEST_DIR_NAMES = {"tests", "test", "testing"}
TEST_FILE_PREFIX = "test_"


def classify(
    path: str, source_roots: tuple[str, ...] = (), test_roots: tuple[str, ...] = ()
) -> FileKind:
    """Classify a repo-relative POSIX path.

    source_roots / test_roots allow explicit overrides, e.g. ("app/",) / ("tests/",).
    Without them we fall back to naming heuristics.
    """
    p = PurePosixPath(path)
    name = p.name

    # Only actual test modules (and conftest) are TEST_CODE. Helpers below a
    # conventional test directory must use CODE selection.
    is_test_module = name.startswith(TEST_FILE_PREFIX) or name == "conftest.py"

    # Explicit custom roots may contain arbitrarily named test modules, but
    # conventional tests/ directories still use test_*.py/conftest.py naming.
    if test_roots and any(path.startswith(r) for r in test_roots):
        if name.endswith(".py"):
            if set(p.parts) & TEST_DIR_NAMES and not is_test_module:
                return FileKind.CODE
            return FileKind.TEST_CODE
        return FileKind.DATA
    if source_roots and any(path.startswith(r) for r in source_roots):
        return FileKind.CODE if name.endswith(".py") else _non_py_kind(p)

    # heuristics
    if name.endswith(".py"):
        if is_test_module:
            return FileKind.TEST_CODE
        return FileKind.CODE
    return _non_py_kind(p)


def _non_py_kind(p: PurePosixPath) -> FileKind:
    name = p.name
    suffix = p.suffix.lower()
    if name.startswith(".env") or name in {"pyproject.toml", "setup.cfg", "tox.ini", ".coveragerc"}:
        return FileKind.CONFIG
    if suffix in CONFIG_SUFFIXES:
        return FileKind.CONFIG
    if suffix in DATA_SUFFIXES or "fixtures" in p.parts:
        return FileKind.DATA
    return FileKind.UNKNOWN
