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
            "INSERT INTO publication_generations "
            "(generation_id, project_id, commit_hash, status, created_at, published_at) "
            "VALUES (?, ?, ?, 'pending', ?, NULL)",
            (gid, project_id, commit, time.time()),
        )
    return gid


def publish_generation(store, generation_id: str, *, complete: bool = True) -> None:
    """Publish a complete generation with checked state transitions.

    ``complete`` is the prototype's explicit attestation that all referenced
    artifacts are durable; an incomplete attempt is rejected without changing
    either the generation or the reader pointer.  Only pending/publishing
    generations can enter published.  Repeating a publish is idempotent and
    never moves the pointer back to an older generation.
    """
    with store.con:
        _publish_generation(store, generation_id, complete=complete)


def _publish_generation(
    store, generation_id: str, *, complete: bool = True, allow_older: bool = False
) -> None:
    """Transition a generation without opening or committing a transaction."""
    row = store.con.execute(
        "SELECT project_id, status, created_at, rowid FROM publication_generations "
        "WHERE generation_id = ?",
        (generation_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"unknown generation {generation_id}")
    project_id, status, created_at, generation_rowid = row
    if status == "published":
        return
    if status not in ("pending", "publishing"):
        raise ValueError(f"invalid generation transition {status} -> published for {generation_id}")
    if not complete:
        raise ValueError(f"generation {generation_id} is incomplete")

    current = store.con.execute(
        "SELECT c.generation_id, g.status, g.created_at, g.rowid "
        "FROM current_generation AS c "
        "LEFT JOIN publication_generations AS g "
        "ON g.generation_id = c.generation_id WHERE c.project_id = ?",
        (project_id,),
    ).fetchone()
    if current is not None and current[1] != "published":
        raise ValueError(f"current generation {current[0]} is not published")
    older = current is not None and (current[2], current[3]) > (created_at, generation_rowid)
    if older and not allow_older:
        raise ValueError(f"generation {generation_id} is older than the current generation")

    updated = store.con.execute(
        "UPDATE publication_generations SET status = 'published', "
        "published_at = ? WHERE generation_id = ? "
        "AND status IN ('pending', 'publishing')",
        (time.time(), generation_id),
    )
    if updated.rowcount != 1:
        raise ValueError(f"generation {generation_id} changed during publication")
    if not older:
        store.con.execute(
            "INSERT INTO current_generation (project_id, generation_id) VALUES (?, ?) "
            "ON CONFLICT(project_id) DO UPDATE SET generation_id = excluded.generation_id",
            (project_id, generation_id),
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
