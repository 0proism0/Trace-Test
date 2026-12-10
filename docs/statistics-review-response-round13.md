# 第十三轮评审修复记录：删除安全的 manifest 代际

本轮修复了 manifest/delta 的删除语义与测试套件阻断问题。

## 1. 测试套件阻断（fixture 污染）

`build_fixture_git.sh` 失败：被检入的 `app/auth.py` 含变异行
（`attempts > MAX_LOGIN_ATTEMPTS`），reg-03 变成空提交。
已恢复正确行并提交；fixture 历史重建通过。

## 2. manifest 保留已删除测试（已修复）

发布时先 `DELETE FROM trace_manifest WHERE commit_hash = ?`，再写入当前
记录——发布清单 == 发布全集，导出不再包含已删除测试。

## 3. delta 重构复活已删除测试（已修复）

- 新增**删除墓碑**：父清单有而当前没有的测试写入
  `trace_delta(commit, tid, '')`；重构时 `base.pop(tid)`。
- 检查点内容来自**不可变 `manifest_entries`**（每次发布写入完整清单），
  不再读会被覆盖的 `trace_manifest` 热表。
- 父代际按**创建顺序**引用（存 parent manifest_id），同 commit 重复发布
  不环、不自指；重构为迭代实现 + 环检测。

## 4. 检查点选择（已修复）

按 manifest 创建顺序计数（含自身修正），不再用字典序 commit 哈希比较。

## 5. ruff/mypy

pyarrow import 加 `type: ignore[import-not-found]`；UP028 用
`yield from` 根除。全部通过。

## 验证

150 tests passed, 1 skipped (PG)；ruff + mypy 全部通过。
回归测试：`test_manifest_and_delta_never_resurrect_deleted_tests`
（清单无幽灵 + 重构无幽灵 + 墓碑存在）、`test_repeated_publication_no_manifest_cycle`。

## 流程教训（写入 AGENTS.md）

本轮多次出现“编辑未命中但工具报告成功”的隐性失败：对重格式化文件
做字符串替换必须**读回验证**。以及一个隐蔽的 Python 语义坑：
无 FROM 的 SELECT 报“no such column”而不是语法错误——这类错误只在
真实运行中暴露，静态审查看不到。
