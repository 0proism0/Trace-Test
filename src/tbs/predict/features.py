"""Feature extraction for the failure predictor (PLAN §4.2).

One feature vector per (change, test) pair, computable entirely from the
trace store + git diff — no test execution needed at prediction time.
"""

from __future__ import annotations

import math
import subprocess
from dataclasses import dataclass

from tbs.diff.classify import FileKind
from tbs.diff.git_diff import DiffResult, get_diff
from tbs.diff.imports import source_at
from tbs.diff.symbols import semantic_diff
from tbs.store.db import SQLiteTraceStore

FEATURE_NAMES = [
    "symbol_overlap",  # test executes a changed symbol (strongest signal)
    "file_overlap",  # test covers a changed file at all
    "overlap_symbol_count",  # log1p of # changed symbols the test executes
    "module_level_changed",  # import-time code changed in any changed file
    "config_or_data_change",  # non-code file in the diff
    "delete_or_rename",  # diff deletes/renames anything
    "lines_changed",  # log1p of total changed lines
    "hist_fail_rate",  # test's historical failure rate (all outcomes)
    "is_flaky",  # quarantined-flaky test
    "same_file_test",  # the test file itself changed
]


@dataclass
class DiffFeatures:
    """Per-diff aggregates, computed once and shared across all tests."""

    changed_symbols: dict[str, set[str]]  # file -> changed symbol qualnames
    changed_files: set[str]
    module_level_changed: bool
    config_or_data: bool
    delete_or_rename: bool
    lines_changed: int
    changed_test_files: set[str]


def diff_features(repo: str, diff: DiffResult) -> DiffFeatures:
    changed_symbols: dict[str, set[str]] = {}
    module_level = False
    for c in diff.by_kind(FileKind.CODE):
        if c.status in {"D", "R"}:
            changed_symbols[c.path] = {"*"}  # whole file affected
            module_level = True
            continue
        change = semantic_diff(
            source_at(repo, diff.base, c.path), source_at(repo, diff.head, c.path)
        )
        if change.parse_error:
            changed_symbols[c.path] = {"*"}
            module_level = True
            continue
        syms = change.changed_symbols | change.added
        if syms:
            changed_symbols[c.path] = syms
        if change.module_level_changed:
            module_level = True
    return DiffFeatures(
        changed_symbols=changed_symbols,
        changed_files={c.path for c in diff.changes},
        module_level_changed=module_level,
        config_or_data=any(
            c.kind in (FileKind.CONFIG, FileKind.DATA, FileKind.UNKNOWN) for c in diff.changes
        ),
        delete_or_rename=any(c.is_delete_or_rename for c in diff.changes),
        lines_changed=sum(len(c.added_lines) for c in diff.changes),
        changed_test_files={c.path for c in diff.by_kind(FileKind.TEST_CODE)},
    )


class FeatureExtractor:
    def __init__(
        self, store: SQLiteTraceStore, repo: str, diff: DiffResult, as_of: float | None = None
    ):
        """as_of（评审 #4：不能用未来预测过去）

        只使用 recorded_at < as_of 的历史结果构造特征。训练/回放时必须
        传入被预测那次审计的时间戳；分母为该时点之前实际观测到的次数，
        无历史时 hist_fail_rate 退化为 0（平滑的保守默认）。
        """
        self.repo = repo
        self.diff = diff
        self.df = diff_features(repo, diff)
        self.snapshot = store.nearest_snapshot(repo, diff.base)

        # Reject snapshots recorded after the prediction cutoff.
        if as_of is not None and self.snapshot is not None and self.snapshot.recorded_at >= as_of:
            self.snapshot = None
        # per-test history aggregates — 严格时间截断
        self.fail_counts: dict[str, tuple[int, int]] = {}
        time_filter = "WHERE recorded_at < ?" if as_of is not None else ""
        params = (as_of,) if as_of is not None else ()

        for tid, total, fails in store.query(
            "SELECT test_id, COUNT(*), "
            "SUM(CASE WHEN outcome IN ('failed','error') THEN 1 ELSE 0 END) "
            f"FROM outcomes {time_filter} GROUP BY test_id",
            params,
        ):
            self.fail_counts[tid] = (total, fails or 0)
        self.flaky = {t for t, _, _ in store.flaky_tests(as_of=as_of)}
        self.jaccard = (
            {t: j for t, _, j in store.volatility(self.snapshot.commit)} if self.snapshot else {}
        )

    def features_for(self, test_id: str) -> list[float]:
        df = self.df
        snap_test = self.snapshot.tests.get(test_id) if self.snapshot else None

        overlap_symbols: set[str] = set()
        file_overlap = False
        if snap_test:
            for f, syms in df.changed_symbols.items():
                if f in snap_test.coverage:
                    file_overlap = True
                if "*" in syms:
                    if f in snap_test.coverage:
                        overlap_symbols.add(f"{f}:*")
                else:
                    overlap_symbols |= set(snap_test.symbols.get(f, [])) & syms
        elif df.changed_files & set():  # pragma: no cover - defensive
            pass

        total, fails = self.fail_counts.get(test_id, (0, 0))
        test_file = test_id.split("::")[0]
        return [
            1.0
            if overlap_symbols or (snap_test and df.module_level_changed and file_overlap)
            else 0.0,
            1.0 if file_overlap else 0.0,
            math.log1p(len(overlap_symbols)),
            1.0 if df.module_level_changed else 0.0,
            1.0 if df.config_or_data else 0.0,
            1.0 if df.delete_or_rename else 0.0,
            math.log1p(df.lines_changed),
            (fails / total) if total else 0.0,
            1.0 if test_id in self.flaky else 0.0,
            1.0 if test_file in df.changed_test_files else 0.0,
        ]

    def all_test_ids(self) -> list[str]:
        return sorted(self.snapshot.tests) if self.snapshot else []


