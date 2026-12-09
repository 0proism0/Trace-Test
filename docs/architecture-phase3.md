# 架构蓝图 Phase 3：安全扩展

Phase 3 的三项要求：PG 控制面、对象存储数据面、服务端发布协调。
在没有真实服务端的条件下，用**可完整测试的本地实现**交付核心协议。

## 3.1 代际发布协议（控制面语义）

- `publication_generations`：pending → publishing → published 状态机，
  每代际有唯一 generation_id（即幂等键）；
- `current_generation`：读者指针，**只在完整代际上单事务翻转**
  （compare-and-swap 语义）。读者永远看到上一个或这一个完整代际；
- `recover_pending`：崩溃后列出未完成代际，可直接重试发布（幂等），
  pending manifest 不丢失。
- 测试：`test_readers_see_only_complete_generations`（pending 不可见）、
  `test_crash_recovery_republishes_pending`（恢复 + 幂等）。

## 3.2 对象存储数据面

- `FileObjectStore`：S3 最小语义（put_if_absent / get / exists），
  内容寻址、不可变、临时文件 + 原子改名。换 S3/MinIO 只需同样接口。
- `export_traces`：按 project/epoch 分区导出 trace 事实；
  **pyarrow 可用时写 Parquet，否则 NDJSON+gzip**（DuckDB 可直接读）。
- 测试：`test_object_store_immutable_atomic`、
  `test_parquet_export_roundtrip`（47 行读回）。

## 3.3 协调（当前状态与下一步）

- 本轮保留文件锁（单节点/共享 FS 有效）；PG 控制面接口与状态机
  已按同一协议设计（generation_id = 幂等键，事务翻转指针），
  真实多写者部署时把文件锁换成 PG 事务即可，协议不变。

## 明确未做

- 真实 PG/对象存储的联调（本环境无服务端，协议已测试但联调未做）；
- 100 GB 分布式演练（不虚构数字）；
- Trino/Spark 级分析（当前 NDJSON/Parquet + DuckDB 足够）。

139 tests passing，ruff + mypy 全绿。
