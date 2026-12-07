# 第八轮评审修复记录：恰好一次执行证据

第八轮的核心要求从“不重复”升级为“**每次真实执行恰好一条 outcome**”。
三个问题全部修复并有测试。

## 1. 分片 outcomes 完全缺失（已修复）

根因：`put_snapshot(publish=False)` 在 outcomes 插入前返回，而最终发布
又用 `executed=set()` 避免重复——两条路径合起来，真实执行从未留下
outcome。修复：outcomes 移到 publish 检查**之前**，作为真实执行证据
与发布解耦；最终发布 `executed=set()` 不重复。
测试 `test_shard_outcomes_recorded_exactly_once`：完整两片流程后，
恰好 47 条新 outcomes（每测试一条），不多不少。

## 2. replay 仍继承零自有结果审计的标签（已修复）

`_latest_outcomes` 的遗留回退现在与训练一致：限定 `audit_id IS NULL`。
测试 `test_replay_zero_owned_audit_inherits_nothing`：零自有结果的审计
在 replay 中拿到空标签集，不再继承他人失败。

## 3. 旧快照掩盖缺失的新鲜报告（已修复）

- 每片在合并**之前**先对账：收到的轨迹必须恰好等于本片选择的测试，
  缺失即拒绝（`test_shard_fresh_reconciliation_rejects_missing_reports`）。
- `put_snapshot` 只在 publish/全量路径与既有快照合并；pending 分片
  不再与旧快照 union——旧轨迹无法让不完整的新执行“看起来完整”。

## 验证

117 tests passed, 1 skipped (PG)；ruff + mypy 全部通过。

## 仍未实现（明确列出，不夸大）

pending 合并/发布的多写者串行化、过期 pending 计划清理、内容寻址
delta、对象存储/Parquet、L-BFGS 收敛状态的报告细化——路线图后续阶段。
