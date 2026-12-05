# 第二轮统计评审的修复记录

第二轮评审的 7 个问题全部成立。本轮的核心教训：第一轮的“泄漏已修复”
结论下早了——只限制了特征的时间下界，却没有把**当前运行自身的结果**
排除在截点之外。以下逐项说明修复与实测验证。所有数字为修复后真实
运行结果（fixture + 40 个变异提交）。

## 1. Clopper–Pearson 在全部审计有遗漏时崩溃（已修复）

原实现在 `misses == trials` 时对 `log(1-p)` 求值，`clopper_pearson_upper(1,1)`
抛出 `ValueError: math domain error`。修复：`misses >= trials` 直接返回
上界 1.0；二项 CDF 内部对 p 做 `1e-12` 截断防止 `log(0)`。
实测：`clopper_pearson_upper(1, 1) == 1.0`。
测试：`test_clopper_pearson_all_audits_with_misses_does_not_crash`。

## 2. 训练目标直接泄漏（已修复，实测验证）

问题：`_cmd_audit` 先 `put_outcomes`（记录于审计前）再 `put_audit`，
当前结果满足 `recorded_at < audited_at`，被预测运行自身的结果进入特征。
第一轮的 as_of 过滤只挡住了“审计之后”，挡不住“审计运行本身”。

修复：
- `audit_started_at = time.time()` 在**运行测试之前**捕获，作为
  `put_audit(recorded_at=...)` 的截点。当前结果写入时间必然 ≥ 该截点，
  因此严格排除在特征之外。
- `scripts/gen_mutation_data.py` 同样改为运行前取截点，并用新截点
  **重新生成了全部 40 个变异的训练数据**。

实测（评审同款检查）：第一个审计截点处 `fail_counts` 只含审计前的
基线记录（1 次运行、0 失败），不含当前运行结果。

## 3. Fisher 检验漏掉当前 HEAD 失败（已修复）

原因：`head_counts` 在 `put_outcomes` 之前查询，新 HEAD 上 `hf == 0`，
检验被直接跳过。修复：审计流程调整为**先写入当前结果，再计算
base/head 计数并做 Fisher 检验**。现在第一次审计新 HEAD 时，当前运行
的失败会正确进入 2x2 表的 head 侧。

## 4. Platt 校准不独立 + 行级切分（已修复）

原实现用同一批数据拟合校准参数并报告校准后 Brier，且按行切分可能把
同一次审计拆到训练与校准两侧。修复为**按审计（range）分组的时间有序
三段切分**：60% 训练基模型 → 20% 拟合 Platt → 20% 独立评估（既不参与
训练也不参与校准拟合）。报告的 Brier 是独立评估集上的数字。
实测：raw Brier 0.0244 → calibrated 0.0244（小校准集上 Platt 接近恒等，
如实标注；平均 P(fail) 8.4% vs 观测 1.9%，小样本下仍偏高）。

## 5. 全正样本训练停止学习（已修复）

`pos_weight = n_neg / n_pos` 在无负样本时为 0，梯度被全部归零，参数
恒为零、输出恒为 0.5。修复：`n_pos == 0 or n_neg == 0` 时 `pos_weight`
退化为 1.0。实测：全正样本训练后权重非零，P(x=20) = 0.997。
测试：`test_pos_weight_all_positive_training_still_learns`。

## 6. delta 继承被当作原始运行证据（已修复）

`put_snapshot` 新增 `executed` 参数：`None` = 全部为新执行；delta 继承
传 `executed=set()`；delta 合并传 `executed=set(fresh.tests)`。只有
真实执行过的测试才计入 `trace_runs`、`test_stability` 和 `outcomes`。
实测（对应评审的“空提交 delta”场景）：继承快照不再增加 trace_runs、
不增加 stability runs、不重复写 outcomes。
测试：`test_inherited_snapshot_is_not_execution_evidence`、
`test_partial_execution_subset`。

## 7. 未观测上界、canary 轮换、闭包措辞（已修复/已澄清）

- 未观测概率上界不再用全局 `max_runs`：按各测试自身运行次数计算，
  总体口径取**最保守的 min_runs**（运行次数少的测试不再得到过于乐观
  的数值），输出文案明确“per-test bounds vary”。
- `tbs audit` 增加 `--rotate-canaries`；文档明确：按天轮换只是恢复
  探索机会，**不保证样本不重叠**，检测概率需按无放回抽样的实际重叠
  情况计算，不能当作独立样本。
- 代码与输出中的 “importer closure” 全部改为 “importers (depth<=2)”，
  不再暗示这是经过证明的完整闭包。

## 修正后的 ML 数字（无泄漏、分组校准、清洁数据）

| τ | 选择率 | 召回率（无泄漏） |
|---|---|---|
| 0.5 | 30.5% | 84.2% |
| 0.2 | 37.7% | 100% |
| 0.1 | 43.4% | 100% |

与第一轮有泄漏的“24.7% 选择率换 100% 召回”相比，诚实的代价是
**约 38% 选择率**。召回数字不再引用任何含泄漏的旧结果；
`phase4-bootstrap.md` 中的旧表已标注作废。

## 验证

79 tests passed, 1 skipped (PG)；ruff check/format 与 mypy 全部通过。

## 与评审三阶段顺序的对照

1. 修复泄漏和计数 —— 本轮完成（#1–#6 及第一轮 #1）。
2. 重做分组实验 —— 校准与 walk-forward 已按审计分组；更大样本的
   分组实验待真实项目数据积累。
3. 风险—成本优化 —— 保持文档化（docs/math-notes.md），未实现。
