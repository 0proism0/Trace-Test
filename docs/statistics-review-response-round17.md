# 第十七轮评审修复记录：表重建、重试不可变性与冲突拒绝

## 1. 迁移真正重建 trace_delta

`_migrate` 不再只追加列：检测旧主键后**重建**为新主键表
`(manifest_id, test_id)` 并显式列名拷贝；delta INSERT 全部显式列名
（含墓碑），旧主键塌缩与位置写错列的问题消除。
测试 `test_old_table_rebuild_preserves_column_mapping`。

## 2. 重试不再改写不可变 manifest_entries

`_write_manifest_entries` 现在只在**真正新发布**时写入
（`cur.rowcount == 1` 直读 manifest 插入游标）。重试不重写历史内容。
此前评审指出的“重试把 m1 的条目改成 m2 的合并内容”已消除。
测试 `test_retry_after_descendants_no_cycle`（parent/checkpoint 不变）。

## 3. 重试携带冲突内容直接拒绝

发布前检查：manifest_id 已存在但 `test_universe_hash` 不同 →
`ValueError: retry with conflicting content`。
另修复了守卫实现细节：`mid` 的赋值顺序（普通赋值先于检查，
walrus 在元组中定义过晚会导致未绑定）。
