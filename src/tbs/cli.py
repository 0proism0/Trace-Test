"""tbs — Trace-Based Test Selector CLI."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from tbs.diff.git_diff import get_diff
from tbs.recorder.runner import run_and_record
from tbs.select.engine import select as run_select
from tbs.store.db import SQLiteTraceStore


def _store(repo: str) -> SQLiteTraceStore:
    return SQLiteTraceStore(Path(repo).resolve() / ".tbs" / "traces.db")


def _cmd_diff(args: argparse.Namespace) -> int:
    result = get_diff(repo=args.repo, base=_base(args.range), head=_head(args.range))
    if args.json:
        payload = {
            "base": result.base,
            "head": result.head,
            "changes": [
                {"path": c.path, "kind": c.kind.value, "status": c.status,
                 "old_path": c.old_path, "lines": sorted(c.added_lines)}
                for c in result.changes
            ],
        }
        print(json.dumps(payload, indent=2))
    else:
        for c in result.changes:
            rename = f" (from {c.old_path})" if c.old_path else ""
            lines = f" lines {min(c.added_lines)}-{max(c.added_lines)}" if c.added_lines else ""
            print(f"[{c.kind.value:9}] {c.status} {c.path}{rename}{lines}")
    return 0


def _cmd_record(args: argparse.Namespace) -> int:
    print(f"recording traces in {args.repo} ...", file=sys.stderr)
    record = run_and_record(args.repo, python=sys.executable)
    store = _store(args.repo)
    store.put_snapshot(record)
    store.close()
    failed = [t for t in record.tests.values() if t.outcome != "passed"]
    print(f"recorded {len(record.tests)} tests at {record.commit[:8]} "
          f"({record.duration_ms_total} ms, {len(failed)} non-passing)", file=sys.stderr)
    return 0


def _resolve_selection(args: argparse.Namespace):
    diff = get_diff(repo=args.repo, base=_base(args.range), head=_head(args.range))
    store = _store(args.repo)
    sel = run_select(diff, store, repo=args.repo, canary_rate=args.canary_rate,
                     seed=args.seed)
    store.close()
    return diff, sel


def _cmd_select(args: argparse.Namespace) -> int:
    diff, sel = _resolve_selection(args)
    if args.json:
        print(json.dumps({
            "full_run": sel.full_run,
            "snapshot": sel.snapshot_commit,
            "tests": sel.tests,
            "canaries": sel.canaries,
            "notes": sel.notes,
        }, indent=2))
        return 0
    if sel.full_run:
        print("# FULL RUN", "; ".join(sel.notes), file=sys.stderr)
        if args.explain:
            return 0
        # emit nothing: caller should run bare pytest
        return 0
    for note in sel.notes:
        print(f"# {note}", file=sys.stderr)
    if args.explain:
        for t in sel.tests:
            print(f"{t}")
            for r in sel.reasons[t]:
                print(f"    <- {r}")
    else:
        for t in sel.tests:
            print(t)
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    diff, sel = _resolve_selection(args)
    repo = Path(args.repo).resolve()
    for note in sel.notes:
        print(f"# {note}", file=sys.stderr)

    cmd = [sys.executable, "-m", "pytest", f"--rootdir={repo}", "-q"]
    if sel.full_run:
        print("# full run (see notes above)", file=sys.stderr)
    else:
        if not sel.tests:
            print("# no tests selected — nothing to run", file=sys.stderr)
            return 0
        cmd += sel.tests
        print(f"# running {len(sel.tests)} selected tests "
              f"({len(sel.canaries)} canaries)", file=sys.stderr)
    proc = subprocess.run(cmd, cwd=repo)
    return proc.returncode


def _base(range_arg: str) -> str:
    return range_arg.split("..")[0]


def _head(range_arg: str) -> str:
    parts = range_arg.split("..")
    return parts[-1] if parts[-1] else "HEAD"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tbs", description="Trace-Based Test Selector")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--repo", default=".", help="path to git repo")

    p_diff = sub.add_parser("diff", help="show classified changed regions for BASE..HEAD")
    p_diff.add_argument("range", help="git range, e.g. main..feature")
    add_common(p_diff)
    p_diff.add_argument("--json", action="store_true")
    p_diff.set_defaults(func=_cmd_diff)

    p_rec = sub.add_parser("record", help="run full suite with per-test coverage, store traces")
    add_common(p_rec)
    p_rec.set_defaults(func=_cmd_record)

    p_sel = sub.add_parser("select", help="print tests affected by BASE..HEAD")
    p_sel.add_argument("range", help="git range, e.g. main..feature")
    add_common(p_sel)
    p_sel.add_argument("--explain", action="store_true", help="show per-test justification")
    p_sel.add_argument("--json", action="store_true")
    p_sel.add_argument("--canary-rate", type=float, default=0.05)
    p_sel.add_argument("--seed", type=int, default=None, help="canary sampling seed (determinism)")
    p_sel.set_defaults(func=_cmd_select)

    p_run = sub.add_parser("run", help="select + run affected tests")
    p_run.add_argument("range", help="git range, e.g. main..feature")
    add_common(p_run)
    p_run.add_argument("--canary-rate", type=float, default=0.05)
    p_run.add_argument("--seed", type=int, default=None)
    p_run.set_defaults(func=_cmd_run)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
