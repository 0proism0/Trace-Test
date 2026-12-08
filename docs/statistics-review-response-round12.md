# 第十二轮评审修复记录：chunk 边界与完整幂等

## 1. chunk 边界轨迹丢失（已修复）

根因：teardown 阶段的 `pytest_runtest_logreport` 在条目已落盘后**重建**
同 nodeid 的空条目，合并时覆盖掉有 coverage 的正确条目。
修复：`_flushed_ids` 记录已落盘测试，后续 logreport 不再复活条目。
实测 `TBS_CHUNK_SIZE=1` 时 coverage 完整（含 app/cart.py）。

## 2. 重试幂等覆盖 stability 与快照版本（已修复）

- `_update_stability`：execution_id 已存在于 trace_runs 的执行不再
  重复累计 runs。
- `snapshot_versions` 增加 run_id 列（含迁移），同一执行的重试不新增
  版本制品。

实测同一 TraceRecord 重试：
outcomes=47（一次）、raw runs=47（一次）、stability runs={1}、
snapshot versions=1。全部幂等。

## 验证

127 tests passed, 1 skipped (PG)；ruff + mypy 全部通过。
回归测试 `test_chunk_size_one_keeps_coverage` 与
`test_retry_idempotent_on_all_evidence` 已固定。
