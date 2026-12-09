"""独立保留策略（Phase 4）：不同制品类别独立过期；审计/发布引用的
对象被 pin，不被回收。GC 只清无引用对象。"""

from __future__ import annotations

import time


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


def collect_unreferenced_blobs(store) -> list[str]:
    """GC 候选：不被任何 manifest 引用的 blob（不删除，只列出）。"""
    rows = store.con.execute(
        "SELECT blob_hash FROM trace_blobs WHERE blob_hash NOT IN "
        "(SELECT DISTINCT blob_hash FROM trace_manifest)"
    ).fetchall()
    return [r[0] for r in rows]
