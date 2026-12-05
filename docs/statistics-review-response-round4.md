# 第四轮评审修复记录（统计 + 性能）

第四轮包含统计正确性与性能分析两部分。处理原则与评审一致：
**先修正确性与统计效率，再修计算效率；不换语言。**

## A. 统计正确性

### 1. 变异脚本缺基线快照（已修复）

脚本现在先检查基线快照，没有则自动全量录制。训练集为 0 但脚本
显示成功的问题消失。弱断言（isinstance(X, list)）替换为真实集成测试
`test_dataset_is_actually_nonempty`：真实跑两次审计并断言训练集非空、
含正样本。

### 2. 实验数字的可复现性（已澄清 + 加不确定度）

两轮数字不同的原因：flaky 测试在每次数据重新生成时结果不同，训练
标签分布随之变化。这不是错误，而是必须报告的不确定性。现在 `tbs train`
在曲线的每一行输出**召回率的 95% 单侧下界**（Clopper–Pearson / Wilson）：

```
0.2   29.3%   85.7% (lower bound 72%)
0.05  70.3%   97.1% (lower bound 87%)
```

评审的提醒完全正确：36/36 全捕获的召回下界也只有约 92–93%，任何
单次实验的 100% 都不能宣称普遍召回。

### 3. 工作区 Fisher 比较同一批结果（已修复）

工作区审计时 base 与 head 常为同一 commit，原实现两组计数相同，
永远检不出回归。修复：
- `base_counts = outcome_counts_at(commit, as_of=audit_started_at)`
  —— 只含本次运行**之前**的历史；
- `head_counts` 直接来自当前运行记录（不重复计数）。
现在即使 base/head 同一 commit，前后两组也可区分。

### 4. 其余统计项

- **审计身份**：训练/校准分组改用唯一 `audit_log.id`（meta 为
  `audit:<id>`），不再用 range 字符串。
- **skipped 标签**：outcome 为 skipped 的行直接排除，不再当负样本。
- **少量审计组**：< 6 组时跳过 Platt 校准并明确输出 "UNCALIBRATED"，
  不做假独立校准。
- **PostgreSQL as_of**：`failing_tests_at` 在 PG 后端也支持 as_of +
  repo 符号解析，与 SQLite 一致。
- **校准偏差**：校准后平均 P(fail) 仍可能高于观测频率（小校准集），
  报告如实标注，不做过度解读。

## B. 数值稳定性（性能分析 #3）

| 函数 | 修复 |
|---|---|
| `clopper_pearson_upper` | 优先 `scipy.special.betaincinv`（O(1)、稳定）；零依赖后备保留 |
| `fisher_exact_greater` | 优先 `scipy.stats.fisher_exact`；纯 Python 后备保留 |
| `unseen_probability_bound` | `-expm1(log(alpha)/n)`，消除大 n 相消误差 |
| `canary_detection_probability` | scipy 超几何 SF / log-gamma 后备，不再构造巨大组合数；与 `minimum_canary_count` 去重合并 |
| `recall_lower_bound` | 新增（CP 下界 / Wilson 后备） |

## C. 计算性能（不换语言）

### 1. 模型训练：NumPy + L-BFGS（性能分析 #1）

`LogisticModel.fit` 优先走 NumPy 向量化 + `scipy.optimize.minimize
(L-BFGS-B, 解析梯度)`；无 SciPy 用向量化 GD；无 NumPy 退回纯 Python。
数学目标完全一致（加权交叉熵 + L2）。

### 2. 数据集构建（性能分析 #2）

- 历史失败计数**增量构建**：outcomes 按时间排序单次扫描，指针随审计
  推进，不再每个审计全量聚合；
- FeatureExtractor 按 (base, head) **缓存**（diff/快照只算一次）；
- walk-forward 预计算 `range -> position`，消除 O(NR) 的 `ranges.index`。

### 3. 实测（fixture，1880 对样本）

总训练时间 **6.6 s**（此前 profiler 报告 18.99 s），其中包含 git 等
系统开销；L-BFGS 的拟合本身为毫秒级。**没有换 Go/Rust**——标量循环
移入原生代码后，语言本身不再是瓶颈。

## D. 验证

92 tests passed, 1 skipped (PG)；ruff + mypy 全部通过。
