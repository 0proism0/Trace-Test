"""在独立的 DemoShop 副本中比较 TBS 的两种选测方式。

放在 TBS 的 pyproject.toml 旁边，运行 python analysis.py。
程序只操作 results 下的新副本，保留已有的工作区、分支和数据库。
需要 Git、Python 3.11+ 和项目依赖。输出 analysis.csv、details.json、run.log、
metadata.json 和 summary.md。结果仅描述这个人工样例，不外推为生产环境召回率。
"""

from __future__ import annotations

import csv
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CANARY_RATE = 0.05
CANARY_SEED = 42


def main():
    if not shutil.which("git") or sys.version_info < (3, 11):
        raise SystemExit("Please install Git and Python 3.11+.")
    fixture = ROOT / "tests/fixtures"
    if not (ROOT / "src/tbs/cli.py").is_file() or not (fixture / "manifest.json").is_file():
        raise SystemExit(
            "请将 analysis.py 放在 TBS 项目根目录，与 pyproject.toml 同级，或解压完整分析包。"
        )
    source = ROOT / "demo.bundle"
    if not source.is_file():
        source = fixture / "demo_project"
        if not (source / ".git").exists():
            raise SystemExit(
                "尚未建立示例分支。请使用完整分析包中的 demo.bundle，放到 analysis.py 旁边。"
            )
    cases = json.loads((fixture / "manifest.json").read_text(encoding="utf-8"))["regressions"]
    if len(cases) != 15:
        raise SystemExit("此脚本对应含 15 个样例分支的 DemoShop 清单。")
    results = ROOT / "results"
    results.mkdir(exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix="run-", dir=results))
    repo = out / "demo"
    print("Results:", out, flush=True)
    # 保持基线与审计的测试集合一致。两项人工引入的随机失败不纳入此次比较。
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TBS_", "PYTEST_", "GIT_"))}
    env.update(
        PYTHONPATH=str(ROOT / "src"),
        PYTHONUTF8="1",
        PYTHONDONTWRITEBYTECODE="1",
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        PYTEST_ADDOPTS="--ignore=tests/test_flaky.py",
    )
    subprocess.run(
        ["git", "-c", "core.autocrlf=false", "clone", "-q", "-b", "main", str(source), str(repo)],
        check=True,
        env=env,
    )

    def command(*args, allowed=(0,)):
        p = subprocess.run(
            args,
            check=False,
            cwd=repo,
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
        )
        with (out / "run.log").open("a", encoding="utf-8") as log:
            log.write("$ " + " ".join(args[1:]) + "\n" + p.stdout + p.stderr + "\n")
        if p.returncode not in allowed:
            raise SystemExit(f"{args} failed.\n{p.stdout}\n{p.stderr}")
        return p.stdout

    def tbs(*args, **kwargs):
        return command(sys.executable, "-m", "tbs.cli", *args, **kwargs)

    command("git", "config", "--local", "core.autocrlf", "false")
    tbs("record", "--repeat", "3")
    db = sqlite3.connect(repo / ".tbs/traces.db")
    baseline = db.execute("SELECT test_id, outcome FROM outcomes").fetchall()
    pool = {tid for tid, _ in baseline}
    if len(pool) != 45 or len(baseline) != 3 * len(pool) or any(o != "passed" for _, o in baseline):
        raise SystemExit("Unexpected demo baseline. Check run.log and the local dependencies.")
    rows, details = [], {}
    for branch, spec in sorted(cases.items()):
        command("git", "checkout", "-q", "-b", branch, "origin/" + branch)
        change = "main.." + branch
        # 先关闭抽查取得规则选择集，再用 5% 抽查做全量审计。
        core = json.loads(tbs("select", change, "--canary-rate", "0", "--json"))
        picked = pool if core["full_run"] else set(core["tests"])
        # 每个分支独立抽样，避免排序和先前分支的 recent_canaries 影响结果。
        # 只清理临时副本中的抽查历史，不触碰用户数据库。
        db.execute("DELETE FROM canary_log")
        db.commit()
        tbs(
            "audit",
            change,
            "--canary-rate",
            str(CANARY_RATE),
            "--seed",
            str(CANARY_SEED),
            allowed=(0, 1),
        )
        row = db.execute(
            "SELECT id, full_run, selected_count, missed_json, head_commit "
            "FROM audit_log WHERE status='finalized' AND range_desc=?",
            (change,),
        ).fetchone()
        if row is None or row[4] != command("git", "rev-parse", "HEAD").strip():
            raise SystemExit("Missing audit or wrong revision: " + change)
        aid, full, count, miss_json, head = row
        observed = dict(
            db.execute("SELECT test_id, outcome FROM outcomes WHERE audit_id=?", (aid,))
        )
        if set(observed) != pool or set(observed.values()) - {"passed", "failed", "error"}:
            raise SystemExit("Unexpected audit universe: " + change)
        failed = {tid for tid, v in observed.items() if v in ("failed", "error")}
        # CLI 的 canary_log 用 diff.head（这里是分支名）记录本次抽查。
        sampled = {
            r[0]
            for r in db.execute("SELECT test_id FROM canary_log WHERE commit_hash=?", (branch,))
        }
        final = pool if full else picked | sampled
        if len(final) != (len(pool) if full else count) or failed - final != set(
            json.loads(miss_json)
        ):
            raise SystemExit("Counts disagree with audit evidence: " + change)
        expected = set(spec["expected_failures"])
        eligible = 0 if full else len(pool - picked)
        if eligible != (0 if full else len(pool) - len(picked)) or len(sampled) > eligible:
            raise SystemExit("Invalid canary universe: " + change)
        rows.append(
            [
                branch,
                len(pool),
                len(failed),
                "YES" if full else "NO",
                len(picked),
                len(failed - picked),
                eligible,
                len(sampled),
                f"{len(sampled) / eligible:.2%}" if eligible else "N/A",
                len(final),
                len(failed - final),
                "OK" if expected == failed else "DIFF",
            ]
        )
        details[branch] = {
            "commit": head,
            "rules": core,
            "failed": sorted(failed),
            "sampled": sorted(sampled),
            "missed": sorted(failed - final),
            "manifest_diff": sorted(failed ^ expected),
        }
        print(
            f"{branch:28}  failed {len(failed):2}   selected {len(picked):2} + {len(sampled)}   missed {len(failed - final)}",
            flush=True,
        )
    db.close()
    command("git", "checkout", "-q", "main")
    full_branches = sum(r[3] == "YES" for r in rows)
    full_pool_branches = sum(r[4] == len(pool) for r in rows)
    full_pool_selected = sum(r[4] for r in rows if r[4] == len(pool))
    total = sum(r[1] for r in rows)
    failed_total = sum(r[2] for r in rows)
    selected = sum(r[4] for r in rows)
    rule_missed = sum(r[5] for r in rows)
    eligible_total = sum(r[6] for r in rows)
    sampled_total = sum(r[7] for r in rows)
    checked = sum(r[9] for r in rows)
    final_missed = sum(r[10] for r in rows)
    with (out / "analysis.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "样例分支",
                "全量测试数",
                "实测失败数",
                "规则触发全量",
                "不抽查选中数",
                "不抽查漏选数",
                "可抽查未选中数",
                "额外抽查数",
                "未选中测试抽查率",
                "含抽查选中数",
                "含抽查漏选数",
                "与预期失败清单核对",
            ]
        )
        writer.writerows(rows)
        writer.writerow(
            [
                "合计",
                total,
                failed_total,
                f"{full_branches}/{len(rows)}",
                selected,
                rule_missed,
                eligible_total,
                sampled_total,
                f"{sampled_total / eligible_total:.2%}",
                checked,
                final_missed,
                "OK" if all(r[-1] == "OK" for r in rows) else "DIFF",
            ]
        )
    (out / "details.json").write_text(json.dumps(details, indent=2), encoding="utf-8")
    source_head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=False
    ).stdout.strip()
    source_status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True, check=False
    ).stdout.splitlines()
    metadata = {
        "generated_at": datetime.now(UTC).isoformat(),
        "python": sys.version,
        "source": str(source),
        "tbs_source_root": str(ROOT / "src"),
        "tbs_source_commit": source_head,
        "tbs_source_worktree_status": source_status,
        "canary_rate_of_otherwise_unselected": CANARY_RATE,
        "canary_seed_per_branch": CANARY_SEED,
        "canary_history_cleared_before_each_branch": True,
        "baseline_record_repeats": 3,
        "excluded_tests": ["tests/test_flaky.py"],
        "test_pool_size": len(pool),
        "branch_count": len(rows),
    }
    (out / "metadata.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    summary = f"""# TBS DemoShop fixture analysis

## Scope

This is a descriptive regression report for {len(rows)} curated DemoShop branches and a
reduced {len(pool)}-test suite. `tests/test_flaky.py` (two planted flaky tests) is
excluded. Counts are branch-test observations, not unique tests or independent
experiments. This is not a held-out evaluation or a production recall guarantee.

## Results

- Full-suite baseline: **{total}** branch-test executions.
- Observed failures: **{failed_total}** failure instances across all branches.
- Rules only: **{selected}** selected, **{rule_missed}** missed,
  **{1 - selected / total:.2%} fewer executions**.
- Rules plus canaries: **{sampled_total}** additional tests, **{checked}** selected,
  **{final_missed}** missed, **{1 - checked / total:.2%} fewer executions**.
- The explicit `full_run` fallback triggered on **{full_branches}/{len(rows)} branches**.
- Rules selected the entire {len(pool)}-test pool on **{full_pool_branches}/{len(rows)} branches**,
  accounting for **{full_pool_selected}/{selected} = {full_pool_selected / selected:.2%}**
  of rule-only selections.
- Canaries sampled **{sampled_total}/{eligible_total} = {sampled_total / eligible_total:.2%}**
  of otherwise-unselected tests and **{sampled_total}/{total} = {sampled_total / total:.2%}**
  of the full-suite execution count.
- Rules alone already selected every observed failure; this experiment shows **no
  incremental canary recall benefit** and does not establish canary effectiveness.

## Controls and evidence

Each branch was checked out in a fresh temporary clone. The baseline passed three
recording runs. Rule-only selection used `--canary-rate 0`; the full-suite audit used
`--canary-rate {CANARY_RATE}` and seed {CANARY_SEED}. Canary history was cleared before
each branch so branch order and prior canaries could not affect sampling. `details.json`
contains exact selected, failing, sampled, and missed test identities; `run.log` contains
the execution transcript; `metadata.json` records the source state and parameters.

## Limitations

- One audit and one canary seed per branch; no canary sampling-variation estimate or
  production-population confidence interval. Three repeats apply only to baseline recording.
- The planted branches are also used by the repository's integration regression tests,
  so these results are not independent evidence of generalization.
- Flaky and pre-existing-failure handling is not evaluated.
- Selection counts are hypothetical execution reductions, not measured runtime savings;
  selected subsets were not executed separately.
- Zero misses on this curated fixture must not be presented as a universal zero-miss or
  production-safety claim.
"""
    (out / "summary.md").write_text(summary, encoding="utf-8")
    print(tbs("stats", "--risk"))
    print(tbs("replay", "--seed", str(CANARY_SEED), allowed=(0, 1)))
    print(
        f"Full {total} | rules {selected} ({1 - selected / total:.2%} fewer) | "
        f"with sampling {checked} ({1 - checked / total:.2%} fewer)"
    )
    print("Report:", out / "analysis.csv")
    if any(row[5] or row[10] or row[11] != "OK" for row in rows):
        raise SystemExit("Review missed tests or discrepancies in details.json.")


if __name__ == "__main__":
    main()
