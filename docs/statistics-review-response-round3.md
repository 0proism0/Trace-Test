# 第三轮统计评审的修复记录

第三轮评审的 6 个问题全部成立，主要源自远端并行修改引入的回归。
逐项修复如下，所有数字为修复后真实运行结果。

## 1. 正常 CLI 审计进不了训练集（已修复）

`build_dataset` 只读 `prediction_time IS NOT NULL`，但 `put_audit()`
没有该参数；生成脚本传 `prediction_time=` 直接 TypeError。

修复：
- `put_audit` 增加 `prediction_time` 参数并写入 `audit_log`；
- `_migrate` 为旧数据库补 `prediction_time`（和 `flaky_missed_json`）列；
- `_cmd_audit` 传 `prediction_time=audit_started_at`（运行前截点）；
- **语义分离**：`recorded_at` = 审计记录写入时刻（运行后，默认），
  `prediction_time` = 运行前特征截点。标签窗口为
  `[prediction_time, recorded_at]`，二者不能相同（否则标签为空）。
- 用修复后的管线**重新生成了 40 个变异提交**（1,880 对样本入库）。

## 2. Fisher 当前结果计两次（已修复）

当前结果先写入数据库，`head_counts` 已包含它，却又手动 `hf += 1`。
评审给出的反例：(1,0) p=0.059 不显著 vs (2,0) p=0.004 显著——双重
计数足以翻转遗漏分类。修复：删除手动累加，`head_counts` 只来自
数据库（写入后查询，恰好包含一次当前运行）。
测试：`test_fisher_head_counts_not_double_counted`。

## 3. 当前失败可自我标记（已修复）

`flaky_tests()` / `failing_tests_at()` 在写入当前结果后无截点查询，
新失败可能把自己标成 flaky 或 pre-existing 而被错误排除。
修复：两者都加 `as_of=audit_started_at`（运行前截点），当前结果
不参与自我标签判定。测试：`test_current_failure_cannot_self_label`。

## 4. Platt raw 与 calibrated 相同（已修复）

`raw_eval` 在 `base.calibration` 启用后才计算，两边都是校准后预测。
修复顺序：先算 `raw_eval`（未校准）→ 拟合 Platt → 再算 `cal_eval`。
实测现在真正不同：**Brier 0.1537 → 0.0321**，mean P(fail)
0.278 → 0.097（观测 0.019，小样本仍偏高，如实标注）。

## 5. 符号 base 当作 commit 哈希（已修复）

`failing_tests_at("main")` 不传 repo 时按哈希查 outcomes 表返回空。
修复：features.py、replay.py、gen_mutation_data.py 的调用点全部传
`repo=`，经 `rev-list` 把符号引用解析为哈希。
测试：`test_symbolic_base_resolved_with_repo`（无 repo 返回空、
有 repo 正确命中，两种行为都固定下来）。

## 修正后的 ML 数字（prediction_time 管线 + 清洁数据）

| τ | 选择率 | 召回率 |
|---|---|---|
| 0.5 | 25.3% | 80.0% |
| 0.2 | 29.3% | 85.7% |
| 0.1 | 50.7% | 91.4% |
| 0.05 | 70.4% | 97.1% |

上限 97.1%（一个留出正样本始终未被选中）——不再引用任何含泄漏或
重复计数的旧结果。

## 验证

89 tests passed, 1 skipped (PG)；ruff + mypy 全部通过。

## 流程反思（写入文档）

三轮评审暴露同一个模式：**合并并行修改后缺少端到端复现验证**
（训练集为空、生成脚本报错这类问题，跑一次 `tbs train` 就能发现）。
此后每轮统计相关修改的验收标准固定为：
`gen_mutation_data → tbs train → 检查训练集行数 > 0 且 raw ≠ calibrated`。
