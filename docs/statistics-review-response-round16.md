# 第十六轮评审修复记录：表重建与重试后代的代际安全

## 1. 旧表仅追加列会写错列

问题：仅 `ALTER TABLE ADD COLUMN` 无法纠正旧主键与列序，位置插入会把
manifest_id 写进 blob_hash 列。修复：`_migrate` 现在**重建** trace_delta
为新主键表（manifest_id, commit_hash, test_id, blob_hash）并显式列名拷贝；
所有 delta INSERT 使用显式列名清单。
测试 `test_old_table_rebuild_preserves_column_mapping`。

## 2. 重试后代存在时仍成环

根因有两处：parent 分配没有可靠守卫（守卫行曾未落到函数体），以及
`SELECT changes()` 在无关写入后不可靠。修复：
- `_write_trace_delta` 开头 `if not newly_published: return`——重试直接
  返回，不改写 parent、不重置 checkpoint；
- 新发布判定**直接从 manifest 插入游标 `cur.rowcount` 读取**，不再用
  `SELECT changes()`。
测试 `test_retry_after_descendants_no_cycle`：m2 存在时重试 m1，
(parent, checkpoint) 完全不变。

## 验证

155 tests passed, 1 skipped (PG)；ruff + mypy 全部通过。
