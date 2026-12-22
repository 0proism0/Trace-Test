# 架构蓝图 Phase 2：单机扩展原型

按 Phase 2 的四个要求实现，全部有验收测试。

## 2.1 原子流式摄入

- `store.ingest_stream(commit, env, run_id, records_iter)`：逐条消费
  (nodeid, entry)，在同一文件锁和 SQLite 事务内完成证据、索引、blob 与发布；
  冲突、重复或生成器异常会回滚整个尝试。
- `snapshots.record_json` 为 NULL 时，读取使用最新不可变
  `manifest_entries` 重建，不读取可被后续 pending 写入改变的热清单。
- `run_and_stream`：跑套件 → 分块 → 摄入，收集/接收对账照旧；
  `_attach_symbols_stream` 按文件缓存行→符号映射。
- **当前边界**：原子实现会为本次运行保留 `raw_tests` 字典，不能据此宣称
  TB 级有界内存；它仍是实验路径。

## 2.2 整型字典 + 压缩整型索引（diff 驱动）

- `string_dict` 表：字符串只存一次（kind, value）→ 稳定整数。
- `pack_ints/unpack_ints`：排序 + varint + zlib；`pack_test_ids` /
  `unpack_test_ids` 按 commit 注册测试整数。
- 验收 `test_interning_roundtrip_and_compactness`：1000 个测试 ID 的
  压缩整型 < JSON 字符串的 1/4；varint 往返一致。
- 现有 lazy SQL 索引保留（新 manifest 路径一致性优先）。

## 2.3 真实存储 delta

- `trace_delta` 表：只记录相对父清单 blob 哈希变化的条目；
  每第 10 个 manifest 为检查点（`is_checkpoint`），重构深度有界。
- `reconstruct_manifest(commit)`：检查点全量 / 父清单 + delta 链应用。
- 验收 `test_storage_delta_and_checkpoint_reconstruction`：无变化的重复
  录制产生 **0 条 delta 行**（不变轨迹零重写），重构 == 全量清单。

## 2.4 增量 Git 索引

- `list_py_files_with_hashes`：一次 `git ls-tree` 取全部 .py 的 blob 哈希；
- `blob_analysis (blob_hash, parser_version) -> 分析结果` 缓存：
  同一 git blob **永不重解析**，缓存键含 parser 版本；
- 静态索引构建 = 批量 git 取源 + 命中缓存跳过 + 仅解析新 blob。
- 验收 `test_incremental_git_index_reparses_only_changed_blobs`：
  清空进程内 memo 后重建，解析调用数 == 0。

## Phase 2 出口状态

| 出口条件 | 状态 |
|---|---|
| 单符号选择不加载整套快照 | ✅ lazy 路径 + 零 JSON 加载测试 |
| 原子发布/失败回滚 | ✅ 单锁单事务 + 失败注入测试 |
| 协调者 TB 级有界内存 | 未认证（当前保留单次运行字典） |
| 不变轨迹不重写 | ✅ blob 去重 + delta 行 = 0 测试 |
| 新旧选择器回归语料一致 | ✅ lazy/eager 一致性测试 |
| 10–100 GB 试点 | 未做（需要真实大仓环境，不虚构数字） |

## 后续（Phase 3+）

PostgreSQL 控制面、对象存储数据面（Parquet）、服务端发布协调、
TB 认证演练。本地协议测试不等于生产规模认证。
