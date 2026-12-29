import subprocess
from pathlib import Path

import pytest

from tbs.diff.git_diff import get_diff
from tbs.diff.imports import PARSER_VERSION, build_static_index
from tbs.recorder.runner import SCHEMA_VERSION, TestTrace, TraceRecord
from tbs.select import engine
from tbs.select.engine import select
from tbs.store.db import SQLiteTraceStore


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _write(repo: Path, files: dict[str, str]) -> None:
    for name, source in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)


def _repo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "tests@example.com")
    _git(repo, "config", "user.name", "TBS Tests")
    _write(repo, files)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    return repo, _git(repo, "rev-parse", "HEAD")


def _trace(test_id: str = "tests/test_existing.py::test_existing") -> TestTrace:
    return TestTrace(
        test_id=test_id,
        outcome="passed",
        duration_ms=1,
        coverage={"app/other.py": [1]},
        symbols={"app/other.py": ["<module>"]},
    )


def _select_worktree(
    repo: Path,
    base: str,
    monkeypatch: pytest.MonkeyPatch,
    db_path: Path,
    traces: dict[str, TestTrace] | None = None,
    snapshot_commit: str | None = None,
    lazy: bool = False,
):
    monkeypatch.setattr(engine, "env_fingerprint", lambda _repo: "test-env")
    store = SQLiteTraceStore(db_path)
    traces = traces or {_trace().test_id: _trace()}
    store.put_snapshot(
        TraceRecord(
            schema_version=SCHEMA_VERSION,
            commit=snapshot_commit or base,
            recorded_at=1.0,
            env_fingerprint="test-env",
            duration_ms_total=1,
            tests=traces,
        )
    )
    try:
        diff = get_diff(str(repo), base, "WORKTREE")
        return diff, select(diff, store, str(repo), canary_rate=0, lazy=lazy)
    finally:
        store.close()


def test_worktree_includes_nonignored_untracked_tests_and_full_runs(tmp_path, monkeypatch):
    repo, base = _repo(
        tmp_path,
        {".gitignore": "ignored.py\n", "tests/test_existing.py": "def test_existing(): pass\n"},
    )
    _write(
        repo,
        {
            "tests/test_new.py": "def test_new(): pass\n",
            "ignored.py": "raise RuntimeError('must be ignored')\n",
        },
    )

    diff, selection = _select_worktree(repo, base, monkeypatch, tmp_path / "trace.db")

    assert [(c.path, c.status) for c in diff.changes] == [("tests/test_new.py", "A")]
    assert diff.changes[0].added_lines == frozenset({1})
    assert selection.full_run
    assert selection.tests == []


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        ("tests/conftest.py", "VALUE = 1\n", "VALUE = 2\n"),
        ("config/settings.yaml", "enabled: false\n", "enabled: true\n"),
        ("app/mod.py", "def helper():\n    return 1\n", "def helper():\n    return 2\n"),
    ],
)
@pytest.mark.parametrize("lazy", [False, True])
def test_unknown_collection_config_or_code_references_full_run(
    tmp_path, monkeypatch, path, old, new, lazy
):
    repo, base = _repo(tmp_path, {path: old, "app/other.py": "VALUE = 1\n"})
    _write(repo, {path: new})

    _, selection = _select_worktree(repo, base, monkeypatch, tmp_path / "trace.db", lazy=lazy)

    assert selection.full_run
    assert selection.tests == []


@pytest.mark.parametrize(
    "new_source",
    [
        "def test_existing(): pass\n\ndef test_added(): pass\n",
        "def test_existing(:\n",
    ],
)
@pytest.mark.parametrize("lazy", [False, True])
def test_test_universe_changes_and_collection_failures_full_run(
    tmp_path, monkeypatch, new_source, lazy
):
    repo, base = _repo(tmp_path, {"tests/test_existing.py": "def test_existing(): pass\n"})
    _write(repo, {"tests/test_existing.py": new_source})

    _, selection = _select_worktree(repo, base, monkeypatch, tmp_path / "trace.db", lazy=lazy)

    assert selection.full_run
    assert selection.tests == []


