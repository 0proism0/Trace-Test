# 合并路线图首轮冲刺：审计身份 + 惰性选择原型

按“先数学与审计身份，再增量，最后分布式”的顺序，本轮实现了
Immediate first deliverables 中的全部 8 项。

## 1. 不可变审计身份（Part I #1）

- `audit_log` 新增 `base_commit` / `head_commit` / `policy_version` /
  `worktree_patch` 列（含旧库迁移）。工作区审计保存**原始 patch**——
  `base..HEAD` 无法重建历史工作区，现在可重建。
- 审计流程改为 `create_audit()`（运行前建行，含 prediction_time 截点）→
  执行 → `finalize_audit()`（写入遗漏分类）。
- `outcomes.audit_id`：标签归属由唯一审计 ID 决定，不再用
  commit 哈希 + 时间戳推断。同一 commit 并发/重复运行不再歧义。
- 快照新增 `snapshot_versions` 表：每次录制**追加不可变版本**，
  审计可引用固定版本（`snapshot_version_for(commit)`）。
- 训练/校准/评估按唯一 audit id 分组（上一轮已实现，本轮测试固定）。

## 2. 运行身份与完整性校验（Phase 0）

- 每次录制分配唯一 `run_id` 与独立目录 `.tbs/runs/<run_id>/`，
  xdist worker 各自写 part 文件，重试/并发不互相覆盖。
- **收集/轨迹对账**：完整运行时 `collect_test_ids()` 与收到的轨迹
  必须一致；缺失即抛错，不完整快照拒绝发布。
- `put_snapshot(complete=False)` 显式拒绝（有测试固定）。

## 3. 持久倒排索引 + 惰性选择原型（Phase 1 原型）

- 新表 `symbol_index (commit, file, symbol) -> 压缩测试集合` 和
  `dep_index (commit, dep) -> 测试集合`，录制时构建。
- `LazyCtx`：覆盖/符号/读依赖查询全部走 SQL；`all_tests` 走
  trace_files，**不反序列化整份 record_json**。
- 验证：
  - `test_lazy_matches_eager_selection`：4 个回归分支上 lazy/eager
    结果完全一致（旧新选择器等价门槛）。
  - `test_lazy_does_not_load_snapshot_json`：插桩计数证明 lazy 选择
    零次加载快照 JSON。
  - CLI `tbs select/run --lazy` 已接入。

## 4. canary 风险驱动（Part I #4）

- `canary_log` 记录每次抽查；`recent_canaries()` 提供近 7 天历史；
  引擎**优先抽取久未抽查的测试**，不足时再抽近期已抽查的。
- `canary_coverage()` 报告累计覆盖（抽查过的测试数 / 总测试数）。
- `canary_detection_probability`（超几何 SF，无数值溢出）与
  `minimum_canary_count`（二分反解目标检测概率）已就绪。

## 5. Fisher Holm 多重校正 + 标签修正（Part I #6）

- `holm_reject(p_values, alpha)`：p 值升序、阈值 alpha/(m-i+1)、
  步进停止。审计中多个 flaky 候选按 Holm 判定后再计为真实遗漏。
- `exclude_flaky_labels=False` 现在真正保留 flaky 失败为正样本
  （此前会被错误写成负样本）。
- `predict_proba` / Platt 使用 `scipy.special.expit`（无 SciPy 时
  退回稳定的手写实现）。

## 验证

102 tests passed, 1 skipped (PG)；ruff + mypy 全部通过。

## 与路线图的对应

| 路线图要求 | 状态 |
|---|---|
| 审计身份 / 标签归属 / 工作区 patch | ✅ 实现 + 测试 |
| 不完整快照拒绝 / 唯一 run 目录 / 对账 | ✅ 实现 + 测试 |
| 惰性选择不读整份快照 | ✅ 原型 + 零加载证明 |
| 持久倒排索引 | ✅ symbol_index + dep_index |
| canary 历史与风险驱动 | ✅ 实现 + 测试 |
| Holm / 标签 / expit | ✅ 实现 + 测试 |
| CP/Fisher/超几何数值稳定 | 前轮已完成，本轮测试固定 |
| 内容寻址 delta 存储、对象存储、TB 认证 | 后续阶段（路线图的 Phase 2+） |

**当前里程碑**：选择已能只读与当前 diff 相关的持久索引，
而不是加载整份历史——这是 TB 规模的核心前提。
