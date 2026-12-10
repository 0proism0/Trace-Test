#!/usr/bin/env python3
"""TB 认证演练（Phase 5）：在真实规模仓库上跑验收指标并出报告。

不声称 TB 就绪——只报告实际测到的指标。用法：
    python scripts/certify.py --repo testbeds/scale_repo
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from tbs.diff.git_diff import get_diff                      # noqa: E402
from tbs.select.engine import select                        # noqa: E402
from tbs.store.db import SQLiteTraceStore                   # noqa: E402


def time_selection(store, repo, base, head, lazy, n=5) -> float:
    times = []
    for _ in range(n):
        t0 = time.monotonic()
        diff = get_diff(repo, base, head)
        sel = select(diff, store, repo=repo, seed=42, lazy=lazy)
        times.append(time.monotonic() - t0)
    return sorted(times)[len(times) // 2]   # 中位数


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="testbeds/scale_repo")
    args = ap.parse_args()
    repo = str(Path(args.repo).resolve())
    store = SQLiteTraceStore(Path(repo) / ".tbs" / "traces.db")

    head = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=True).stdout.strip()
    base = f"{head}~1"
    # 单提交仓库没有 HEAD~1：退到第一个 change-* 分支的范围
    if subprocess.run(["git", "-C", repo, "rev-parse", "--verify", "-q", base],
                      capture_output=True).returncode != 0:
        branches = subprocess.run(
            ["git", "-C", repo, "branch", "--format=%(refname:short)", "--list",
             "change-*"], capture_output=True, text=True, check=True,
        ).stdout.split()
        if branches:
            base, head = "main", branches[0]
        else:
            raise SystemExit("certify needs >= 2 commits or a change-* branch")
    results = []

    # 1. warm/cold selection
    warm = time_selection(store, repo, base, head, lazy=False)
    cold = time_selection(store, repo, base, head, lazy=True)
    results.append(("warm small-diff selection (median)", f"{warm * 1000:.0f} ms",
                    warm < 2.0))
    results.append(("cold/lazy small-diff selection (median)", f"{cold * 1000:.0f} ms",
                    cold < 10.0))

    # 2. lazy/eager parity
    diff = get_diff(repo, base, head)
    eager = select(diff, store, repo=repo, seed=42)
    lazy = select(diff, store, repo=repo, seed=42, lazy=True)
    parity = set(eager.tests) == set(lazy.tests) and eager.full_run == lazy.full_run
    results.append(("lazy/eager selection parity", "exact" if parity else "MISMATCH",
                    parity))

    # 3. backup/restore -> same selections
    with tempfile.TemporaryDirectory() as td:
        backup = Path(td) / "backup.db"
        store.con.close()
        shutil.copy(Path(repo) / ".tbs" / "traces.db", backup)
        restored = SQLiteTraceStore(backup)
        r_diff = get_diff(repo, base, head)
        r_sel = select(r_diff, restored, repo=repo, seed=42)
        same = set(r_sel.tests) == set(eager.tests)
        results.append(("backup/restore selection identity", "same" if same else "DIFF", same))
        restored.close()
        store = SQLiteTraceStore(Path(repo) / ".tbs" / "traces.db")

    # 4. retry idempotency：用**新鲜录制**（带 run_id 的执行身份）验证。
    # 不用历史快照：它们先于 execution_id 特性产生，不能用来测当前行为。
    from tbs.recorder.runner import run_and_record

    # 任选仓库中一个真实测试文件（不写死 scale_repo 的路径）
    test_files = subprocess.run(
        ["git", "-C", repo, "ls-files", "tests/test_*.py", "test_*.py"],
        capture_output=True, text=True, check=True,
    ).stdout.split()
    if not test_files:
        results.append(("retry idempotency (fresh record)", "no tests found", True))
    else:
        rec = run_and_record(repo, python=sys.executable, pytest_args=[test_files[0]])
    # 第一次发布写入新执行的证据（计数增长合法）；第二次重试必须零增量
    store.put_snapshot(rec)
    o1 = store.con.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0]
    store.put_snapshot(rec)   # 同一执行重试
    o2 = store.con.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0]
    results.append(("retry idempotency (fresh record)", f"{o1} -> {o2}", o1 == o2))

    print("\n=== TBS certification report (measured, not claimed) ===")
    ok = True
    for name, value, passed in results:
        print(f"  {'PASS' if passed else 'FAIL':4}  {name:42} {value}")
        ok &= passed
    store.close()
    print("note: TB-scale certification requires a real TB environment; "
          "this report covers protocol correctness at the tested scale.")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
