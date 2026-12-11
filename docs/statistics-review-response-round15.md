# 第十五轮评审修复记录：旧库迁移与重试代际安全

## 1. 旧三列 trace_delta 迁移

`_migrate` 现在检测 `trace_delta` 是否缺 `manifest_id` 列，缺则
`ALTER TABLE ADD COLUMN` 并回填 `manifest_id = commit_hash`。
旧库打开后能正常发布（不再报 4 values supplied）。
测试：`test_old_three_column_delta_schema_migrates`。

## 2. 重试旧 manifest 不再成环

`_write_trace_delta` 只在**真正新发布**时分配 parent：
`SELECT changes() == 1` 判定 manifest 是否本次新插入；重试（OR IGNORE
未插入）直接返回，不改写 parent，也不重置 checkpoint。
测试 `test_retry_does_not_create_lineage_cycle`：重试前后
(parent, is_checkpoint) 完全不变。

## 验证

153 tests passed, 1 skipped (PG)；ruff + mypy 全部通过。
