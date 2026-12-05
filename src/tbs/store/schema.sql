-- TBS trace store schema v1
CREATE TABLE IF NOT EXISTS snapshots (
    commit_hash     TEXT PRIMARY KEY,
    env_fingerprint TEXT NOT NULL,
    recorded_at     REAL NOT NULL,
    duration_ms     INTEGER NOT NULL,
    record_json     TEXT NOT NULL       -- full TraceRecord JSON (source of truth)
);

-- file-level inverted index: one row per (commit, file) with a compressed
-- test-id set. Scale note: the previous row-per-(test,file) design produced
-- ~326k rows / 99 MB for 800 tests x 4 snapshots; this is ~400 rows total.
CREATE TABLE IF NOT EXISTS trace_files (
    commit_hash TEXT NOT NULL,
    file_path   TEXT NOT NULL,
    test_ids    BLOB NOT NULL,          -- zlib-compressed JSON list of nodeids
    PRIMARY KEY (commit_hash, file_path)
);
CREATE INDEX IF NOT EXISTS idx_trace_files_file ON trace_files(file_path);

CREATE TABLE IF NOT EXISTS outcomes (
    commit_hash TEXT NOT NULL,
    test_id     TEXT NOT NULL,
    outcome     TEXT NOT NULL,          -- passed|failed|error|skipped
    duration_ms INTEGER,
    recorded_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outcomes_test ON outcomes(test_id);

-- v3 (Phase 3): trace stability across repeated recordings of one commit.
-- Jaccard stability of a test's symbol set = intersection_count / union_count.
CREATE TABLE IF NOT EXISTS test_stability (
    commit_hash       TEXT NOT NULL,
    test_id           TEXT NOT NULL,
    runs              INTEGER NOT NULL,
    union_count       INTEGER NOT NULL,
    intersection_count INTEGER NOT NULL,
    union_json        TEXT NOT NULL,    -- [[file, symbol], ...] union across runs
    inter_json        TEXT NOT NULL,    -- intersection across runs
    PRIMARY KEY (commit_hash, test_id)
);

-- static reference index cache: building it reads every .py file via git
-- show, so it is computed once per commit and reused across selections.
CREATE TABLE IF NOT EXISTS index_cache (
    commit_hash TEXT PRIMARY KEY,
    payload     TEXT NOT NULL           -- JSON-serialized StaticIndex
);

-- 逐次运行轨迹（评审 #2）：Jaccard 只看并集/交集，无法回答“是否还有
-- 未观测到的轨迹”。保存每次运行的符号集合（压缩），供随机集合研究。
CREATE TABLE IF NOT EXISTS trace_runs (
    commit_hash TEXT NOT NULL,
    test_id     TEXT NOT NULL,
    run_id      INTEGER NOT NULL,
    symbols     BLOB NOT NULL,
    PRIMARY KEY (commit_hash, test_id, run_id)
);

-- v3 (Phase 3): audit results — the false-skip measurement instrument.
CREATE TABLE IF NOT EXISTS audit_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    commit_hash     TEXT NOT NULL,
    range_desc      TEXT NOT NULL,
    full_run        INTEGER NOT NULL,   -- 1 if selector fell back to full run
    selected_count  INTEGER NOT NULL,
    failure_count   INTEGER NOT NULL,
    missed_json     TEXT NOT NULL,      -- JSON list of false skips (should be [])
    flaky_missed_json TEXT NOT NULL DEFAULT '[]',
    recorded_at     REAL NOT NULL,
    prediction_time REAL                -- 特征截点：仅带此字段的审计进入训练集
);
