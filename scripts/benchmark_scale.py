#!/usr/bin/env python3
"""Scale benchmark: a synthetic repo with real git history, many modules,
many tests, and several recorded snapshots. Measures the numbers that matter
when there are 'more commits and more code': recording time, selection time
(hot/warm/deep-base), and store size.

Usage: python scripts/benchmark_scale.py [--modules 100] [--tests-per 8]
                                         [--commits 100] [--snapshots 4]
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from tbs.diff.git_diff import get_diff                      # noqa: E402
from tbs.recorder.runner import run_and_record              # noqa: E402
from tbs.select.engine import select                        # noqa: E402
from tbs.store.db import SQLiteTraceStore                   # noqa: E402

REPO = ROOT / "testbeds" / "scale_repo"

MODULE_TEMPLATE = '''"""Synthetic module {i}."""
from pkg import mod_{dep:03d} as dep_mod

BASE = {i}


def f_{i}_a(x):
    return x + BASE


def f_{i}_b(x):
    return dep_mod.f_{dep}_a(x) * 2


def f_{i}_c(x):
    return f_{i}_a(x) - f_{i}_b(x)


def f_{i}_d(x):
    return x * {i} if x > 0 else -x


def f_{i}_e(x):
    return [f_{i}_d(j) for j in range(x % 5 + 1)]
'''

TEST_TEMPLATE = '''from pkg import mod_{i:03d} as m
from pkg import mod_{dep:03d} as dm


def test_a_{i}():
    assert m.f_{i}_a(1) == 1 + {i}


def test_b_{i}():
    assert m.f_{i}_b(1) == dm.f_{dep}_a(1) * 2


def test_c_{i}():
    assert m.f_{i}_c(0) == {i} - dm.f_{dep}_a(0) * 2


def test_d_{i}():
    assert m.f_{i}_d(2) == 2 * {i}


def test_e_{i}():
    assert len(m.f_{i}_e(2)) == 3


def test_a_neg_{i}():
    assert m.f_{i}_a(-1) == -1 + {i}


def test_d_neg_{i}():
    assert m.f_{i}_d(-2) == 2


def test_e_zero_{i}():
    assert m.f_{i}_e(0) == [0]
'''


def sh(*args: str, cwd: Path = REPO) -> str:
    out = subprocess.run(args, cwd=cwd, capture_output=True, text=True, check=True)
    return out.stdout.strip()


def build_repo(modules: int, tests_per: int, commits: int) -> list[str]:
    REPO.mkdir(parents=True, exist_ok=True)
    (REPO / "pkg").mkdir(exist_ok=True)
    (REPO / "tests").mkdir(exist_ok=True)
    (REPO / "pkg" / "__init__.py").write_text("")
    (REPO / ".gitignore").write_text("__pycache__/\n.tbs/\n.pytest_cache/\n")
    for i in range(modules):
        # cap dependency chains: a 1000-deep import chain exceeds Python's
        # recursion limit; small cycles keep imports shallow at any scale
        dep = (i + 1) % min(modules, 50)
        (REPO / "pkg" / f"mod_{i:03d}.py").write_text(
            MODULE_TEMPLATE.format(i=i, dep=dep))
        (REPO / "tests" / f"test_mod_{i:03d}.py").write_text(
            TEST_TEMPLATE.format(i=i, dep=dep))

    if not (REPO / ".git").exists():
        sh("git", "init", "-q", "-b", "main")
    sh("git", "add", "-A")
    sh("git", "-c", "user.name=bench", "-c", "user.email=bench@tbs.local",
       "commit", "-qm", "baseline")

    heads = []
    for c in range(commits):
        i = c % modules
        path = REPO / "pkg" / f"mod_{i:03d}.py"
        # real semantic change (function body), not a comment — so selection
        # is genuinely exercised, not just the comment-only fast path
        path.write_text(path.read_text().replace(
            "return x + BASE", f"return x + BASE + {c}"))
        sh("git", "add", "-A")
        sh("git", "-c", "user.name=bench", "-c", "user.email=bench@tbs.local",
           "commit", "-qm", f"rev {c}")
        heads.append(sh("git", "rev-parse", "HEAD"))
    return heads


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--modules", type=int, default=100)
    ap.add_argument("--tests-per", type=int, default=8)
    ap.add_argument("--commits", type=int, default=100)
    ap.add_argument("--snapshots", type=int, default=4)
    args = ap.parse_args()

    print(f"building repo: {args.modules} modules, "
          f"{args.modules * args.tests_per} tests, {args.commits} commits")
    heads = build_repo(args.modules, args.tests_per, args.commits)
    store = SQLiteTraceStore(REPO / ".tbs" / "traces.db")

    # --- record snapshots spread across history ---
    snap_commits = [heads[0]]
    if args.snapshots > 1:
        step = max(1, len(heads) // (args.snapshots - 1))
        snap_commits = heads[::step]
    snap_commits = sorted(set(snap_commits + [heads[-1]]))
    record_times = []
    for c in snap_commits:
        sh("git", "checkout", "-q", c)
        for pyc in REPO.rglob("__pycache__"):
            subprocess.run(["rm", "-rf", str(pyc)], check=False)
        t0 = time.monotonic()
        rec = run_and_record(str(REPO), python=sys.executable)
        store.put_snapshot(rec)
        dt = time.monotonic() - t0
        record_times.append(dt)
        print(f"  recorded snapshot {c[:8]}: {dt:.1f}s, {len(rec.tests)} tests")
    sh("git", "checkout", "-q", "main")

    # --- selection benchmarks ---
    def bench(label: str, base: str, head: str, warm: bool = False) -> None:
        t0 = time.monotonic()
        diff = get_diff(str(REPO), base, head)
        sel = select(diff, store, repo=str(REPO), seed=42)
        dt = time.monotonic() - t0
        kind = "full run" if sel.full_run else f"{len(sel.tests)} tests"
        print(f"  {label:42} {dt * 1000:8.0f} ms   ({kind})")

    head = heads[-1]
    bench("single-module change (latest)", f"{head}~1", head)
    bench("single-module change (warm repeat)", f"{head}~1", head)
    bench("20-module change", f"{head}~20", head)
    bench("base 50 commits deep (snapshot walk)", f"{heads[-50]}", head)
    bench("base 95 commits deep (oldest snapshot)", f"{heads[4]}", head)

    db_size = (REPO / ".tbs" / "traces.db").stat().st_size / 1e6
    n_outcomes = store.con.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0]
    n_snaps = store.con.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
    print(f"store: {db_size:.1f} MB, {n_snaps} snapshots, {n_outcomes} outcome rows")
    store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
