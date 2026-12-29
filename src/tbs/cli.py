"""tbs — Trace-Based Test Selector CLI."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from tbs.diff.git_diff import capture_worktree_patch, get_diff
from tbs.predict.features import FeatureExtractor
from tbs.predict.model import LogisticModel  # noqa: F401 (re-export for scripts)
from tbs.predict.replay import format_report, replay
from tbs.predict.train import load_model, train
from tbs.recorder.delta import record as record_delta
from tbs.recorder.runner import PytestRunError, run_and_record, run_and_record_result
from tbs.report.stats import (
    fisher_exact_greater,
    format_risk,
    holm_reject,
    unseen_probability_bound,
)
from tbs.select.engine import full_run_selection
from tbs.select.engine import select as run_select
from tbs.store.db import SQLiteTraceStore


def _store(repo: str):
    """Return SQLite; the experimental PostgreSQL prototype is not CLI-compatible."""
    import os

    dsn = os.environ.get("TBS_PG_DSN")
    if dsn:
        raise RuntimeError(
            "PostgreSQL is an experimental store prototype and is not CLI-compatible; "
            "unset TBS_PG_DSN to use SQLite"
        )
    return SQLiteTraceStore(Path(repo).resolve() / ".tbs" / "traces.db")


def _cmd_diff(args: argparse.Namespace) -> int:
    result = get_diff(repo=args.repo, base=_base(args.range), head=_head(args.range))
    if args.json:
        payload = {
            "base": result.base,
            "head": result.head,
            "changes": [
                {
                    "path": c.path,
                    "kind": c.kind.value,
                    "status": c.status,
                    "old_path": c.old_path,
                    "lines": sorted(c.added_lines),
                }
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


def _require_clean_worktree(repo: str) -> None:
    """Reject traces whose source tree differs from the commit they claim."""
    proc = subprocess.run(
        ["git", "-C", repo, "status", "--porcelain=v1", "--untracked-files=normal"],
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or f"git status exited {proc.returncode}"
        raise RuntimeError(f"cannot verify worktree cleanliness before recording: {detail}")
    changes = [line for line in proc.stdout.splitlines() if line.strip()]
    if changes:
        preview = "\n".join(f"  {line}" for line in changes[:10])
        remainder = f"\n  ... and {len(changes) - 10} more" if len(changes) > 10 else ""
        raise RuntimeError(
            "recording requires a clean worktree; refusing to publish traces for "
            "dirty tracked or non-ignored untracked files. Commit, stash, remove, "
            f"or ignore these changes first:\n{preview}{remainder}"
        )


def _cmd_record(args: argparse.Namespace) -> int:
    # This guard belongs at the command/publication boundary, not in the store:
    # synthetic records and direct store tests intentionally remain usable.
    # It also runs before delta's early-noop and before opening/creating a store.
    _require_clean_worktree(args.repo)
    store = _store(args.repo)
    shard = None
    if args.shard:
        k, _, n = args.shard.partition("/")
        shard = (int(k), int(n))
    if getattr(args, "stream", False):
        # P2.1：流式摄入（不构造完整 TraceRecord；记录从 blob 重建）
        from tbs.recorder.runner import run_and_stream

        commit, n = run_and_stream(
            args.repo,
            store,
            python=args.python or sys.executable,
            pytest_args=_pytest_args(args),
        )
        print(f"stream: ingested {n} tests at {commit[:8]} (bounded chunks)", file=sys.stderr)
        store.close()
        return 0
    if args.delta or shard:
        stats = record_delta(
            args.repo, store, python=args.python or sys.executable, delta=args.delta, shard=shard
        )
        print(
            f"{stats.mode}: {stats.rerecorded} re-recorded, "
            f"{stats.total} total at {stats.commit[:8]} "
            f"({stats.duration_ms} ms)",
            file=sys.stderr,
        )
        store.close()
        return 0
    for i in range(args.repeat):
        print(f"recording traces in {args.repo} (run {i + 1}/{args.repeat}) ...", file=sys.stderr)
        record = run_and_record(
            args.repo, python=args.python or sys.executable, pytest_args=_pytest_args(args)
        )
        store.put_snapshot(record)  # repeated runs merge by union (Phase 3)
    store.close()
    failed = [t for t in record.tests.values() if t.outcome != "passed"]
    print(
        f"recorded {len(record.tests)} tests at {record.commit[:8]} "
        f"({record.duration_ms_total} ms last run, {len(failed)} non-passing)",
        file=sys.stderr,
    )
    return 0


def _cmd_audit(args: argparse.Namespace) -> int:
    """Run the FULL suite, compare against what the selector would have picked,
    and record any false skips. This is the instrument that measures safety."""
    # 评审 #2：截点必须是“本次审计开始之前”，否则 put_outcomes 先于
    # put_audit 写入，当前结果就满足 recorded_at < audited_at，特征里仍然
    # 包含被预测运行自身的结果（直接泄漏）。
    audit_started_at = time.time()
    diff, sel = _resolve_selection(args)
    repo = Path(args.repo).resolve()
    record = run_and_record(
        str(repo), python=args.python or sys.executable, pytest_args=_pytest_args(args)
    )
    failures = {t.test_id for t in record.tests.values() if t.outcome in ("failed", "error")}

    store = _store(args.repo)
    # 不可变审计身份：先建审计行（含不可变 base/head 与工作区 patch），
    # 当前运行结果通过 audit_id 归属，不靠时间戳推断。
    base_resolved = (
        subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", diff.base],
            check=False,
            capture_output=True,
            text=True,
        ).stdout.strip()
        or diff.base
    )
    worktree_patch = None
    if diff.head == "WORKTREE":
        worktree_patch = capture_worktree_patch(str(repo), base_resolved)
    audit_id = store.create_audit(
        record.commit,
        args.range,
        base_resolved,
        record.commit,
        audit_started_at,
        worktree_patch=worktree_patch,
    )
    # 先写入当前结果，再做 Fisher 的 head_counts 查询（评审 #3：此前在写入
    # 前查询，新 HEAD 上 hf 恒为 0，检验被跳过）。
    store.put_outcomes(
        record.commit,
        {t.test_id: (t.outcome, t.duration_ms) for t in record.tests.values()},
        audit_id=audit_id,
    )
    store.log_canaries(diff.head, [t for t in sel.canaries if t in record.tests])
    # DeFlaker rule: a failure of a QUARANTINED-FLAKY test that was not
    # trace-relevant to this change is label noise, not a missed regression —
    # no selector could 'catch' a random failure. Tracked separately.
    # 评审 #3：flaky/pre-existing 判定必须使用审计开始之前的历史，
    # 否则当前失败可以把自己标记为 flaky 或既有失败，从而被错误排除。
    flaky_set = {tid for tid, _, _ in store.flaky_tests(as_of=audit_started_at)}
    # Pre-existing failures: tests already failing at the BASE commit are not
    # regressions introduced by this change (real projects always have some).
    baseline_failures = store.failing_tests_at(diff.base, repo=str(repo), as_of=audit_started_at)
    raw_missed = sorted(failures - set(sel.tests)) if not sel.full_run else []
    missed = [m for m in raw_missed if m not in flaky_set and m not in baseline_failures]
    flaky_missed = [m for m in raw_missed if m in flaky_set]

    # 评审 #6：flaky 测试也可能发生真回归。不能一概视为噪声——比较修改
    # 前后的失败比例，用 Fisher 精确检验判断是否显著升高。证据不足
    # （例如修改后只运行一次）时保持“未证实”分类，但不计为确定的噪声。
    # 评审 #3（工作区 Fisher）：base 与 head 常为同一 commit，必须用时间
    # 区分——base = 本次运行之前的该 commit 历史；head = 仅本次运行结果。
    # 否则两组失败率永远相同，永远检不出工作区 flaky 回归。
    base_counts = (
        store.outcome_counts_at(sel.snapshot_commit, as_of=audit_started_at)
        if sel.snapshot_commit
        else {}
    )
    head_counts: dict[str, tuple[int, int]] = {}
    for t in record.tests.values():  # head 只取当前运行（已在 DB 中，不重复累加）
        head_counts[t.test_id] = (1, 0) if t.outcome in ("failed", "error") else (0, 1)
    # Holm 多重校正：同时检验多个 flaky 测试时控制族错误率。
    candidates = []
    for m in list(flaky_missed):
        bf, bp = base_counts.get(m, (0, 0))
        hf, hp = head_counts.get(m, (0, 0))
        if hf == 0:
            continue
        p = fisher_exact_greater(hf, hp, bf, bp)
        base_rate = bf / (bf + bp) if (bf + bp) else 0.0
        head_rate = hf / (hf + hp)
        candidates.append((m, p, base_rate, head_rate))
    significant = holm_reject([c[1] for c in candidates], alpha=0.05)
    for (m, p, base_rate, head_rate), sig in zip(candidates, significant):
        if sig and head_rate > base_rate:
            flaky_missed.remove(m)
            missed.append(m)
            print(
                f"  flaky test significantly worse after change "
                f"(Fisher p={p:.4g}, Holm-adjusted, {base_rate:.0%} -> {head_rate:.0%})",
                file=sys.stderr,
            )
    pre_existing = [m for m in raw_missed if m not in flaky_set and m in baseline_failures]

    store.finalize_audit(
        audit_id, sel.full_run, len(sel.tests), len(failures), missed, flaky_missed
    )
    n_audits, n_with_miss, total_missed = store.audit_summary()
    store.close()

    print(
        f"audit {args.range}: {len(failures)} failure(s), "
        f"selector picked {len(sel.tests)} test(s), "
        f"{'FULL RUN (safe)' if sel.full_run else f'{len(missed)} MISSED'}",
        file=sys.stderr,
    )
    for m in missed:
        print(f"  FALSE SKIP: {m}", file=sys.stderr)
    for m in flaky_missed:
        print(f"  flaky-fail (excluded): {m}", file=sys.stderr)
    for m in pre_existing:
        print(f"  pre-existing failure (excluded): {m}", file=sys.stderr)
    print(format_risk(n_audits, n_with_miss, total_missed), file=sys.stderr)
    return 1 if missed else 0


def _cmd_prune(args: argparse.Namespace) -> int:
    store = _store(args.repo)
    deleted = store.prune_snapshots(keep=args.keep)
    store.close()
    print(f"pruned {deleted} old snapshot(s); kept newest {args.keep} (outcomes preserved)")
    return 0


def _cmd_stats(args: argparse.Namespace) -> int:
    store = _store(args.repo)
    out = []

    if args.risk or not any([args.risk, args.flaky, args.volatility]):
        n, nm, m = store.audit_summary()
        out.append(format_risk(n, nm, m))

    if args.flaky or not any([args.risk, args.flaky, args.volatility]):
        flaky = store.flaky_tests()
        if flaky:
            out.append(f"flaky tests ({len(flaky)}) — pass AND fail at the same commit:")
            for tid, p, f in flaky:
                out.append(f"  {tid}  ({p} pass / {f} fail)  [QUARANTINED]")
        else:
            out.append("flaky tests: none detected (need >= 2 runs per commit)")

    if args.volatility or not any([args.risk, args.flaky, args.volatility]):
        head = subprocess.run(
            ["git", "-C", args.repo, "rev-parse", "HEAD"],
            check=False,
            capture_output=True,
            text=True,
        ).stdout.strip()
        snap = store.nearest_snapshot(args.repo, head)
        if snap:
            vol = store.volatility(snap.commit)
            multi = [(t, r, j) for t, r, j in vol if r > 1]
            if multi:
                unstable = [(t, r, j) for t, r, j in multi if j < 0.9]
                out.append(
                    f"trace stability at {snap.commit[:8]}: "
                    f"{len(multi)} test(s) with >1 run, "
                    f"{len(unstable)} volatile (Jaccard < 0.9):"
                )
                for tid, r, j in unstable[:20]:
                    out.append(f"  {tid}  runs={r} jaccard={j:.3f}")
                # 评审 #2：轨迹相同 ≠ 依赖找全。1% 的依赖 10 次不出现的
                # 概率约 90%；未观测概率上界随运行次数下降（约 3/n）。
                out.append("  note: Jaccard=1 does NOT prove complete dependencies.")
                for tid, runs, jaccard in vol:
                    bound = unseen_probability_bound(runs)
                    out.append(
                        f"  {tid}: runs={runs}, "
                        f"Jaccard={jaccard:.3f}, "
                        f"fixed unseen dependency upper bound="
                        f"{bound:.2%} (95% one-sided, assuming IID runs)"
                    )
            else:
                out.append("trace stability: only single-run data (use `tbs record --repeat 5`)")
    store.close()
    print("\n".join(out))
    return 0


def _resolve_selection(args: argparse.Namespace):
    """Resolve a selection without recording speculative execution evidence."""
    diff = get_diff(repo=args.repo, base=_base(args.range), head=_head(args.range))
    store = _store(args.repo)
    try:
        sel = run_select(
            diff,
            store,
            repo=args.repo,
            canary_rate=args.canary_rate,
            seed=args.seed,
            rotate_canaries=getattr(args, "rotate_canaries", False),
            recent_canaries=store.recent_canaries(),  # 久未抽查优先（评审 #4）
            lazy=getattr(args, "lazy", False),  # CLI --lazy 转发（评审 #3）
            python=getattr(args, "python", None),
        )
    finally:
        store.close()
    return diff, sel


def _resolve_selection_fail_open(args: argparse.Namespace):
    """Selection failures affect execution commands by running more tests."""
    try:
        return _resolve_selection(args)
    except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        note = f"selection failed ({type(exc).__name__}: {exc}) -> full run"
        print(f"# WARNING: {note}", file=sys.stderr)
        return None, full_run_selection(note)


def _persist_run_evidence(repo: str, diff, selection, record) -> None:
    """Persist outcomes/canaries only after execution; never publish a snapshot."""
    try:
        store = _store(repo)
        try:
            store.put_outcomes(
                record.commit,
                {t.test_id: (t.outcome, t.duration_ms) for t in record.tests.values()},
            )
            executed_canaries = [t for t in selection.canaries if t in record.tests]
            canary_commit = diff.head if diff is not None else record.commit
            store.log_canaries(canary_commit, executed_canaries)
        finally:
            store.close()
    except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        # Post-execution evidence must not re-run tests or mask pytest's status.
        print(f"# WARNING: could not persist run evidence: {exc}", file=sys.stderr)


def _cmd_select(args: argparse.Namespace) -> int:
    if os.environ.get("TBS_DISABLE") == "1":
        note = "TBS_DISABLE=1 -> full run"
        if args.json:
            print(
                json.dumps(
                    {
                        "full_run": True,
                        "snapshot": None,
                        "tests": [],
                        "canaries": [],
                        "notes": [note],
                    },
                    indent=2,
                )
            )
        else:
            print(f"# FULL RUN {note}", file=sys.stderr)
        return 0

    _diff, sel = _resolve_selection_fail_open(args)
    if args.json:
        print(
            json.dumps(
                {
                    "full_run": sel.full_run,
                    "snapshot": sel.snapshot_commit,
                    "tests": sel.tests,
                    "canaries": sel.canaries,
                    "notes": sel.notes,
                },
                indent=2,
            )
        )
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
    repo = Path(args.repo).resolve()
    if os.environ.get("TBS_DISABLE") == "1":
        print("# TBS_DISABLE=1 -> full run", file=sys.stderr)
        proc = subprocess.run(
            [args.python or sys.executable, "-m", "pytest"], cwd=repo, check=False
        )
        return proc.returncode

    diff, sel = _resolve_selection_fail_open(args)
    for note in sel.notes:
        print(f"# {note}", file=sys.stderr)

    full_run = sel.full_run or not sel.tests
    if full_run:
        print("# full run (see notes above)", file=sys.stderr)
    else:
        print(
            f"# running {len(sel.tests)} selected tests ({len(sel.canaries)} canaries)",
            file=sys.stderr,
        )
    try:
        result = run_and_record_result(
            str(repo),
            python=args.python or sys.executable,
            pytest_args=None if full_run else sel.tests,
            expected_test_ids=None if full_run else sel.tests,
            echo=True,
        )
    except PytestRunError as exc:
        return exc.returncode
    _persist_run_evidence(str(repo), diff, sel, result.record)
    return result.returncode


def _cmd_train(args: argparse.Namespace) -> int:
    store = _store(args.repo)
    model_path = Path(args.repo).resolve() / ".tbs" / "model.json"
    print(train(store, str(Path(args.repo).resolve()), model_path))
    store.close()
    return 0


def _cmd_predict(args: argparse.Namespace) -> int:
    """SHADOW MODE (PLAN §4.7): the model ranks tests by failure probability
    but the deterministic selector still decides what runs."""
    repo = str(Path(args.repo).resolve())
    model = load_model(Path(repo) / ".tbs" / "model.json")
    if model is None:
        print("no model — run `tbs train` first", file=sys.stderr)
        return 1
    diff = get_diff(repo=repo, base=_base(args.range), head=_head(args.range))
    store = _store(args.repo)
    sel = run_select(diff, store, repo=repo, canary_rate=0.0, seed=args.seed)
    extractor = FeatureExtractor(store, repo, diff)
    store.close()
    if extractor.snapshot is None:
        print("no snapshot -> full run", file=sys.stderr)
        return 0
    scored = sorted(
        ((model.predict_proba(extractor.features_for(t)), t) for t in extractor.all_test_ids()),
        reverse=True,
    )
    det = set(sel.tests)
    print(f"{'P(fail)':>8}  {'det-sel':>7}  test")
    for p, t in scored[: args.top]:
        print(f"{p:>8.4f}  {'YES' if t in det else '-':>7}  {t}")
    print(
        f"\nshadow mode: {len(det)} deterministically selected; "
        f"model ranks but does not decide (PLAN §4.7)",
        file=sys.stderr,
    )
    return 0


def _cmd_replay(args: argparse.Namespace) -> int:
    store = _store(args.repo)
    report = replay(store, repo=str(Path(args.repo).resolve()), seed=args.seed)
    store.close()
    print(format_report(report))
    return 1 if report.total_missed else 0


def _pytest_args(args: argparse.Namespace) -> list[str] | None:
    import shlex

    raw = getattr(args, "pytest_args", None)
    return shlex.split(raw) if raw else None


def _base(range_arg: str) -> str:
    return range_arg.split("..")[0]


def _head(range_arg: str) -> str:
    """No '..' at all => working tree (uncommitted changes). 'main..' => HEAD."""
    if ".." not in range_arg:
        return "WORKTREE"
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
    p_rec.add_argument(
        "--repeat",
        type=int,
        default=1,
        help="record N times; traces merge by union, stability tracked",
    )
    p_rec.add_argument(
        "--python", default=None, help="python interpreter for the target repo's venv"
    )
    p_rec.add_argument(
        "--pytest-args",
        default=None,
        help="extra pytest args, e.g. '--pytest-args=\"-n 4\"' for xdist",
    )
    p_rec.add_argument(
        "--delta",
        action="store_true",
        help="incremental: re-record only tests affected since "
        "the last snapshot (nightly full record still required)",
    )
    p_rec.add_argument(
        "--shard",
        default=None,
        metavar="K/N",
        help="record only shard K of N (union-merged across runs)",
    )
    p_rec.add_argument(
        "--stream",
        action="store_true",
        help="streaming ingestion: bounded chunks, snapshot rebuilt from blobs",
    )
    p_rec.set_defaults(func=_cmd_record)

    p_audit = sub.add_parser("audit", help="full run vs selection: measure false skips")
    p_audit.add_argument("range", help="git range, e.g. main..feature")
    add_common(p_audit)
    p_audit.add_argument("--canary-rate", type=float, default=0.05)
    p_audit.add_argument("--seed", type=int, default=None)
    p_audit.add_argument(
        "--python", default=None, help="python interpreter for the target repo's venv"
    )
    p_audit.add_argument(
        "--pytest-args", default=None, help="extra pytest args, e.g. '-n 4' for xdist"
    )
    p_audit.set_defaults(func=_cmd_audit)

    p_train = sub.add_parser("train", help="train failure predictor on audit history")
    add_common(p_train)
    p_train.set_defaults(func=_cmd_train)

    p_pred = sub.add_parser("predict", help="shadow-mode ML ranking for BASE..HEAD")
    p_pred.add_argument(
        "range",
        nargs="?",
        default="HEAD",
        help="git range, e.g. main..feature, or 'main' for worktree",
    )
    add_common(p_pred)
    p_pred.add_argument("--top", type=int, default=15)
    p_pred.add_argument("--seed", type=int, default=42)
    p_pred.set_defaults(func=_cmd_predict)

    p_replay = sub.add_parser(
        "replay", help="deterministic rule-policy replay over audited history"
    )
    add_common(p_replay)
    p_replay.add_argument("--seed", type=int, default=42)
    p_replay.set_defaults(func=_cmd_replay)

    p_prune = sub.add_parser("prune", help="delete old trace snapshots (keep newest N)")
    add_common(p_prune)
    p_prune.add_argument("--keep", type=int, default=10)
    p_prune.set_defaults(func=_cmd_prune)

    p_stats = sub.add_parser("stats", help="risk bound, flaky tests, trace stability")
    add_common(p_stats)
    p_stats.add_argument("--risk", action="store_true")
    p_stats.add_argument("--flaky", action="store_true")
    p_stats.add_argument("--volatility", action="store_true")
    p_stats.set_defaults(func=_cmd_stats)

    p_sel = sub.add_parser(
        "select",
        help="print tests affected by BASE..HEAD "
        "(or just BASE for uncommitted changes; default HEAD)",
    )
    p_sel.add_argument(
        "range",
        nargs="?",
        default="HEAD",
        help="git range, e.g. main..feature, or 'main' for worktree",
    )
    add_common(p_sel)
    p_sel.add_argument("--explain", action="store_true", help="show per-test justification")
    p_sel.add_argument("--json", action="store_true")
    p_sel.add_argument("--canary-rate", type=float, default=0.05)
    p_sel.add_argument("--seed", type=int, default=None, help="canary sampling seed (determinism)")
    p_sel.add_argument(
        "--python", default=None, help="python interpreter for the target repo's venv"
    )
    p_sel.add_argument(
        "--rotate-canaries",
        action="store_true",
        help="rotate canary seed daily: new exploration samples over time",
    )
    p_sel.add_argument(
        "--lazy",
        action="store_true",
        help="prototype: select via persistent SQL indexes without loading the full snapshot JSON",
    )
    p_sel.set_defaults(func=_cmd_select)

    p_run = sub.add_parser("run", help="select + run affected tests")
    p_run.add_argument(
        "range",
        nargs="?",
        default="HEAD",
        help="git range, e.g. main..feature, or 'main' for worktree",
    )
    add_common(p_run)
    p_run.add_argument("--canary-rate", type=float, default=0.05)
    p_run.add_argument("--seed", type=int, default=None)
    p_run.add_argument(
        "--python", default=None, help="python interpreter for the target repo's venv"
    )
    p_run.add_argument(
        "--lazy", action="store_true", help="prototype: lazy selection via persistent SQL indexes"
    )
    p_run.add_argument(
        "--rotate-canaries",
        action="store_true",
        help="rotate canary seed daily: new exploration samples over time",
    )
    p_run.set_defaults(func=_cmd_run)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
