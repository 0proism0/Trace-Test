# 第六轮评审修复记录：标签归属与快照完整性

第六轮的两个根本要求现已实现并有测试固定：

## 1. 每条训练标签唯一归属一个审计（已修复）

- `build_dataset`：标签查询改为 **`WHERE outcomes.audit_id = <当前审计>`**；
  仅对 audit_id 缺失的历史数据回退时间窗。同一 commit 的并发/重复审计
  不再互串标签。`replay` 的 `_latest_outcomes` 同样支持 audit_id。
- 测试 `test_concurrent_audits_labels_do_not_contaminate`：同一 commit
  两次审计（一过一败），`audit:1 -> 0`、`audit:2 -> 1`，与评审的
  期望完全一致。

## 2. 快照逻辑完整后才可选择（已修复）

- `put_snapshot(publish=False)`：分片只写不可变制品与真实运行证据，
  **不写可选择视图与索引**。
- 新表 `pending_snapshots` 累计分片；`tbs record --shard K/N` 在全部 N
  个分片到齐后合并发布，此前 `nearest_snapshot` 看不到部分快照。
- 测试 `test_shards_invisible_until_complete`：第一片 pending、第二片
  到齐才发布完整 47 测试快照。

## 3. lazy as_of 转发（已修复）

`select(lazy=True)` 现在把 `as_of` 传给 `nearest_snapshot_meta`。
测试用 spy 固定：`lazy snapshot lookup kwargs` 中 `as_of=123.0`。

## 4. canary 输入校验恢复（已修复）

非法输入（f>n、n<0、k>n）重新抛 `ValueError`，不再返回伪概率。

## 5. 其余架构项（本轮处理）

- 训练与回放优先使用审计保存的**不可变 base/head**，不再从 range
  字符串重建；`failing_tests_at` 调用点全部带 repo。
- 录制器现在检查 **pytest 返回码**（0/1 合法；2/3/4 拒绝），
  collection 失败抛错；xdist 参数不再绕过收集/轨迹对账
  （只有显式 nodeid 过滤才跳过全量对账）。

## 验证

110 tests passed, 1 skipped (PG)；ruff + mypy 全部通过。

## 明确未实现（不夸大）

流式录制、内容寻址 delta、对象存储/Parquet、并发快照合并的防丢更新、
PG 后端完整对齐——仍是路线图后续阶段。
