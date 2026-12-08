# 架构蓝图 Phase 1：正确性先于规模

按目标架构（稀疏 worktree → Python 录制 worker → 对象存储 → 增量索引
→ 原子 manifest 发布 → PostgreSQL 元数据 → diff 驱动惰性选择）的
Phase 1 要求实现，全部有测试。

## 1.1 流式录制器

- **只在测试的最终 teardown 报告合并后才允许冲刷**（teardown hook 只
  负责采集 coverage；冲刷判断移到 logreport 的 teardown 阶段）。
- 重复 nodeid 在 runner 做**字段级合并**：稀疏后条目不得覆盖完整轨迹；
  outcome 失败优先，duration 取最大，coverage/symbols/file_deps 取非空。
- 冲刷条件 = 测试数阈值（TBS_CHUNK_SIZE）或**序列化字节阈值**
  （TBS_CHUNK_BYTES，默认 8 MiB），不再只按测试数。
- chunk 写入 = 临时文件 + `os.replace` 原子改名，读者永远看不到半文件。
- 验收测试 `test_every_test_complete_at_chunk_boundaries`（chunk=1/2）。

## 1.2 执行身份幂等

- `execution_id = run_id:test_id`（无 run_id 时 commit+recorded_at）。
- **数据库唯一索引** `ux_outcomes_exec` / `ux_trace_runs_exec`
  （部分索引，NULL 不约束；旧库有重复数据时跳过创建）。
- 重试不改变：outcomes、raw runs、stability、snapshot versions、
  manifests、发布状态。不同真实执行不误去重。
- 验收测试 `test_execution_unique_constraints_enforced`（绕过幂等逻辑
  直接 SQL 插入也报 IntegrityError）。

## 1.3 Manifest 模型

新表 `manifests`：manifest_id、project_id、commit、environment_hash、
collection_manifest_hash、**test_universe_hash**、run_plan、
artifacts_json、schema_version、policy_version、
status(pending|publishing|published|failed)、created_at。
- blob/清单在**合并之后**写入：清单指向的 blob 与发布的合并轨迹一致，
  不再出现“清单指向原始 blob 而快照是另一份合并轨迹”。
- 重试同执行 `INSERT OR IGNORE`：manifest 幂等。
- 验收测试 `test_manifest_fields_and_blob_consistency`：状态、全集哈希、
  blob 内容 == 发布合并轨迹。

## 1.4 轨迹内容与执行元数据分离

blob 只含 `coverage / symbols / file_deps`；outcome、duration、时间戳、
run/audit ID 一律在 outcomes/审计表中——时长变化不再产生新 blob。

## Phase 1 出口状态

| 出口条件 | 状态 |
|---|---|
| chunk 边界无轨迹丢失 | ✅ chunk=1/2 测试 |
| 相同重试不改变计数/制品 | ✅ 全证据幂等测试 |
| manifest == 发布快照（内容一致） | ✅ blob 一致性测试 |
| 无删除测试复活 | ✅ 既有测试 |
| 每次真实执行恰好一条证据 | ✅ 既有测试 |
| pending 不可选择 | ✅ 分片发布门测试 |

## 后续（Phase 2+，不在本轮声称）

流式摄入不再构造完整 TraceRecord、整型字典/位图索引、内容寻址 delta
重构深度检查点、增量 Git 索引、PostgreSQL 控制面、对象存储数据面、
服务端发布协调、TB 认证。131 tests passing，ruff + mypy 全绿。
