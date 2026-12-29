"""Parse git diffs into classified changed regions.

Uses `git diff --unified=0` for exact changed line ranges, plus
`git diff --name-status` for added/deleted/renamed detection.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from tbs.diff.classify import FileKind, classify

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass(frozen=True)
class FileChange:
    path: str  # repo-relative, POSIX (new path for renames)
    kind: FileKind
    added_lines: frozenset[int]  # line numbers in the NEW version
    status: str  # "M" | "A" | "D" | "R"
    old_path: str | None = None  # set for renames

    @property
    def is_delete_or_rename(self) -> bool:
        return self.status in {"D", "R"}


@dataclass
class DiffResult:
    base: str
    head: str
    changes: list[FileChange] = field(default_factory=list)

    def by_kind(self, kind: FileKind) -> list[FileChange]:
        return [c for c in self.changes if c.kind == kind]

    @property
    def changed_paths(self) -> list[str]:
        return [c.path for c in self.changes]


def _git(repo: str, *args: str) -> str:
    out = subprocess.run(
        ["git", "-C", repo, *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return out.stdout


def normalize_path(path: str) -> str:
    """Normalize to repo-relative POSIX form. Idempotent."""
    p = path.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def parse_unified_patch(text: str, base: str) -> DiffResult:
    """从保存的统一 diff patch 重建 DiffResult（消费工作区审计存档）。"""
    result = DiffResult(base=base, head="WORKTREE")
    lines_by_path: dict[str, set[int]] = {}
    current: str | None = None
    for line in text.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            current = None if target == "/dev/null" else normalize_path(target.removeprefix("b/"))
            if current is not None:
                lines_by_path.setdefault(current, set())
        elif current is not None and line.startswith("@@"):
            m = _HUNK_RE.match(line)
            if m:
                new_start = int(m.group(3))
                new_count = int(m.group(4)) if m.group(4) is not None else 1
                if new_count == 0:
                    lines_by_path[current].add(new_start)
                else:
                    lines_by_path[current].update(range(new_start, new_start + new_count))
    for path, lines in sorted(lines_by_path.items()):
        result.changes.append(
            FileChange(
                path=path,
                kind=classify(path),
                added_lines=frozenset(lines),
                status="M",
            )
        )
    return result


def capture_worktree_patch(repo: str, base: str) -> str:
    """Capture tracked and untracked worktree content as an applicable patch."""
    patches = [_git(repo, "diff", "--binary", "--full-index", "-M", base)]
    untracked = _git(repo, "ls-files", "--others", "--exclude-standard", "-z")
    for raw_path in untracked.split("\0"):
        if not raw_path:
            continue
        proc = subprocess.run(
            [
                "git",
                "-C",
                repo,
                "diff",
                "--binary",
                "--full-index",
                "--no-index",
                "--",
                "/dev/null",
                raw_path,
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        if proc.returncode not in (0, 1):
            raise subprocess.CalledProcessError(
                proc.returncode, proc.args, output=proc.stdout, stderr=proc.stderr
            )
        patches.append(proc.stdout)
    return "".join(patches)


def get_diff(
    repo: str,
    base: str,
    head: str | None,
    source_roots: tuple[str, ...] = (),
    test_roots: tuple[str, ...] = (),
) -> DiffResult:
    """Compute classified changed regions between base and head.

    head may be "WORKTREE" (or None): diff the base commit against the
    uncommitted working tree (staged + unstaged changes), including untracked
    files that are not excluded by gitignore.
    """
    worktree = head in (None, "", "WORKTREE")
    range_spec = base if worktree else f"{base}..{head}"
    head_str = "WORKTREE" if worktree else (head or "HEAD")
    result = DiffResult(base=base, head=head_str)

    # name-status: handles A/D/R/M (R lines look like: R100\told\tnew)
    name_status = _git(repo, "diff", "--name-status", "-M", range_spec)
    status_by_path: dict[str, tuple[str, str | None]] = {}
    for line in name_status.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        code = parts[0]
        if code.startswith("R"):
            old, new = normalize_path(parts[1]), normalize_path(parts[2])
            status_by_path[new] = ("R", old)
        elif code.startswith("D"):
            status_by_path[normalize_path(parts[1])] = ("D", None)
        else:
            status_by_path[normalize_path(parts[1])] = (code[0], None)

    # unified=0 diff for changed line ranges (new-file side)
    diff_text = _git(repo, "diff", "--unified=0", "-M", range_spec)
    lines_by_path: dict[str, set[int]] = {}
    current_path: str | None = None
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            current_path = (
                None if target == "/dev/null" else normalize_path(target.removeprefix("b/"))
            )
            if current_path is not None:
                lines_by_path.setdefault(current_path, set())
        elif current_path is not None and line.startswith("@@"):
            m = _HUNK_RE.match(line)
            if m:
                new_start = int(m.group(3))
                new_count = int(m.group(4)) if m.group(4) is not None else 1
                # count==0 means pure deletion at that position: record the
                # boundary line so deletions still map to *some* region
                if new_count == 0:
                    lines_by_path[current_path].add(new_start)
                else:
                    lines_by_path[current_path].update(range(new_start, new_start + new_count))

    # `git diff` omits untracked files. They are still real WORKTREE changes:
    # in particular, an untracked test is absent from every trace snapshot.
    if worktree:
        untracked = _git(repo, "ls-files", "--others", "--exclude-standard", "-z")
        for raw_path in untracked.split("\0"):
            if not raw_path:
                continue
            path = normalize_path(raw_path)
            if path in status_by_path:
                continue
            data = (Path(repo) / path).read_bytes()
            lines_by_path[path] = set(range(1, len(data.splitlines()) + 1))
            status_by_path[path] = ("A", None)

    for path, (status, old_path) in sorted(status_by_path.items()):
        result.changes.append(
            FileChange(
                path=path,
                kind=classify(path, source_roots, test_roots),
                added_lines=frozenset(lines_by_path.get(path, set())),
                status=status,
                old_path=old_path,
            )
        )
    return result
