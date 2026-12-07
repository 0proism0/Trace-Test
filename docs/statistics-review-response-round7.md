# 第七轮评审修复记录：边界情况的标签归属与快照完整性

第七轮的 4 个边界问题全部修复，并各有专门的测试。

## 1. 零自有结果审计继承他人标签（已修复）

回退到时间窗的遗留路径现在限定 `AND audit_id IS NULL`——只有真正
无归属的历史行才能被继承。有主的结果永远不会被其他审计捡到。
测试：`test_zero_owned_audit_does_not_inherit_owned_labels`。

## 2. pending 审计进入训练/回放（已修复）

`build_dataset` 与 `replay` 的审计查询都加 `AND status = 'finalized'`。
pending（未 finalize）的审计即使带 prediction_time 也不进入训练。
测试：`test_pending_audit_excluded_from_training`。

## 3. 混合分片计划被错误合并发布（已修复）

- `merge_pending_shard` 绑定不可变计划：shard_total 不同（如 1/3 与 2/2）
  直接抛 `ValueError`，不合并；
- 收集清单（collected test ids）作为不可变 manifest 存入 pending，
  分片间不一致即抛错；
- `pending_manifest_complete`：发布前验证分片覆盖 == 收集清单，
  不满足则拒绝发布。清单比较统一用 JSON 序列化形式（修复了
  list-vs-string 永远不等的实现错误）。
测试：`test_mixed_shard_plans_rejected`。

## 4. 发布时重复记录执行证据（已修复）

- 最终发布调用 `put_snapshot(merged, executed=set(), artifact=False)`：
  索引与可选择视图照常发布，但**不重复写** stability、trace_runs、
  snapshot_versions（这些已在各分片录制时记录）。
- 测试 `test_publication_does_not_duplicate_execution_evidence`：
  每测试 runs == 1，trace_runs 恰好 47 条。

## 验证

114 tests passed, 1 skipped (PG)；ruff + mypy 全部通过。

## 说明

pending 合并/弹出的原子性目前依赖 SQLite 单写者事务；真正的多写者
并发合并防丢更新仍是 PG/服务端阶段的工作，不在本轮声称完成。
