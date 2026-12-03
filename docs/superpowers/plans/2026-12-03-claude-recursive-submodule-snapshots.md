# Claude Recursive Submodule Snapshots Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans and test-driven-development. 用户已指定递归下载子模块；在当前工作区增量实现，保留已有修改，不提交或推送。

**Goal:** Claude 快照包含主仓库目标 commit 及其递归子模块固定 commit 的源码，避免因普通子模块停止评测。

**Architecture:** 继续 clone --no-checkout 并导出 tracked blobs；从每个指定 commit 的 .gitmodules 取得 URL，从同一 tree 的 gitlink 取得固定 commit。显式队列递归下载并导出子模块，不运行目标仓库的 checkout filters/hooks。全部内容与模块身份一起进入 manifest，最终快照不含 .git 且只读复用。

**Tech Stack:** 现有 Python、Git subprocess、pytest；不新增依赖或 CLI 参数。

**Spec:** 本稿 Goal、Architecture、Global Constraints 是本次变更的完整规格。用户已选择完整递归源码，不采用跳过子模块或默认分支替代固定版本。

## Global Constraints

- 仅修改 evaluation/claude 的源码准备、快照元信息及相应文档和测试；不改 CodeSense 索引能力、共享下载器、评分、runner 的 gold 校验或 Claude 工具/记忆/模型设置。
- .gitmodules 决定地址，gitlink 决定 commit；禁止 --remote 或用子模块最新 HEAD 代替 pin。固定 commit 无法取得或 URL 声明无效时明确报准备错误，不发布部分快照。
- 只在准备阶段联网；缓存复用不联网，agent 查询仍只读且禁止网络工具。
- 复用现有整体 prepare_timeout；子模块命令均受剩余时间限制，同一 URL+commit 在一次准备中只下载一次。
- 不执行 checkout filters、项目脚本或 hooks；拒绝 ext/未知远程 helper 与 file 等本地传输。测试通过独立 clone seam 映射本地仓库，不放宽生产限制。
- 保留 tracked 路径、大小写碰撞、符号链接、LFS pointer 和只读检查；子模块路径不能越界、覆盖其他导出内容或包含 Git 元数据。
- 新 manifest 使用 schema_version=2 并记录子模块 path/url/commit；合法旧 v1 快照可继续复用，因为旧导出器从未发布含 gitlink 的快照。不自动覆盖已有缓存。
- benchmark 构建中的存在性检查针对构建源码；完整、同版本快照应通过 runner 的既有检查。保留该检查，不静默删除 gold 或改变评分分母。
- 所有 Python/测试在 codesearch 环境运行；不运行真实 Claude 或付费模型，不提交/推送。

## Review Focus

1. 子模块远端 HEAD 前进后，快照仍导出父 commit 记录的旧 pin。
2. 多级相对 URL、目标 commit 的 .gitmodules 与默认分支不同，不能读错版本。
3. 同一依赖多位置复用、整体超时、失败不发布，不能遗留可信的半成品。
4. 递归导出仍守住大小写、路径和 symlink 边界，解析 .gitmodules 不启用外部 include。
5. 新旧 manifest 复用、文件篡改、子模块身份元信息和 gold 路径可见性保持一致。

## Task 1: 固定版本递归导出

**Files:** `evaluation/claude/projects.py`、新增 `evaluation/claude/submodules.py`、`tests/unit/evaluation/test_claude_projects.py`。

- [x] 用本地两级仓库 fixture 写失败测试：根 clone 无 checkout；子模块 HEAD 已前进，但导出旧 pin；递归相对 URL 正确；缺 .gitmodules 或 clone 失败不发布。
- [x] 观察子模块尚不支持的预期失败。
- [x] 实现纯 URL/声明解析与受限 clone seam；_export 返回本层 gitlinks，队列逐层 clone/校验 commit/导出，复用本轮已下载 URL+commit。
- [x] 保留全树共用的大小写检查及最终边界检查，复跑源码准备测试。

## Task 2: 元信息、复用与 runner 契约

**Files:** `evaluation/claude/models.py`、`evaluation/claude/projects.py`、相应 projects/runner 测试。

- [x] 新增子模块身份 dataclass 和 SnapshotInfo 默认空元组，兼容现有构造调用。
- [x] 记录 manifest v2 与报告可序列化的 path/url/commit；复用验证支持旧 v1，拒绝损坏模块元信息或源码内容。
- [x] 覆盖同轮/跨轮复用不下载、子模块路径 gold 检查通过；不修改 runner 或共享评分逻辑。

## Task 3: 文档、审阅与验收

**Files:** `evaluation/claude/README.md`、`CHANGELOG.md`、本计划。

- [x] 更新递归固定版本准备与失败语义，说明 Git 下载权限只属于准备阶段。
- [x] 运行 Claude 聚焦测试、ruff check .、ruff format --check .、pytest；已知 CodeGraph 0.3 秒时序波动单列，不改评估来制造通过。
- [x] 做一次独立只读审阅，复现并修复重要问题后验证；记录实际结果，不调用真实模型，不提交或推送。


## 2026-12-03 实施结果

- 三项任务完成。Claude 源码准备按目标 commit 的 .gitmodules 解析 URL，按 gitlink 固定 commit 递归 clone/object 导出；不执行 checkout，也不修改 agent 的网络、工具、记忆或模型设置。
- SnapshotInfo.submodules 与 manifest v2 记录每个模块的 path/url/commit，合法旧 v1 继续复用。新 v2 缺少模块身份字段视为 snapshot_mismatch，不自动覆盖已有缓存。
- 独立只读审阅一次；发现的 v2 字段缺失、Unicode 规范等价路径和 Git 元数据别名问题，均先复现失败再修复。没有再次派复审，没有遗留已确认的重要问题。
- Claude 聚焦测试：83 passed。最终全仓 pytest：1621 passed，118 deselected，53 条依赖警告；允许测试临时绑定本地端口和检查进程。ruff check .、ruff format --check .、git diff --check 通过。
- 新增测试使用本地仓库和受控 clone seam，不接触真实远端或调用付费 Claude；没有实际重跑 benchmark。
- benchmark 构建中的 file/function 存在性针对构建时源码。相同 repo/commit 的完整快照应通过 runner 的 gold 路径校验，现有校验保留为准备结果不一致的兜底，不改变 gold、评分分母或跳过逻辑。
- 原有 CodeSense 索引范围任务的修改保留；本次仅修改 evaluation/claude、对应测试、文档及 CHANGELOG。未提交、未推送。

实现取舍：保留 no-checkout blob 导出，而非直接对子模块做工作区 checkout，以避免项目 filters/hooks 并保持 tracked-source 语义；用独立队列递归和本次 URL+commit 下载缓存控制重复工作。原有 prepare_timeout 继续约束各层 Git 命令，子模块下载超时仍报告 prepare_timeout，失败不发布半成品。
