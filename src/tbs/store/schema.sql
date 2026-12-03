-- TBS trace store schema v1
CREATE TABLE IF NOT EXISTS snapshots (
    commit_hash     TEXT PRIMARY KEY,
    env_fingerprint TEXT NOT NULL,
    recorded_at     REAL NOT NULL,
    duration_ms     INTEGER NOT NULL,
    record_json     TEXT NOT NULL       -- full TraceRecord JSON (source of truth)
);

CREATE TABLE IF NOT EXISTS traces (
    commit_hash TEXT NOT NULL,
    test_id     TEXT NOT NULL,          -- pytest nodeid
    file_path   TEXT NOT NULL,          -- repo-relative POSIX path
    lines       TEXT NOT NULL,          -- JSON array of ints
    PRIMARY KEY (commit_hash, test_id, file_path)
);
CREATE INDEX IF NOT EXISTS idx_traces_file ON traces(file_path);
CREATE INDEX IF NOT EXISTS idx_traces_commit ON traces(commit_hash);

CREATE TABLE IF NOT EXISTS outcomes (
    commit_hash TEXT NOT NULL,
    test_id     TEXT NOT NULL,
    outcome     TEXT NOT NULL,          -- passed|failed|error|skipped
    duration_ms INTEGER,
    recorded_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outcomes_test ON outcomes(test_id);
