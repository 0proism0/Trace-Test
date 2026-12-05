"""Historical replay: re-run the CURRENT selection policy over every audited
commit and score it against the outcomes recorded at audit time.

This is the Phase-4 evaluation harness (PLAN §4.5 / §11.3): any policy change,
feature, or future ML model is evaluated here BEFORE touching real behavior —
counterfactual testing without re-running a single test.

Known limitation (documented in the plan): replay can only score tests whose
outcomes were recorded during the original audit (full suite => complete).
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field

from tbs.diff.git_diff import get_diff
from tbs.select.engine import select
from tbs.store.db import SQLiteTraceStore


@dataclass
class ReplayRow:
    range_desc: str
    commit: str
    selected: int
    failures: int
    missed: list[str] = field(default_factory=list)
    note: str = ""


@dataclass
class ReplayReport:
    rows: list[ReplayRow] = field(default_factory=list)
    total_selected: int = 0
    total_missed: int = 0
    errors: list[str] = field(default_factory=list)


def _latest_outcomes(store: SQLiteTraceStore, commit: str) -> dict[str, str]:
    rows = store.con.execute(
        "SELECT test_id, outcome FROM outcomes WHERE commit_hash = ? ORDER BY recorded_at",
        (commit,),
    ).fetchall()
    latest: dict[str, str] = {}
    for tid, outcome in rows:
        latest[tid] = outcome
    return latest


def replay(
    store: SQLiteTraceStore, repo: str, canary_rate: float = 0.0, seed: int = 42
) -> ReplayReport:
    """Replay every audited range with the current policy code."""
    report = ReplayReport()
    audits = store.con.execute(
        "SELECT commit_hash, range_desc FROM audit_log ORDER BY recorded_at"
    ).fetchall()
    flaky_set = {t for t, _, _ in store.flaky_tests()}

    for commit, range_desc in audits:
        try:
            base = range_desc.split("..")[0]
            head = range_desc.split("..")[-1] or "HEAD"
            diff = get_diff(repo, base, head)
            sel = select(diff, store, repo=repo, canary_rate=canary_rate, seed=seed)
            outcomes = _latest_outcomes(store, commit)
            baseline_failures = store.failing_tests_at(base, repo=repo)
            failures = {
                t
                for t, o in outcomes.items()
                if o in ("failed", "error") and t not in flaky_set and t not in baseline_failures
            }
            missed = sorted(failures - set(sel.tests)) if not sel.full_run else []
            report.rows.append(
                ReplayRow(
                    range_desc=range_desc,
                    commit=commit,
                    selected=len(sel.tests),
                    failures=len(failures),
                    missed=missed,
                    note="full-run fallback" if sel.full_run else "",
                )
            )
            report.total_selected += len(sel.tests)
            report.total_missed += len(missed)
        except subprocess.CalledProcessError as e:
            # a range may reference since-deleted branches
            report.errors.append(f"{range_desc}: {e}")
    return report


def format_report(report: ReplayReport) -> str:
    lines = [f"{'range':38} {'sel':>5} {'fail':>5} {'miss':>5}  note"]
    for r in report.rows:
        lines.append(
            f"{r.range_desc:38} {r.selected:>5} {r.failures:>5} {len(r.missed):>5}  {r.note}"
        )
        for m in r.missed:
            lines.append(f"    WOULD MISS: {m}")
    lines.append(
        f"TOTAL: {len(report.rows)} replayed, "
        f"{report.total_selected} selected, "
        f"{report.total_missed} would-miss"
    )
    for e in report.errors:
        lines.append(f"  (skipped: {e})")
    return "\n".join(lines)
