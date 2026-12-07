# TB 阶段进展（第 11 轮评审 + 实质 TB 工作）

本轮不再只是修正确性：开始实现路线图 Phase 0–2 的实质组件。

## 统一不变量（第 11 轮）

新鲜全集 U + 每个存活测试 t 的轨迹 = 旧 ∪ 新：
- 全量录制（第 10 轮 `_union_fresh_universe`）已满足；
- 分片最终发布现在同样走 `_union_fresh_universe`——之前只删幽灵却丢
  存活测试的旧轨迹（under-selection 风险），已修复。
- 测试 `test_shard_publication_unified_invariant`：幽灵删除 + 存活测试
  旧符号保留，两个条件同时验证。

## 新实现的 TB 组件

### 1. 流式录制器（路线图 Phase 1）

- pytest 插件按 `TBS_CHUNK_SIZE`（默认 200 测试/块）分块落盘到
  唯一 run 目录，不再整会话累积 `_results`。内存由块大小有界。
- runner 合并 run 目录下所有 chunk/part 文件。
- 测试 `test_streaming_recorder_writes_bounded_chunks`：阈值 10 时产生
  多个 chunk，合并后 47 测试完整。

### 2. 内容寻址制品 + 清单（路线图 Phase 2 原型）

- `trace_blobs`：每个测试的轨迹体按 `sha256(压缩内容)` 存储，
  `INSERT OR IGNORE`——**不变轨迹零重写**；
- `trace_manifest`：commit → 测试 → blob 哈希，制品先于清单写入。
- 测试 `test_content_addressed_blobs_not_rewritten`：重复录制 blob 数
  不增长，清单完整。

### 3. 执行 ID 幂等（Phase 0 出口）

- `TraceRecord.run_id`（唯一每次录制）；execution_id =
  `run_id:test_id`（无 run_id 时 commit+recorded_at）。
- 同一 TraceRecord 的重试在 outcomes 和 trace_runs 上均不重复；
  不同录制（不同时间戳）不误去重。
- 测试 `test_execution_id_retry_idempotent`。

### 4. 原子发布 + pending 清理

- `publish_lock()`：fcntl 文件锁，pending 合并/校验/弹出/发布跨进程串行；
- `prune_pending(older_than_s)`：清理过期 pending 计划；
  pending_snapshots 也纳入按 commit 的 prune。
- 测试 `test_prune_pending_removes_stale_plans`。

## 验证

125 tests passed, 1 skipped (PG)；ruff + mypy 全部通过。

## 与 1TB 目标的距离（诚实版）

已具备：不可变审计身份、惰性倒排索引、流式分块录制、内容寻址存储、
幂等重试、跨进程发布锁、完整性与对账测试。
仍缺：Parquet/对象存储后端、多写者服务端协调、TB 级恢复演练、
流式 Git 大仓支持。这些是路线图的 Phase 3+，不在本轮声称完成。
