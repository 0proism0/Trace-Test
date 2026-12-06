# 第五轮评审修复记录：生产审计生命周期 + 原子发布

第五轮的核心发现：**生产 CLI 审计（create/finalize 生命周期）与变异脚本
走的是两条路径，此前的训练验证只覆盖了脚本路径**。本轮修复了生产路径
及合并引入的回归。所有数字为修复后真实运行结果。

## 1. 生产审计产生 0 训练行（已修复）

根因：`create_audit` 在建行时写入 `recorded_at`（outcomes 之前），
`finalize_audit` 不更新它，训练标签窗口上界停留在创建时刻，当前结果
全被排除。修复：`finalize_audit` 将 `recorded_at` 更新为定稿时刻
（此时 outcomes 已写入，窗口 `[prediction_time, recorded_at]` 正确闭合）。
测试 `test_production_lifecycle_produces_training_rows`：用生产生命周期
在真实仓库上验证训练集非空。

## 2. pending 审计被当作零遗漏审计（已修复）

`audit_log.status`：`create_audit` 写 `pending`，`finalize_audit` 写
`finalized`；`audit_summary` 只统计 finalized。崩溃/中途退出的审计不再
进入 CP 分母。测试：`test_pending_audit_not_counted_as_clean`。

## 3. CLI --lazy 被忽略 + lazy 缺 as_of + 零覆盖测试丢失（已修复）

- `_resolve_selection` 现在转发 `lazy`、`recent_canaries`，并写入
  canary 历史（此前两个编辑在合并中丢失）。
- `nearest_snapshot_meta` 支持 `as_of`（与 eager 的快照时间检查一致）。
- 新表 `test_universe` 保存含零覆盖测试的全集；`all_tests` =
  trace_files ∪ test_universe，lazy 路径不再丢失从未产生轨迹的测试。
- PG 后端 `nearest_snapshot` 同步 as_of；`failing_tests_at` 在传 as_of
  时也必须做符号 base 解析（此前被跳过）。

## 4. canary 覆盖率同群口径（已修复）

`canary_coverage` 的分子现在是**当前全集 ∩ 历史抽查**，删除/无关测试
不计入——不再出现 200% 覆盖率。旧测试已更新为新语义。

## 5. 数值后备缺陷（已修复）

- `canary_detection_probability` 边界顺序修正：K=0 → 0；全部失败 → 1；
  抽得比不失败数多 → 1；超几何/log-gamma 后备不再 log(0) 崩溃。
  实测 `canary_detection_probability(10, 10, 1) == 1.0`。
- Wilson 召回下界：z 由 `statistics.NormalDist().inv_cdf(1 - alpha)`
  计算，非默认 alpha 不再被忽略。

## 验证

106 tests passed, 1 skipped (PG)；ruff + mypy 全部通过。

## TB 就绪状态（按评审结论，未夸大）

已具备：不可变审计身份、lazy 倒排索引原型、生产生命周期正确性。
仍是缺口（路线图的后续阶段，不在本轮声称完成）：
分块/流式录制器、分片的原子发布（当前分片在完整前即对选择可见）、
并发快照读改写合并的防丢更新、内容寻址 delta 表示、对象存储/Parquet、
整仓 Git/source 缓冲的流式化。
