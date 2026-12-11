# 第十四轮评审修复记录：代际不可变性

## 问题：旧代际重构被新代际覆盖

`trace_delta` 原以 `(commit_hash, test_id)` 为键——m3 的 delta 会覆盖
m2 的 delta，重构 m2 时误应用 m3 的值：**最新重构正确，旧代际重构
不再不可变**。

## 修复

- `trace_delta` 主键改为 **`(manifest_id, test_id)`**（保留 commit_hash
  供参考）——代际标识不可变，后代永不覆盖前代。
- 重构的 delta 分支查询 `WHERE manifest_id = <节点代际>`。
- 检查点仍读不可变 `manifest_entries`。

## 验证

`test_older_generation_reconstruction_is_immutable`：m1(f)、m2(f∪g)、
m3(f∪g∪h) 三代际，m2 重构 == m2 自己的条目（不含 m3 的 h_helper），
m1 不含 h_helper。151 tests passing，ruff + mypy 全绿。

## 评审剩余关注项（明确未做，不夸大）

- 重试旧 manifest 选错父代际、环/缺父返回部分数据而非 fail-closed；
- 流式摄入的重复合并/稳定性/删除语义统一；
- 代际辅助函数与实际快照的连接；
- 对象存储并发写与陈旧导出键；
- blob GC 对历史 manifest_entries 的感知；
- worktree 回放/extractor 缓存/基线历史/L-BFGS 收敛报告；
- PostgreSQL 与新架构对齐。

这些是路线图的后续阶段，当前不声称完成。