def build_dataset(
    store: SQLiteTraceStore, repo: str, exclude_flaky_labels: bool = True
) -> tuple[list[list[float]], list[int], list[tuple[str, str]]]:
    """(X, y, meta) from every audited range. meta = (range, test_id).

    Label-noise handling (PLAN §4.4 pitfall 2): pairs where a quarantined
    flaky test failed are DROPPED (its failure carries no signal).
    """
    X: list[list[float]] = []
    y: list[int] = []
    meta: list[tuple[str, str]] = []

    # 评审 #4（身份）：按唯一 audit id 分组，而不是 range 字符串
    # （同一 range 的重复审计不应被当作同一组的时间依据）。
    audits = store.con.execute(
        "SELECT id, commit_hash, range_desc, recorded_at, prediction_time, "
        "base_commit, head_commit "
        "FROM audit_log WHERE prediction_time IS NOT NULL "
        "AND status = 'finalized' "  # 评审：pending 不得进入训练
        "ORDER BY prediction_time"
    ).fetchall()

    # 评审性能 #2：历史失败计数增量构建——按 recorded_at 排序单次扫描，
    # 而不是每个审计都全量聚合一次 outcomes。
    all_outcomes = store.con.execute(
        "SELECT test_id, outcome, recorded_at FROM outcomes ORDER BY recorded_at"
    ).fetchall()
    outcome_ptr = 0
    running_counts: dict[str, list[int]] = {}  # test_id -> [total, fails]
    extractor_cache: dict[tuple[str, str], FeatureExtractor] = {}

    for audit_id, commit, range_desc, audited_at, prediction_time, base_saved, head_saved in audits:
        while outcome_ptr < len(all_outcomes) and all_outcomes[outcome_ptr][2] < prediction_time:
            tid, oc, _ = all_outcomes[outcome_ptr]
            c = running_counts.setdefault(tid, [0, 0])
            c[0] += 1
            if oc in ("failed", "error"):
                c[1] += 1
            outcome_ptr += 1

        # 评审：优先使用审计保存的不可变 base/head，而不是从 range 字符串
        # 重建（工作区审计的 head 已由 patch 保存）。
        base = base_saved or range_desc.split("..")[0]
        head = head_saved or commit
        try:
            if (base, head) not in extractor_cache:
                # 远端改进：先 rev-parse --verify 解析符号 base
                base_resolved = subprocess.check_output(
                    ["git", "-C", repo, "rev-parse", "--verify", base],
                    text=True,
                ).strip()
                diff = get_diff(repo, base_resolved, head)
                # Only use information available before prediction.
                extractor_cache[(base, head)] = FeatureExtractor(
                    store, repo, diff, as_of=prediction_time
                )
            extractor = extractor_cache[(base, head)]
        except subprocess.CalledProcessError:
            continue  # range references a since-deleted branch

        if extractor.snapshot is None:
            continue
        # 时间截断：增量计数天然只含 prediction_time 之前的结果
        extractor.fail_counts = {t: (c[0], c[1]) for t, c in running_counts.items()}
        extractor.flaky = {t for t, _, _ in store.flaky_tests(as_of=prediction_time)}

        # 评审 #6：标签只按 outcomes.audit_id 归属当前审计；并发审计
        # 的时间窗重叠不再互串。仅对 audit_id 缺失的历史数据回退时间窗。
        outcomes: dict[str, str] = {}
        owned = store.query(
            "SELECT test_id, outcome FROM outcomes WHERE audit_id = ?",
            (audit_id,),
        )
        if owned:
            for tid, outcome in owned:
                outcomes[tid] = outcome
        else:
            for tid, outcome in store.query(
                "SELECT test_id, outcome FROM outcomes "
                "WHERE commit_hash = ? "
                "AND recorded_at >= ? AND recorded_at <= ? "
                "AND audit_id IS NULL "  # 评审：回退仅限无归属的遗留行
                "ORDER BY recorded_at",
                (commit, prediction_time, audited_at),
            ):
                outcomes[tid] = outcome

        if not outcomes:
            continue
        flaky = extractor.flaky
        # 评审 #5：传 repo，让符号引用（如 'main'）经 rev-list 解析为哈希；
        # 否则基线失败被错误置空。
        baseline = store.failing_tests_at(
            base,
            as_of=prediction_time,
        )
        for tid in extractor.all_test_ids():
            if tid not in outcomes:
                continue
            if outcomes[tid] == "skipped":
                continue  # 评审 #4：skipped 不是负样本，直接排除
            failed = outcomes[tid] in ("failed", "error")
            if failed and tid in flaky:
                if exclude_flaky_labels:
                    continue  # label noise: drop entirely
                # 评审：exclude_flaky_labels=False 必须保留 flaky 失败为正样本
            elif failed and tid in baseline:
                failed = False  # pre-existing: not this change's fault
            X.append(extractor.features_for(tid))
            y.append(1 if failed else 0)
            meta.append((f"audit:{audit_id}", tid))
    return X, y, meta
