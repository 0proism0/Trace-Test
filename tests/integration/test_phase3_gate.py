"""Phase 3 gate tests: generation publication protocol + object storage."""

import subprocess
import sys
from pathlib import Path

import pytest

from tbs.recorder.runner import run_and_record
from tbs.store.artifacts import FileObjectStore, export_traces
from tbs.store.db import SQLiteTraceStore
from tbs.store.publication import (
    begin_generation,
    current_generation,
    publish_generation,
    recover_pending,
)

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_project"


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    subprocess.run(
        ["git", "-C", str(FIXTURE), "checkout", "-q", "main"], check=True, capture_output=True
    )
    s = SQLiteTraceStore(tmp_path_factory.mktemp("p3") / "t.db")
    s.put_snapshot(run_and_record(str(FIXTURE), python=sys.executable))
    yield s
    s.close()


def test_readers_see_only_complete_generations(store):
    """pending 代际不改变读者指针；published 后才切换。"""
    g1 = begin_generation(store, "proj", "c1")
    publish_generation(store, g1)
    assert current_generation(store, "proj") == g1
    g2 = begin_generation(store, "proj", "c2")
    assert current_generation(store, "proj") == g1, "pending gen became visible"
    publish_generation(store, g2)
    assert current_generation(store, "proj") == g2


def test_crash_recovery_republishes_pending(store):
    """崩溃后 pending 代际可恢复重试（幂等），不会丢失 pending manifest。"""
    g = begin_generation(store, "proj", "c3")  # 模拟：登记后“崩溃”
    pending = recover_pending(store, "proj")
    assert g in pending
    publish_generation(store, g)  # 恢复：直接重试
    assert current_generation(store, "proj") == g
    assert recover_pending(store, "proj") == []
    # 幂等：再发布一次不报错
    publish_generation(store, g)


def test_object_store_immutable_atomic(tmp_path):
    """S3 语义：put_if_absent 幂等、原子、内容寻址。"""
    obj = FileObjectStore(tmp_path)
    key = obj.put_if_absent("traces/blob1", b"data")
    obj.put_if_absent("traces/blob1", b"data")  # identical retry is idempotent
    with pytest.raises(ValueError, match="collision"):
        obj.put_if_absent("traces/blob1", b"different")
    assert obj.get(key) == b"data"
    assert obj.exists(key)


def test_parquet_export_roundtrip(store, tmp_path):
    """Parquet（pyarrow 可用时）或 NDJSON+gzip 导出可读回全部行。"""
    head = store.nearest_snapshot(str(FIXTURE), "HEAD").commit
    key = export_traces(store, head, tmp_path)
    data = FileObjectStore(tmp_path).get(key)
    assert data
    if key.endswith(".ndjson.gz"):
        import gzip as _gzip
        import json as _json

        rows = [_json.loads(l) for l in _gzip.decompress(data).splitlines() if l]
        assert len(rows) == 47
    else:
        import io

        import pyarrow.parquet as pq

        table = pq.read_table(io.BytesIO(data))
        assert table.num_rows == 47
