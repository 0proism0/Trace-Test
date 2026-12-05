#!/usr/bin/env python3
"""Mutation-based training data generator (Phase 4 bootstrap).

Creates N single-site mutations of the fixture project (each on its own
branch), runs the full suite on each, and records outcomes + audit rows into
the trace store. This produces REAL (change, test, failed?) labels for
training and evaluating the Phase 4 predictor — the same methodology as
mutation testing, repurposed for data generation.

Usage: python scripts/gen_mutation_data.py [--n 40] [--seed 7]
"""

from __future__ import annotations

import argparse
import random
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from tbs.diff.git_diff import get_diff                      # noqa: E402
from tbs.diff.symbols import symbol_table                   # noqa: E402
from tbs.recorder.runner import run_and_record              # noqa: E402
from tbs.select.engine import select                        # noqa: E402
from tbs.store.db import SQLiteTraceStore                   # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "demo_project"
SOURCE_FILES = ["app/cart.py", "app/auth.py", "app/inventory.py",
                "app/payments.py", "app/notifications.py", "app/db.py"]

# (pattern, replacement) line-level mutation operators
OPS = [
    ("==", "!="),
    ("!=", "=="),
    (">=", ">"),
    ("<=", "<"),
    (" True", " False"),
    (" False", " True"),
    ("+ 1", "+ 2"),
    ("and ", "or "),
]


def git(*args: str) -> None:
    subprocess.run(["git", "-C", str(FIXTURE), *args], check=True,
                   capture_output=True)


def mutate_source(src: str, rng: random.Random) -> tuple[str, str] | None:
    """Apply one random line mutation inside a random function body."""
    table = symbol_table(src)
    if not table:
        return None
    funcs = [s for q, s in table.items() if q != "<module>"]
    rng.shuffle(funcs)
    lines = src.splitlines(keepends=True)
    for func in funcs:
        candidates = []
        for i in range(func.start - 1, min(func.end, len(lines))):
            for pat, rep in OPS:
                if pat in lines[i] and not lines[i].lstrip().startswith("#"):
                    candidates.append((i, pat, rep))
        # also: numeric literal bump
        for i in range(func.start - 1, min(func.end, len(lines))):
            if re.search(r"\b\d+\b", lines[i]) and not lines[i].lstrip().startswith("#"):
                candidates.append((i, "NUM", "NUM"))
        if candidates:
            i, pat, rep = rng.choice(candidates)
            if pat == "NUM":
                new_line = re.sub(r"\b(\d+)\b",
                                  lambda m: str(int(m.group(1)) + 1),
                                  lines[i], count=1)
                desc = f"line {i + 1}: numeric literal +1"
            else:
                new_line = lines[i].replace(pat, rep, 1)
                desc = f"line {i + 1}: {pat!r} -> {rep!r}"
            lines[i] = new_line
            return "".join(lines), f"{func.qualname} {desc}"
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=40)
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()
    rng = random.Random(args.seed)

    git("checkout", "-q", "main")
    store = SQLiteTraceStore(FIXTURE / ".tbs" / "traces.db")

    # 评审 #4：先建立基线快照。没有它，选择器回退 full-run、审计没有
    # prediction_time 对照，build_dataset 得到空训练集（脚本却显示成功）。
    if store.nearest_snapshot(str(FIXTURE), "HEAD") is None:
        print("no baseline snapshot -> recording full suite first", flush=True)
        store.put_snapshot(run_and_record(str(FIXTURE), python=sys.executable))

    made = 0
    attempts = 0
    while made < args.n and attempts < args.n * 3:
        attempts += 1
        rel = rng.choice(SOURCE_FILES)
        src = (FIXTURE / rel).read_text()
        result = mutate_source(src, rng)
        if result is None:
            continue
        new_src, desc = result
        branch = f"mut-{args.seed}-{made:03d}"
        try:
            git("branch", "-qD", branch)
        except subprocess.CalledProcessError:
            pass
        git("checkout", "-q", "-b", branch, "main")
        (FIXTURE / rel).write_text(new_src)
        git("commit", "-qam", f"mutation: {rel}: {desc}")
        # clean bytecode: same-size edits within the same second are a
        # known stale-pyc hazard (phase 1 retro finding #4)
        for pyc in FIXTURE.rglob("__pycache__"):
            subprocess.run(["rm", "-rf", str(pyc)], check=False)


        prediction_time = time.time()

        base_commit = subprocess.check_output(
            ["git", "-C", str(FIXTURE), "rev-parse", "main"],
            text=True,
        ).strip()

        head_commit = subprocess.check_output(
            ["git", "-C", str(FIXTURE), "rev-parse", "HEAD"],
            text=True,
        ).strip()

        diff = get_diff(str(FIXTURE), base_commit, head_commit)

        sel = select(
            diff, store, repo=str(FIXTURE),
            canary_rate=0.0, seed=42
        )

        baseline = store.failing_tests_at(
            base_commit, repo=str(FIXTURE), as_of=prediction_time
        )

        flaky = {
            t for t, _, _ in
            store.flaky_tests(as_of=prediction_time)
        }

        record = run_and_record(
            str(FIXTURE), python=sys.executable
        )

        store.put_outcomes(record.commit, {
            t.test_id: (t.outcome, t.duration_ms)
            for t in record.tests.values()
        })

        failures = {
            t.test_id for t in record.tests.values()
            if t.outcome in ("failed", "error")
        }

        missed = (
            sorted(failures - set(sel.tests) - baseline - flaky)
            if not sel.full_run else []
        )

        store.put_audit(
            record.commit,
            f"{base_commit}..{head_commit}",
            sel.full_run,
            len(record.tests) if sel.full_run else len(sel.tests),
            len(failures),
            missed,
            prediction_time=prediction_time,
        )
        n_fail = len(failures - baseline - flaky)
        print(f"[{made + 1}/{args.n}] {branch}: {rel}: {desc} "
              f"-> {n_fail} failing, {len(sel.tests)} selected, "
              f"{len(missed)} missed", flush=True)
        made += 1

    git("checkout", "-q", "main")
    store.close()
    print(f"generated {made} mutation branches with recorded outcomes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
