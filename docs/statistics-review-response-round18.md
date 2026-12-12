# 第十八轮评审修复记录：主键感知迁移与完整冲突检测

## 1. 中间态数据库也要迁移

`_migrate` 不再只查列是否存在，而是**检查真实主键**
（PRAGMA index_list/index_info）：只要主键不含 manifest_id 就重建表，
无论该列是否已存在。测试 `test_intermediate_schema_with_old_primary_key_rebuilt`。

## 2. 冲突检测扩展到全部内容维度

新 `_conflict_check`：在**任何热写之前**比较
- test_universe_hash（全集）
- **artifact 哈希集合**（每个测试的轨迹内容）
- 环境指纹
- schema/policy 版本

任一不一致即 `ValueError` 拒绝。测试：
`test_same_run_conflicting_trace_rejected`（改符号后重试被拒）、
`test_same_run_identical_retry_accepted`（相同内容重试通过）。

## 3. 实现级修复

- `_artifact_hashes_of` 辅助函数原被插在类体中间导致类被截断、
  SQLiteTraceStore 变成抽象类——已移到模块末尾，类恢复可实例化。
- 评审剩余的 GC 历史引用、流式统一、并发幂等等问题列入后续阶段。