@pytest.mark.parametrize("lazy", [False, True])
def test_unparseable_code_full_runs(tmp_path, monkeypatch, lazy):
    repo, base = _repo(tmp_path, {"app/mod.py": "VALUE = 1\n"})
    _write(repo, {"app/mod.py": "VALUE = (\n"})

    _, selection = _select_worktree(repo, base, monkeypatch, tmp_path / "trace.db", lazy=lazy)

    assert selection.full_run


@pytest.mark.parametrize(
    "addition",
    [
        "class Boom:\n    raise RuntimeError('import-time regression')\n",
        "@decorator\ndef decorated():\n    pass\n",
    ],
)
@pytest.mark.parametrize("lazy", [False, True])
def test_added_definitions_with_import_time_effects_full_run(tmp_path, monkeypatch, addition, lazy):
    repo, base = _repo(
        tmp_path,
        {
            "app/mod.py": "def decorator(func):\n    return func\n",
            "tests/test_existing.py": "def test_existing(): pass\n",
        },
    )
    source = (repo / "app/mod.py").read_text()
    _write(repo, {"app/mod.py": source + "\n" + addition})

    _, selection = _select_worktree(repo, base, monkeypatch, tmp_path / "trace.db", lazy=lazy)

    assert selection.full_run
    assert "added definitions" in " ".join(selection.notes)


@pytest.mark.parametrize("lazy", [False, True])
def test_added_definition_selects_reliable_importers(tmp_path, monkeypatch, lazy):
    repo, base = _repo(
        tmp_path,
        {
            "app/mod.py": "VALUE = 1\n",
            "app/consumer.py": "import app.mod\n",
            "tests/test_existing.py": "def test_existing(): pass\n",
        },
    )
    _write(repo, {"app/mod.py": "VALUE = 1\n\nclass Added:\n    pass\n"})
    test_id = "tests/test_existing.py::test_existing"
    trace = TestTrace(
        test_id=test_id,
        outcome="passed",
        duration_ms=1,
        coverage={"app/consumer.py": [1]},
        symbols={"app/consumer.py": ["<module>"]},
    )

    _, selection = _select_worktree(
        repo,
        base,
        monkeypatch,
        tmp_path / "trace.db",
        {test_id: trace},
        lazy=lazy,
    )

    assert not selection.full_run
    assert selection.tests == [test_id]


@pytest.mark.parametrize("lazy", [False, True])
def test_data_change_full_runs_to_include_dynamically_added_tests(tmp_path, monkeypatch, lazy):
    repo, base = _repo(
        tmp_path,
        {"tests/test_existing.py": "def test_existing(): pass\n", "cases.data": "old\n"},
    )
    _write(repo, {"cases.data": "new\n"})

    _, selection = _select_worktree(repo, base, monkeypatch, tmp_path / "trace.db", lazy=lazy)

    assert selection.full_run
    assert selection.tests == []


@pytest.mark.parametrize("missing", ["old", "new"])
@pytest.mark.parametrize("lazy", [False, True])
def test_missing_modified_source_evidence_full_runs(tmp_path, monkeypatch, missing, lazy):
    repo, base = _repo(tmp_path, {"app/mod.py": "def helper():\n    return 1\n"})
    _write(repo, {"app/mod.py": "def helper():\n    return 2\n"})
    if missing == "old":
        monkeypatch.setattr(engine, "git_show_many", lambda *args: {"app/mod.py": None})
    else:
        monkeypatch.setattr(engine, "source_at", lambda *args: None)

    _, selection = _select_worktree(repo, base, monkeypatch, tmp_path / "trace.db", lazy=lazy)

    assert selection.full_run
    assert "missing source evidence" in " ".join(selection.notes)


def test_test_body_change_still_selects_only_that_file(tmp_path, monkeypatch):
    repo, base = _repo(tmp_path, {"tests/test_existing.py": "def test_existing():\n    assert 1\n"})
    _write(repo, {"tests/test_existing.py": "def test_existing():\n    assert 2\n"})

    _, selection = _select_worktree(repo, base, monkeypatch, tmp_path / "trace.db")

    assert not selection.full_run
    assert selection.tests == ["tests/test_existing.py::test_existing"]


