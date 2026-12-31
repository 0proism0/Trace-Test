# 架构蓝图 Phase 3：安全扩展

Phase 3 的三项要求：PG 控制面、对象存储数据面、服务端发布协调。
在没有真实服务端的条件下，用**可完整测试的本地实现**交付核心协议。

## 3.1 代际发布协议（控制面语义）

- `publication_generations`：pending → publishing → published 状态机，
  每代际有唯一 generation_id（即幂等键）；
- `current_generation`：读者指针，只在调用方显式声明制品完整后翻转，
  并按 `(created_at, rowid)` 检查全序；相同时间戳不会使指针回退或提前
  暴露较新的代际；
- `recover_pending`：崩溃后列出未完成代际，可直接重试发布（幂等），
  pending manifest 不丢失。
- SQLite 的 `put_snapshot`/`ingest_stream` 在同一事务内写入制品、manifest、
  热视图与 `default` 项目的代际指针。`get_snapshot`/`nearest_snapshot` 只解析
  已发布且不晚于当前指针的代际，并按 `recorded_at < as_of` 选择历史版本；
  热索引与可见代际不一致时，lazy 选择退回不可变 manifest 的 eager 读取。
  旧数据库中没有代际身份的快照继续按 legacy 路径读取。

## 3.2 对象存储数据面

- `FileObjectStore`：S3 最小语义（put_if_absent / get / exists），
  不可变、唯一临时文件 + 原子链接；导出 key 使用规范化内容摘要。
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

本地协议测试与静态检查是交付门槛；真实 PG、多写者和规模认证不计入
这些结果。
