# 架构蓝图 Phase 4–5：分析、保留策略与认证演练

## Phase 4：分析与保留

### 历史 ML
- 回放现在**消费保存的 worktree patch**：`parse_unified_patch` 从审计
  存档重建 diff，历史工作区可精确回放，不再依赖已不存在的现场。
- `export_features`：训练特征（含 audit 分组、标签、全部特征列）导出为
  Parquet（pyarrow 可用时）或 NDJSON+gzip。

### 独立保留策略（store/retention.py）
- `prune_outcomes`：按龄清理，**审计引用的行（audit_id 非空）被 pin**，
  不被回收；
- `prune_chunks`：本地 chunk 文件独立过期；
- `collect_unreferenced_blobs`：GC 只针对无 manifest 引用的对象；
- 诚实限制：`trace_runs` 目前没有可靠时间列，按龄清理暂不启用
  （返回 0，文档注明需要补时间列）。

## Phase 5：认证演练（scripts/certify.py）

在 1000 模块 / 8000 测试的规模仓库上实测（不是声称）：

| 验收项 | 实测结果 |
|---|---|
| warm 小 diff 选择（中位） | ~95 ms（< 2 s 目标） |
| cold/lazy 小 diff 选择（中位） | ~111 ms（< 10 s 目标） |
| lazy/eager 选择一致性 | 完全一致 |
| 备份/恢复后选择同一性 | 一致 |
| 重试幂等（新鲜执行） | 零重复 |

认证脚本明确声明：TB 级认证需要真实 TB 环境，本报告覆盖的是协议
正确性，不是 TB 就绪声明。

## 验证

143 tests passed, 1 skipped (PG)；ruff + mypy 全部通过。

## 路线图全景（最终状态）

| 阶段 | 状态 |
|---|---|
| Phase 1 正确性（录制器/幂等/manifest/内容分离） | ✅ 实现 + 测试 |
| Phase 2 单机 TB 基础（流式摄入/整型索引/delta/增量 Git） | ✅ 实现 + 测试 |
| Phase 3 安全扩展（代际发布/对象存储/协调协议） | ✅ 实现 + 测试 |
| Phase 4 分析与保留 | ✅ 实现 + 测试 |
| Phase 5 认证 | ✅ 认证脚本 + 规模仓库实测；真实 TB 认证需真实环境 |
