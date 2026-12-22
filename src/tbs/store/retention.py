"""Phase 4 retention policies.

Blob collection is deliberately a *candidate listing* operation.  Physical GC
is not enabled here: every reconstructable reference, including historical
deltas and caller-owned pins, must be considered before an object is eligible.
"""

from __future__ import annotations

import time
from collections.abc import Iterable


def prune_outcomes(store, older_than_s: float, keep_pinned: bool = True) -> int:
    """清理过期 outcomes；keep_pinned=True 时保留被审计引用的行
    （audit_id IS NOT NULL 的行为审计证据，不回收）。"""
    cutoff = time.time() - older_than_s
    where = "recorded_at < ?"
    params: list = [cutoff]
    if keep_pinned:
        where += " AND audit_id IS NULL"  # 审计引用的行被 pin
    with store.con:
        cur = store.con.execute(f"DELETE FROM outcomes WHERE {where}", params)
        return cur.rowcount


def prune_raw_runs(store, older_than_s: float) -> int:
    """原始运行证据独立过期。诚实限制：trace_runs 目前没有可靠时间列，
    本函数返回 0（需要给 trace_runs 加 recorded_at 后才启用按龄清理）。"""
    return 0


def prune_chunks(root, older_than_s: float) -> int:
    """本地 chunk 文件独立过期（对象存储中的制品不受影响）。"""
    from pathlib import Path

    cutoff = time.time() - older_than_s
    n = 0
    for p in Path(root).rglob("chunk-*.json"):
        if p.stat().st_mtime < cutoff:
            p.unlink()
            n += 1
    return n


def collect_unreferenced_blobs(store, pins: Iterable[str] = ()) -> list[str]:
    """List blobs unreachable from every trace representation.

    The mutable hot manifest is not the only owner of a blob: checkpoint
    reconstruction reads ``manifest_entries`` and incremental reconstruction
    reads non-tombstone ``trace_delta`` rows.  Explicit pins are retained too.
    This function never deletes anything; physical GC remains disabled until
    its complete reference and concurrency safety can be proven.
    """
    pinned = set(pins)
    rows = store.con.execute(
        "SELECT b.blob_hash FROM trace_blobs AS b "
        "WHERE NOT EXISTS (SELECT 1 FROM trace_manifest AS m "
        "WHERE m.blob_hash = b.blob_hash) "
        "AND NOT EXISTS (SELECT 1 FROM manifest_entries AS e "
        "WHERE e.blob_hash = b.blob_hash) "
        "AND NOT EXISTS (SELECT 1 FROM trace_delta AS d "
        "WHERE d.blob_hash = b.blob_hash AND d.blob_hash <> '') "
        "ORDER BY b.blob_hash"
    ).fetchall()
    return [row[0] for row in rows if row[0] not in pinned]
