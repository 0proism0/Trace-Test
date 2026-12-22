"""Local object storage and canonical trace/feature exports.

``FileObjectStore`` provides immutable, atomic put-if-absent semantics. Export
keys are derived from the encoded payload digest, so an identical retry reuses
an object while changed content receives a different key.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import tempfile
import zlib
from pathlib import Path


class FileObjectStore:
    """S3-like local object store with immutable, atomic writes."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        safe = key.replace("..", "_").lstrip("/")
        return self.root / safe

    @staticmethod
    def _existing_matches(path: Path, key: str, data: bytes) -> bool:
        if not path.exists():
            return False
        if path.read_bytes() == data:
            return True
        raise ValueError(f"object key collision for {key}: existing bytes differ")

    def put_if_absent(self, key: str, data: bytes) -> str:
        """Atomically create ``key`` unless it already contains ``data``.

        Every attempt gets a unique temporary file.  Linking the completed
        temporary file into place provides create-if-absent behaviour without
        overwriting a concurrent writer's object.
        """
        path = self._path(key)
        if self._existing_matches(path, key, data):
            return key
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            try:
                os.link(tmp, path)
            except FileExistsError:
                self._existing_matches(path, key, data)
        finally:
            tmp.unlink(missing_ok=True)
        return key

    def get(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def exists(self, key: str) -> bool:
        return self._path(key).exists()


def content_key(data: bytes, prefix: str = "traces") -> str:
    return f"{prefix}/{hashlib.sha256(data).hexdigest()}"


def _encode_rows(rows: list[dict], empty_schema=None) -> tuple[bytes, str]:
    """Encode rows deterministically and return payload plus format suffix."""
    try:
        import io

        import pyarrow as pa  # type: ignore[import-not-found]
        import pyarrow.parquet as pq  # type: ignore[import-not-found]

        table = (
            pa.Table.from_pylist(rows)
            if rows or empty_schema is None
            else pa.Table.from_pylist([], schema=empty_schema(pa))
        )
        buf = io.BytesIO()
        pq.write_table(table, buf)
        return buf.getvalue(), ".parquet"
    except ImportError:
        ndjson = "\n".join(
            json.dumps(row, sort_keys=True, separators=(",", ":")) for row in rows
        ).encode()
        return gzip.compress(ndjson, mtime=0), ".ndjson.gz"


def export_features(
    store, repo: str, out_dir: str | Path, project: str = "default", epoch: str = "e1"
) -> str | None:
    """Export training features under a canonical payload-digest key."""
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
    rows.sort(key=lambda row: (str(row["audit_group"]), row["test_id"]))
    data, suffix = _encode_rows(rows)
    key = content_key(data, f"{project}/{epoch}/features") + suffix
    FileObjectStore(out_dir).put_if_absent(key, data)
    return key


def _trace_row(store, commit: str, test_id: str, blob_hash: str) -> dict:
    """Read and authenticate a trace blob before anything is published."""
    from tbs.store.db import TraceStoreCorruptionError

    context = f"export {commit}, test {test_id}"
    row = store.con.execute(
        "SELECT body FROM trace_blobs WHERE blob_hash = ?", (blob_hash,)
    ).fetchone()
    if row is None or row[0] is None:
        raise TraceStoreCorruptionError(f"corrupt trace store: missing blob for {context}")
    body = bytes(row[0])
    if hashlib.sha256(body).hexdigest() != blob_hash:
        raise TraceStoreCorruptionError(f"corrupt trace store: blob digest mismatch for {context}")
    try:
        content = json.loads(zlib.decompress(body).decode())
        if not isinstance(content, dict):
            raise TypeError("trace payload is not an object")
        coverage = content["coverage"]
        symbols = content["symbols"]
        deps = content["file_deps"]
        if not isinstance(coverage, dict) or not isinstance(symbols, dict):
            raise TypeError("invalid coverage or symbols payload")
        if not isinstance(deps, list):
            raise TypeError("invalid file dependencies payload")
        return {
            "test_id": test_id,
            "blob_hash": blob_hash,
            "commit": commit,
            "coverage_files": list(coverage),
            "n_symbols": sum(len(names) for names in symbols.values()),
            "file_deps": deps,
        }
    except (KeyError, TypeError, ValueError, UnicodeDecodeError, zlib.error) as exc:
        raise TraceStoreCorruptionError(
            f"corrupt trace store: unreadable blob for {context}: {exc}"
        ) from exc


def export_traces(
    store, commit: str, out_dir: str | Path, project: str = "default", epoch: str = "e1"
) -> str:
    """Export all trace facts for ``commit`` under a payload-digest key.

    Missing or damaged source blobs abort the export.  Since encoding and all
    validation happen before ``put_if_absent``, no partial object is published.
    """
    rows = [
        _trace_row(store, commit, test_id, blob_hash)
        for test_id, blob_hash in store.con.execute(
            "SELECT test_id, blob_hash FROM trace_manifest WHERE commit_hash = ? ORDER BY test_id",
            (commit,),
        ).fetchall()
    ]

    def empty_schema(pa):
        return pa.schema(
            [
                ("test_id", pa.string()),
                ("blob_hash", pa.string()),
                ("commit", pa.string()),
                ("coverage_files", pa.list_(pa.string())),
                ("n_symbols", pa.int64()),
                ("file_deps", pa.list_(pa.string())),
            ]
        )

    data, suffix = _encode_rows(rows, empty_schema)
    key = content_key(data, f"{project}/{epoch}/traces") + suffix
    FileObjectStore(out_dir).put_if_absent(key, data)
    return key
