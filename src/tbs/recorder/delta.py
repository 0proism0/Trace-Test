"""Delta (incremental) recording — Phase 5.

Instead of re-recording the entire suite per merge, re-record ONLY the tests
affected by the changes since the last snapshot, and merge the fresh traces
into a new snapshot. Per-merge recording cost becomes proportional to the
change size, not the suite size.

Safety model:
  - The affected set is computed by the SAME selection engine used for test
    selection, so anything it would run, it also re-records.
  - A nightly/periodic FULL record remains mandatory (compaction): it
    discovers new tests, drops deleted ones, and corrects drift — the plan's
    "incremental systems eventually disagree with reality" reconciliation.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from tbs.diff.git_diff import get_diff
from tbs.recorder.runner import (
    SCHEMA_VERSION,
    TraceRecord,
    collect_test_ids,
    env_fingerprint,
    head_commit,
    run_and_record,
)
from tbs.select.engine import select
from tbs.store.db import SQLiteTraceStore


@dataclass
class DeltaStats:
    mode: str  # "delta" | "full" | "noop"
    rerecorded: int  # tests re-recorded this run
    total: int  # tests in the resulting snapshot
    commit: str
    duration_ms: int


def record(
    repo: str,
    store: SQLiteTraceStore,
    python: str | None = None,
    delta: bool = False,
    shard: tuple[int, int] | None = None,
) -> DeltaStats:
    """Record a snapshot: full, delta, or a K/N shard (union-merged)."""
    start = time.monotonic()
    head = head_commit(repo)

    if delta:
        prev = store.nearest_snapshot(repo, "HEAD")
        if prev is not None and prev.commit == head:
            return DeltaStats("noop", 0, len(prev.tests), head, 0)
        if prev is not None:
            diff = get_diff(repo, prev.commit, head)
            sel = select(diff, store, repo=repo, canary_rate=0.0, seed=42)
            if not sel.full_run:
                if not sel.tests:
                    # nothing affected: inherit the previous snapshot wholesale
                    inherited = TraceRecord(
                        schema_version=SCHEMA_VERSION,
                        commit=head,
                        recorded_at=time.time(),
                        env_fingerprint=env_fingerprint(repo),
                        duration_ms_total=0,
                        tests=prev.tests,
                    )
                    # 评审 #6：继承的快照不是新的执行证据
                    store.put_snapshot(inherited, executed=set())
                    return DeltaStats(
                        "delta", 0, len(prev.tests), head, int((time.monotonic() - start) * 1000)
                    )
                fresh = run_and_record(repo, python=python, pytest_args=list(sel.tests))
                merged = TraceRecord(
                    schema_version=SCHEMA_VERSION,
                    commit=head,
                    recorded_at=time.time(),
                    env_fingerprint=env_fingerprint(repo),
                    duration_ms_total=fresh.duration_ms_total,
                    tests={**prev.tests, **fresh.tests},  # fresh overrides stale
                )
                # 只有 fresh 里的测试是真实执行；继承部分不计入运行证据
                store.put_snapshot(merged, executed=set(fresh.tests))
                return DeltaStats(
                    "delta",
                    len(fresh.tests),
                    len(merged.tests),
                    head,
                    int((time.monotonic() - start) * 1000),
                )
        # no usable snapshot or fallback: full record below

    pytest_args: list[str] | None = None
    if shard is not None:
        k, n = shard
        all_ids = sorted(collect_test_ids(repo, python=python))
        chosen = [t for i, t in enumerate(all_ids) if i % n == k - 1]
        if not chosen:
            raise ValueError(f"shard {k}/{n} is empty ({len(all_ids)} tests)")
        pytest_args = chosen

    record = run_and_record(repo, python=python, pytest_args=pytest_args)
    if shard is not None:
        # 评审 #6：分片先存制品与运行证据，不写可选择视图；全部到齐后
        # 合并为完整快照一次性发布。部分分片不可被选择。
        store.put_snapshot(record, publish=False)
        store.merge_pending_shard(record, shard[0], shard[1])
        done, total = store.pending_shard_status(record.commit)
        if done == total:
            merged_pending = store.pop_pending_snapshot(record.commit)
            assert merged_pending is not None
            store.put_snapshot(merged_pending)  # 完整快照：现在才可选择
            return DeltaStats(
                f"shard {shard[0]}/{shard[1]} (complete, published)",
                len(record.tests),
                len(merged_pending.tests),
                head,
                int((time.monotonic() - start) * 1000),
            )
        return DeltaStats(
            f"shard {shard[0]}/{shard[1]} (pending, NOT selectable)",
            len(record.tests),
            len(record.tests),
            head,
            int((time.monotonic() - start) * 1000),
        )
    store.put_snapshot(record)
    return DeltaStats(
        "full",
        len(record.tests),
        len(record.tests),
        head,
        int((time.monotonic() - start) * 1000),
    )
