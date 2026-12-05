import subprocess
from pathlib import Path

import pytest

from tbs.diff.classify import FileKind
from tbs.diff.git_diff import get_diff, normalize_path

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


@pytest.fixture(scope="module")
def main_head() -> str:
    out = subprocess.run(
        ["git", "-C", str(FIXTURE), "rev-parse", "main"],
        check=True,
        capture_output=True,
        text=True,
    )
    return out.stdout.strip()


def test_normalize_path():
    assert normalize_path("./a/b.py") == "a/b.py"
    assert normalize_path("a\\b.py") == "a/b.py"
    assert normalize_path("a/b.py") == "a/b.py"


def test_single_line_change(main_head):
    diff = get_diff(str(FIXTURE), main_head, "reg-03-lockout")
    assert len(diff.changes) == 1
    c = diff.changes[0]
    assert c.path == "app/auth.py"
    assert c.kind == FileKind.CODE
    assert c.status == "M"
    assert c.added_lines == frozenset({31})


def test_config_change_classified(main_head):
    diff = get_diff(str(FIXTURE), main_head, "reg-06-config-yaml")
    assert [c.kind for c in diff.changes] == [FileKind.CONFIG]


def test_diff_is_deterministic(main_head):
    d1 = get_diff(str(FIXTURE), main_head, "reg-01-discount-rate")
    d2 = get_diff(str(FIXTURE), main_head, "reg-01-discount-rate")
    assert d1.changes == d2.changes
