"""对象存储数据面（Phase 3.2）：S3 语义的本地文件实现 + Parquet 导出。

FileObjectStore 提供对象存储的最小语义：
- put_if_absent(key, bytes)：内容寻址、不可变、原子（临时文件 + rename）
- get(key) -> bytes
- 不存在网络也能完整测试；换成 S3/MinIO 只需实现同样两个方法。

Parquet 导出优先 pyarrow；不可用时退回 NDJSON+gzip（同样的行格式，
DuckDB 可读 NDJSON）。分区按 project/environment/epoch。
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import zlib
from pathlib import Path


class FileObjectStore:
    """S3 语义的本地文件对象存储：内容寻址、不可变、原子写。"""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        safe = key.replace("..", "_").lstrip("/")
        return self.root / safe

    def put_if_absent(self, key: str, data: bytes) -> str:
        path = self._path(key)
        if path.exists():
            return key  # 不可变：已存在即成功（幂等）
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        return key

    def get(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def exists(self, key: str) -> bool:
        return self._path(key).exists()


def export_features(
    store, repo: str, out_dir: str | Path, project: str = "default", epoch: str = "e1"
) -> str | None:
    """把训练特征集导出为 Parquet/NDJSON（Phase 4 分析）。
    返回对象 key；无数据返回 None。"""
    from tbs.predict.features import FEATURE_NAMES, build_dataset

    X, y, meta = build_dataset(store, repo)
    if not X:
        return None
    rows = [
        {
            "audit_group": g,
            "test_id": tid,
            "label": label,
            **{f"f_{name}": val for name, val in zip(FEATURE_NAMES, vec)},
        }
        for (g, tid), vec, label in zip(meta, X, y)
    ]
    key = f"{project}/{epoch}/features"
    try:
        import io

        import pyarrow as pa  # type: ignore[import-not-found]
        import pyarrow.parquet as pq  # type: ignore[import-not-found]

        buf = io.BytesIO()
        pq.write_table(pa.Table.from_pylist(rows), buf)
        key += ".parquet"
        data = buf.getvalue()
    except ImportError:
        key += ".ndjson.gz"
        data = gzip.compress("\n".join(json.dumps(r) for r in rows).encode())
    FileObjectStore(out_dir).put_if_absent(key, data)
    return key


def content_key(data: bytes, prefix: str = "traces") -> str:
    return f"{prefix}/{hashlib.sha256(data).hexdigest()}"


def export_traces(
    store, commit: str, out_dir: str | Path, project: str = "default", epoch: str = "e1"
) -> str:
    """把某 commit 的 trace 事实导出为 Parquet（pyarrow 可用时）或
    NDJSON+gzip（零依赖，DuckDB 可直接读）。分区 project/epoch。
    返回对象存储中的 key。"""
    rows = []
    for tid, bh in store.con.execute(
        "SELECT test_id, blob_hash FROM trace_manifest WHERE commit_hash = ?",
        (commit,),
    ).fetchall():
        body = store.con.execute(
            "SELECT body FROM trace_blobs WHERE blob_hash = ?", (bh,)
        ).fetchone()
        if not body:
            continue
        content = json.loads(zlib.decompress(bytes(body[0])).decode())
        rows.append(
            {
                "test_id": tid,
                "blob_hash": bh,
                "commit": commit,
                "coverage_files": list(content["coverage"]),
                "n_symbols": sum(len(s) for s in content["symbols"].values()),
                "file_deps": content["file_deps"],
            }
        )

    ndjson = "\n".join(json.dumps(r) for r in rows).encode()
    out_dir = Path(out_dir)
    key = f"{project}/{epoch}/traces-{commit[:8]}"

    try:
        import pyarrow as pa  # type: ignore[import-not-found]
        import pyarrow.parquet as pq  # type: ignore[import-not-found]

        table = (
            pa.Table.from_pylist(rows)
            if rows
            else pa.Table.from_pylist(
                [],
                schema=pa.schema(
                    [
                        ("test_id", pa.string()),
                        ("blob_hash", pa.string()),
                        ("commit", pa.string()),
                        ("coverage_files", pa.list_(pa.string())),
                        ("n_symbols", pa.int64()),
                        ("file_deps", pa.list_(pa.string())),
                    ]
                ),
            )
        )
        import io as _io

        buf = _io.BytesIO()
        pq.write_table(table, buf)
        data = buf.getvalue()
        key += ".parquet"
    except ImportError:
        data = gzip.compress(ndjson)
        key += ".ndjson.gz"

    FileObjectStore(out_dir).put_if_absent(key, data)
    return key
