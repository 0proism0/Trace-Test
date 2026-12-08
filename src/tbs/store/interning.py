"""整型字典与压缩整型索引（Phase 2.2）：字符串 -> 整数，索引存压缩
整型数组而非 JSON 字符串。测试集在大型快照下显著更小、查询更快。"""

from __future__ import annotations

import zlib


def intern_strings(store, kind: str, values: list[str]) -> dict[str, int]:
    """字符串 -> 稳定整数 ID（每 store 持久）。"""
    result: dict[str, int] = {}
    for v in values:
        row = store.con.execute(
            "SELECT id FROM string_dict WHERE kind = ? AND value = ?", (kind, v)
        ).fetchone()
        if row:
            result[v] = row[0]
        else:
            cur = store.con.execute(
                "INSERT INTO string_dict (kind, value) VALUES (?, ?)", (kind, v)
            )
            result[v] = int(cur.lastrowid)
    return result


def pack_ints(ids: list[int]) -> bytes:
    """排序 + 变长整型（varint）+ zlib：测试 ID 集合的紧凑表示。"""
    ids = sorted(set(ids))
    buf = bytearray()
    prev = 0
    for i in ids:
        delta = i - prev
        prev = i
        while True:
            b = delta & 0x7F
            delta >>= 7
            if delta:
                buf.append(b | 0x80)
            else:
                buf.append(b)
                break
    return zlib.compress(bytes(buf))


def unpack_ints(blob: bytes) -> list[int]:
    raw = zlib.decompress(blob)
    ids, prev, shift, cur = [], 0, 0, 0
    for b in raw:
        cur |= (b & 0x7F) << shift
        if b & 0x80:
            shift += 7
        else:
            prev += cur
            ids.append(prev)
            cur, shift = 0, 0
    return ids


def pack_test_ids(store, commit: str, test_ids: set[str]) -> bytes:
    """测试字符串集合 -> 压缩整型数组（每 commit 的测试注册表）。"""
    interned = intern_strings(store, f"test:{commit}", sorted(test_ids))
    return pack_ints(list(interned.values()))


def unpack_test_ids(store, commit: str, blob: bytes) -> set[str]:
    ids = unpack_ints(blob)
    out: set[str] = set()
    for i in ids:
        row = store.con.execute(
            "SELECT value FROM string_dict WHERE kind = ? AND id = ?",
            (f"test:{commit}", i),
        ).fetchone()
        if row:
            out.add(row[0])
    return out
