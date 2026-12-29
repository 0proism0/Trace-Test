"""Immutable source reconstruction for committed and worktree audits."""

from __future__ import annotations

import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from tbs.diff.git_diff import DiffResult, get_diff


def _git(repo: str, *args: str, input_text: str | None = None) -> str:
    return subprocess.run(
        ["git", "-C", repo, *args],
        input=input_text,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@contextmanager
def reconstructed_audit(
    repo: str, base: str, head: str, worktree_patch: str | None
) -> Iterator[tuple[str, DiffResult]]:
    """Yield the repository and diff that exactly represent a saved audit.

    Worktree patches are applied in a detached temporary worktree, never to the
    user's current checkout. The temporary repository shares the same immutable
    commit history, so snapshot and static-index lookup continue to work.
    """
    resolved_base = _git(repo, "rev-parse", "--verify", base)
    if worktree_patch is None:
        yield repo, get_diff(repo, resolved_base, head)
        return

    with tempfile.TemporaryDirectory(prefix="tbs-audit-") as tmp:
        worktree = Path(tmp) / "repo"
        _git(repo, "worktree", "add", "--detach", str(worktree), resolved_base)
        try:
            if worktree_patch:
                patch_text = worktree_patch.rstrip() + "\n"
                _git(
                    str(worktree),
                    "apply",
                    "--index",
                    "--whitespace=nowarn",
                    "-",
                    input_text=patch_text,
                )
            yield str(worktree), get_diff(str(worktree), resolved_base, "WORKTREE")
        finally:
            _git(repo, "worktree", "remove", "--force", str(worktree))
