# 第十轮评审修复记录：全量录制的全集不变量

## 问题

第九轮修复只覆盖了分片发布；普通全量录制仍默认与旧快照 union，
已删除的测试复活——夜间全量对账失去意义。

## 修复

统一语义：**新鲜记录定义测试全集，旧快照只补充仍存在测试的轨迹**。
- `_union_fresh_universe`：重复录制照常取轨迹并集（稳定性语义），
  但旧快照独有的测试一律丢弃；全量录制与分片发布满足同一不变量：
  `发布全集 == 当前校验全集`。
- 实现教训（已写入注释）：`_union_records` 会**就地修改** new 记录，
  必须先固定新鲜全集再过滤，否则过滤条件在被污染的对象上求值。

## 验证

- `test_full_recording_does_not_resurrect_deleted_tests`：
  旧快照 48（含幽灵），全量录制后全集 47。
- `test_repeat_recording_still_unions_existing_test_traces`：
  同 commit 重复录制的轨迹并集语义不变。
- 全套 120 tests passed, 1 skipped (PG)；ruff + mypy 全部通过。
