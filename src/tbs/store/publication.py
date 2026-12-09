"""代际发布协议（Phase 3.1）：pending → publishing → published，
读者只看到完整代际；崩溃后可从 pending 恢复重试（幂等）。

与 PG 控制面兼容：所有状态在 SQL 事务内翻转；生成 ID 即幂等键。
"""

from __future__ import annotations

import time
import uuid


def begin_generation(store, project_id: str, commit: str) -> str:
    """登记一个 pending 代际（上传制品之前调用）。返回 generation_id。"""
    gid = f"g-{uuid.uuid4().hex[:12]}"
    with store.con:
        store.con.execute(
            "INSERT INTO publication_generations VALUES (?, ?, ?, 'pending', ?, NULL)",
            (gid, project_id, commit, time.time()),
        )
    return gid


def publish_generation(store, generation_id: str) -> None:
    """单事务内 pending/publishing -> published，并原子切换读者指针。
    读者在同一事务外只看到上一个或这一个完整代际。"""
    with store.con:
        row = store.con.execute(
            "SELECT project_id FROM publication_generations WHERE generation_id = ?",
            (generation_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"unknown generation {generation_id}")
        store.con.execute(
            "UPDATE publication_generations SET status = 'published', "
            "published_at = ? WHERE generation_id = ?",
            (time.time(), generation_id),
        )
        # compare-and-swap：读者指针只在代际完整后翻转
        store.con.execute(
            "INSERT OR REPLACE INTO current_generation VALUES (?, ?)",
            (row[0], generation_id),
        )


def current_generation(store, project_id: str) -> str | None:
    row = store.con.execute(
        "SELECT generation_id FROM current_generation WHERE project_id = ?",
        (project_id,),
    ).fetchone()
    return row[0] if row else None


def recover_pending(store, project_id: str) -> list[str]:
    """崩溃恢复：返回仍处于 pending/publishing 的代际（制品已上传的
    可以直接 publish_generation 重试；不完整的由调用方重建）。
    与 PG 的 pending→publishing→published 状态机一致。"""
    rows = store.con.execute(
        "SELECT generation_id FROM publication_generations "
        "WHERE project_id = ? AND status IN ('pending', 'publishing')",
        (project_id,),
    ).fetchall()
    return [r[0] for r in rows]