def test_src_layout_from_package_import_submodule_and_cache_invalidation(tmp_path):
    repo, base = _repo(
        tmp_path,
        {
            "src/pkg/__init__.py": "",
            "src/pkg/mod.py": "VALUE = 1\n",
            "src/pkg/consumer.py": "from pkg import mod\n",
        },
    )
    store = SQLiteTraceStore(tmp_path / "trace.db")
    try:
        index = build_static_index(str(repo), base, store=store)
        expected = {"src/pkg/__init__.py", "src/pkg/mod.py"}
        assert index.imports["src/pkg/consumer.py"] == expected

        # Simulate an index persisted before the import parser fix.
        store.put_cached_index(base, {"py_files": [], "references": {}, "imports": {}})
        from tbs.diff import imports as imports_mod

        imports_mod._INDEX_CACHE.clear()
        rebuilt = build_static_index(str(repo), base, store=store)
        assert rebuilt.imports["src/pkg/consumer.py"] == expected
        assert store.get_cached_index(base)["parser_version"] == PARSER_VERSION
    finally:
        store.close()


@pytest.mark.parametrize("lazy", [False, True])
def test_ancestor_snapshot_with_different_tree_full_runs(tmp_path, monkeypatch, lazy):
    repo, ancestor = _repo(
        tmp_path,
        {
            "app/constants.py": "VALUE = 1\n",
            "tests/test_existing.py": "def test_existing(): pass\n",
        },
    )
    # This file exists only in the base tree, not in the ancestor's trace tree.
    _write(
        repo,
        {"app/consumer.py": "from app.constants import VALUE\n\ndef use():\n    return VALUE\n"},
    )
    _git(repo, "add", "app/consumer.py")
    _git(repo, "commit", "-qm", "add consumer")
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, {"app/constants.py": "VALUE = 2\n"})

    test_id = "tests/test_existing.py::test_existing"
    trace = TestTrace(
        test_id=test_id,
        outcome="passed",
        duration_ms=1,
        coverage={"app/consumer.py": [1, 4]},
        symbols={"app/consumer.py": ["<module>", "use"]},
    )
    _, selection = _select_worktree(
        repo,
        base,
        monkeypatch,
        tmp_path / "trace.db",
        {test_id: trace},
        snapshot_commit=ancestor,
        lazy=lazy,
    )
    assert selection.full_run
    assert selection.tests == []


@pytest.mark.parametrize("lazy", [False, True])
def test_identical_tree_ancestor_snapshot_is_accepted(tmp_path, monkeypatch, lazy):
    repo, ancestor = _repo(
        tmp_path,
        {
            "app/mod.py": "def helper():\n    return 1\n",
            "tests/test_existing.py": "def test_existing(): pass\n",
        },
    )
    _git(repo, "commit", "--allow-empty", "-qm", "same tree")
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, {"app/mod.py": "def helper():\n    return 2\n"})

    test_id = "tests/test_existing.py::test_existing"
    trace = TestTrace(
        test_id=test_id,
        outcome="passed",
        duration_ms=1,
        coverage={"app/mod.py": [2]},
        symbols={"app/mod.py": ["helper"]},
    )
    _, selection = _select_worktree(
        repo,
        base,
        monkeypatch,
        tmp_path / "trace.db",
        {test_id: trace},
        snapshot_commit=ancestor,
        lazy=lazy,
    )

    assert not selection.full_run
    assert selection.tests == [test_id]


def test_dynamic_parametrize_node_id_change_full_runs(tmp_path, monkeypatch):
    old_source = (
        "import pytest\n@pytest.mark.parametrize('value', [1])\ndef test_existing(value): pass\n"
    )
    new_source = old_source.replace("[1]", "[1, 2]")
    repo, base = _repo(tmp_path, {"tests/test_existing.py": old_source})
    _write(repo, {"tests/test_existing.py": new_source})
    test_id = "tests/test_existing.py::test_existing[1]"

    _, selection = _select_worktree(
        repo,
        base,
        monkeypatch,
        tmp_path / "trace.db",
        {test_id: _trace(test_id)},
    )

    assert selection.full_run
    assert selection.tests == []
