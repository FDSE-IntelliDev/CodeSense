# CodeGraph Shared Projects Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans in the current checkout. Steps use checkbox syntax for tracking.

**Goal:** CodeGraph 与 CodeSense 共用 evaluation/projects 的 repo/commit 源码缓存，缺失时 clone，原生索引独立放在项目的 .codegraph/。

**Architecture:** 继续复用 resolve_repo；CodeGraphIndexManager 的源码根改为可配置的 evaluation 内 projects 根，元数据移至 CodeGraph 数据根内 .metadata/。报告与 raw 仍在 CodeGraph outputs 内。

**Tech Stack:** Python、原生 CodeGraph CLI、Git、pytest、ruff。

**Spec:** [baseline spec](../specs/2026-11-01-codegraph-search-baseline-design.md)，2026-11-02 用户确认共用源码并允许项目内 .codegraph/。

## Global Constraints

- 共享完整 repo/base_commit 身份；已有缓存不切换 HEAD、不覆盖脏源码，不存在才 clone。
- CodeSense .indexes 不改写；CodeGraph 适配记录和输出仍留在 evaluation/codegraph/。
- 原生 .codegraph 与数据库解析路径均须在目标项目内，保留拒绝外部符号链接的检查。
- 搜索协议、计时边界、评分保持不变；保留用户当前 OUTPUT 设置。
- 当前 dev 工作区原地修改，保留其他脏文件，不暂存或提交，不迁移或删除旧缓存。

## Review Focus

- 相同 repo/commit 的已有缓存只 init 一次，后续复用，无额外 clone。
- 缺失缓存通过既有 resolve_repo clone 到共享 projects，HEAD 匹配。
- 源码变更/HEAD 不匹配拒绝准备；CodeSense 索引内容保持不变。
- 外部 checkout/数据库符号链接继续拒绝；元数据与输出不进入共享 projects。

## Task 1: 共享源码与独立索引记录

**Files:** scripts/evaluate_codegraph.py、evaluation/codegraph/index.py、.gitignore；相关 CodeGraph tests 与项目文档。

**Interfaces:** CodeGraphIndexManager(adapter, *, data_root, projects_dir, expected_version) 签名保持，projects_dir 须在 data_root.parent 对应的 evaluation 根内。元数据路径为 data_root/.metadata/<checkout_name>.json。

- [x] Step 1: 更新共享目录 fixture，覆盖已有缓存、缺失缓存、HEAD 不匹配和 CodeSense 索引不变；运行 targeted pytest 确认 RED。
- [x] Step 2: 实现共享根校验、默认路径和元数据归属；不改 repo_cache 公共行为。
- [x] Step 3: 运行 CodeGraph、repo_cache 和入口测试，确认 GREEN；核对保留的 OUTPUT。
- [x] Step 4: 同步 spec/README/architecture/handoff/TODO/changelog，真实 CLI 小 fixture 验证共享缓存和复用，不跑完整 benchmark。
- [x] Step 5: ruff check .、ruff format --check .、pytest、git diff --check；独立审阅后修复重要问题。无 Git 提交。


## 验收记录（2026-11-02）

- 真实 CodeGraph 1.6.2 在共享源码 fixture 上完成命中、零命中及跨 manager 索引复用，tracked 源码无变化；完整 benchmark 未运行。
- 独立只读审阅未发现重要 bug。
- ruff check .、ruff format --check .、git diff --check 通过；串行全仓 pytest 为 1090 passed、43 deselected、48 个现有 tree_sitter 警告。
- 初次全仓与真实 CLI 初始化并行时，一项假 CLI 的 2 秒启动超时；该用例单独重跑与最终串行全仓均通过，未放宽测试或生产超时。
- 保留用户当前 OUTPUT 与全部旧缓存；未暂存或提交。
