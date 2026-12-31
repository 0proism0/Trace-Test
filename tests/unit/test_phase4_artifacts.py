"""Focused Phase 4 retention, artifact, and publication safety tests."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import zlib

import pytest

from tbs.store.artifacts import FileObjectStore, export_features, export_traces
from tbs.store.db import SQLiteTraceStore, TraceStoreCorruptionError
from tbs.store.publication import begin_generation, current_generation, publish_generation
from tbs.store.retention import collect_unreferenced_blobs


@pytest.fixture
def store(tmp_path):
    result = SQLiteTraceStore(tmp_path / "traces.db")
    yield result
    result.close()


def _blob(payload: dict) -> tuple[str, bytes]:
    body = zlib.compress(json.dumps(payload, sort_keys=True).encode())
    return hashlib.sha256(body).hexdigest(), body


def _trace_payload(marker: str = "a.py") -> dict:
    return {"coverage": {marker: [1]}, "symbols": {marker: ["f"]}, "file_deps": []}


def _put_blob(store, blob_hash: str, body: bytes = b"body") -> None:
    store.con.execute("INSERT INTO trace_blobs VALUES (?, ?)", (blob_hash, sqlite3.Binary(body)))


def test_gc_excludes_every_reference_and_pin(store):
    for name in ("hot", "immutable", "delta", "pinned", "orphan"):
        _put_blob(store, name)
    store.con.execute("INSERT INTO trace_manifest VALUES ('c', 'hot', 'hot')")
    store.con.execute("INSERT INTO manifest_entries VALUES ('m', 'immutable', 'immutable')")
    store.con.execute("INSERT INTO trace_delta VALUES ('d', 'c2', 'delta', 'delta')")
    store.con.execute("INSERT INTO trace_delta VALUES ('d', 'c2', 'deleted', '')")

    assert collect_unreferenced_blobs(store, pins={"pinned"}) == ["orphan"]
    assert store.con.execute("SELECT COUNT(*) FROM trace_blobs").fetchone()[0] == 5


def test_gc_retains_blob_needed_for_delta_reconstruction(store):
    _put_blob(store, "historical")
    store.con.execute(
        "INSERT INTO manifests (manifest_id, project_id, commit_hash, environment_hash, "
        "test_universe_hash, artifacts_json, schema_version, policy_version, status, "
        "created_at, parent_commit, is_checkpoint) VALUES "
        "('m1', 'p', 'c', 'e', 'u', '[]', 2, 'v2', 'published', 1, NULL, 0)"
    )
    store.con.execute("INSERT INTO trace_delta VALUES ('m1', 'c', 'test', 'historical')")

    assert store.reconstruct_manifest("m1") == {"test": "historical"}
    assert collect_unreferenced_blobs(store) == []


@pytest.mark.parametrize("damage", ["missing", "digest", "corrupt"])
def test_trace_export_damage_publishes_no_partial_object(store, tmp_path, damage):
    good_hash, good_body = _blob(_trace_payload())
    _put_blob(store, good_hash, good_body)
    store.con.execute("INSERT INTO trace_manifest VALUES ('c', 'a-good', ?)", (good_hash,))
    bad_hash, bad_body = _blob(_trace_payload("bad.py"))
    if damage == "digest":
        stored_hash, stored_body = "0" * 64, bad_body
    else:
        stored_hash, stored_body = bad_hash, bad_body if damage == "missing" else b"broken"
    if damage != "missing":
        _put_blob(store, stored_hash, stored_body)
    store.con.execute("INSERT INTO trace_manifest VALUES ('c', 'z-bad', ?)", (stored_hash,))
    out = tmp_path / "objects"

    with pytest.raises(TraceStoreCorruptionError):
        export_traces(store, "c", out)
    assert not out.exists()


def test_trace_export_content_keys_retry_and_change(store, tmp_path):
    blob_hash, body = _blob(_trace_payload())
    _put_blob(store, blob_hash, body)
    store.con.execute("INSERT INTO trace_manifest VALUES ('c', 't', ?)", (blob_hash,))

    first = export_traces(store, "c", tmp_path)
    assert export_traces(store, "c", tmp_path) == first

    second_hash, second_body = _blob(_trace_payload("new.py"))
    _put_blob(store, second_hash, second_body)
    store.con.execute("INSERT INTO trace_manifest VALUES ('c', 't2', ?)", (second_hash,))
    second = export_traces(store, "c", tmp_path)
    assert second != first
    assert FileObjectStore(tmp_path).get(first)
    assert FileObjectStore(tmp_path).get(second)


def test_feature_export_content_keys_retry_and_change(store, tmp_path, monkeypatch):
    rows = [([[0.0] * 3], [0], [("a1", "t1")]), ([[1.0] * 3], [1], [("a2", "t2")])]
    current = [rows[0]]

    def fake_dataset(_store, _repo):
        return current[0]

    monkeypatch.setattr("tbs.predict.features.FEATURE_NAMES", ["a", "b", "c"])
    monkeypatch.setattr("tbs.predict.features.build_dataset", fake_dataset)
    first = export_features(store, "unused", tmp_path)
    assert export_features(store, "unused", tmp_path) == first
    current[0] = rows[1]
    assert export_features(store, "unused", tmp_path) != first


def test_generation_rejects_incomplete_and_older_publication(store):
    older = begin_generation(store, "p", "c1")
    newer = begin_generation(store, "p", "c2")
    with store.con:
        store.con.execute(
            "UPDATE publication_generations SET created_at = 100 WHERE generation_id IN (?, ?)",
            (older, newer),
        )
    with pytest.raises(ValueError, match="incomplete"):
        publish_generation(store, older, complete=False)
    assert current_generation(store, "p") is None

    publish_generation(store, newer)
    with pytest.raises(ValueError, match="older"):
        publish_generation(store, older)
    assert current_generation(store, "p") == newer
    publish_generation(store, newer)
    assert current_generation(store, "p") == newer
