-- TBS trace store schema v1
CREATE TABLE IF NOT EXISTS snapshots (
    commit_hash     TEXT PRIMARY KEY,
    env_fingerprint TEXT NOT NULL,
    recorded_at     REAL NOT NULL,
    duration_ms     INTEGER NOT NULL,
    record_json     BLOB,               -- 压缩记录；流式摄入时为 NULL（从 blob 重建）
    manifest_id     TEXT                -- 热视图对应的不可变代际；legacy 行为 NULL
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
    prediction_time REAL,               -- 特征截点：仅带此字段的审计进入训练集
    base_commit     TEXT,               -- 不可变审计身份（评审：不用 range 字符串）
    head_commit     TEXT,
    policy_version  TEXT,
    worktree_patch  TEXT                -- 工作区审计保存原始 patch（历史可重建）
);

-- 不可变快照版本：每次录制追加，不覆盖（审计引用固定版本）
CREATE TABLE IF NOT EXISTS snapshot_versions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    commit_hash     TEXT NOT NULL,
    env_fingerprint TEXT NOT NULL,
    recorded_at     REAL NOT NULL,
    duration_ms     INTEGER NOT NULL,
    record_json     BLOB NOT NULL
);

-- 执行身份唯一约束在 _migrate 中创建（列由 ALTER 添加，schema 里不能先建索引）

-- blob 级静态分析缓存（P2.4）：同一 git blob 永不重解析
CREATE TABLE IF NOT EXISTS blob_analysis (
    blob_hash      TEXT NOT NULL,
    parser_version TEXT NOT NULL,
    payload        TEXT NOT NULL,   -- JSON: {names: {name: [symbols]}, imports: [files]}
    PRIMARY KEY (blob_hash, parser_version)
);

-- 整型字典（P2.2）：字符串只存一次，索引引用整数
CREATE TABLE IF NOT EXISTS string_dict (
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    kind  TEXT NOT NULL,
    value TEXT NOT NULL,
    UNIQUE(kind, value)
);

-- 不可变发布清单条目（每次发布的完整 manifest；重构的权威来源，
-- 不被后续发布覆盖——与可变的 trace_manifest 热表分离）
CREATE TABLE IF NOT EXISTS manifest_entries (
    manifest_id TEXT NOT NULL,
    test_id     TEXT NOT NULL,
    blob_hash   TEXT NOT NULL,
    PRIMARY KEY (manifest_id, test_id)
);

-- 存储 delta（P2.3）：仅记录相对父快照变化的条目；检查点定期全量
CREATE TABLE IF NOT EXISTS trace_delta (
    manifest_id TEXT NOT NULL,   -- 不可变代际标识（评审：不能用 commit 键，会被后代覆盖）
    commit_hash TEXT NOT NULL,
    test_id     TEXT NOT NULL,
    blob_hash   TEXT NOT NULL,
    PRIMARY KEY (manifest_id, test_id)
);

-- 内容寻址 trace 制品（TB 阶段）：不变轨迹不重复写入；
-- 清单引用内容哈希，制品先于清单发布
CREATE TABLE IF NOT EXISTS trace_blobs (
    blob_hash TEXT PRIMARY KEY,
    body      BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS trace_manifest (
    commit_hash TEXT NOT NULL,
    test_id     TEXT NOT NULL,
    blob_hash   TEXT NOT NULL,
    PRIMARY KEY (commit_hash, test_id)
);

-- 发布清单模型（P1.3）：每次发布的不可变记录，含状态机与全集哈希
CREATE TABLE IF NOT EXISTS manifests (
    manifest_id             TEXT PRIMARY KEY,
    project_id              TEXT NOT NULL,
    commit_hash             TEXT NOT NULL,
    environment_hash        TEXT NOT NULL,
    collection_manifest_hash TEXT,
    test_universe_hash      TEXT NOT NULL,
    run_plan                TEXT,
    artifacts_json          TEXT NOT NULL,
    schema_version          INTEGER NOT NULL,
    policy_version          TEXT NOT NULL,
    status                  TEXT NOT NULL,  -- pending|publishing|published|failed
    created_at              REAL NOT NULL,
    parent_commit           TEXT,           -- 父代际 manifest_id
    is_checkpoint           INTEGER DEFAULT 0
);

-- 代际发布（P3.1）：读者只看到完整代际；崩溃可恢复
CREATE TABLE IF NOT EXISTS publication_generations (
    generation_id TEXT PRIMARY KEY,
    project_id    TEXT NOT NULL,
    commit_hash   TEXT NOT NULL,
    status        TEXT NOT NULL,   -- pending | publishing | published | failed
    created_at    REAL NOT NULL,
    published_at  REAL,
    recorded_at   REAL                -- 原始录制时间；as_of 读者截点
);
CREATE TABLE IF NOT EXISTS current_generation (
    project_id    TEXT PRIMARY KEY,
    generation_id TEXT NOT NULL
);

-- 分片发布门：分片先进入 pending（不可选择），全部到齐后一次性发布
CREATE TABLE IF NOT EXISTS pending_snapshots (
    commit_hash  TEXT PRIMARY KEY,
    record_json  BLOB NOT NULL,
    shards_done  TEXT NOT NULL,          -- JSON list of completed shard indices
    shard_total  INTEGER NOT NULL,
    manifest_json TEXT                   -- 不可变收集清单（发布完整性依据）
);

-- 测试全集（含零覆盖测试；lazy 选择的全集来源）
CREATE TABLE IF NOT EXISTS test_universe (
    commit_hash TEXT NOT NULL,
    test_id     TEXT NOT NULL,
    PRIMARY KEY (commit_hash, test_id)
);

-- 持久符号级倒排索引（lazy 选择原型：(file,symbol) -> 压缩测试集合）
CREATE TABLE IF NOT EXISTS symbol_index (
    commit_hash TEXT NOT NULL,
    file_path   TEXT NOT NULL,
    symbol      TEXT NOT NULL,
    test_ids    BLOB NOT NULL,
    PRIMARY KEY (commit_hash, file_path, symbol)
);
CREATE INDEX IF NOT EXISTS idx_symbol_index_sym ON symbol_index(file_path, symbol);

-- 读依赖倒排索引（lazy 选择）
CREATE TABLE IF NOT EXISTS dep_index (
    commit_hash TEXT NOT NULL,
    dep_path    TEXT NOT NULL,
    test_ids    BLOB NOT NULL,
    PRIMARY KEY (commit_hash, dep_path)
);

-- canary 历史：跨轮累计探索覆盖率与“优先久未抽查”
CREATE TABLE IF NOT EXISTS canary_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    commit_hash TEXT NOT NULL,
    test_id     TEXT NOT NULL,
    sampled_at  REAL NOT NULL
);
