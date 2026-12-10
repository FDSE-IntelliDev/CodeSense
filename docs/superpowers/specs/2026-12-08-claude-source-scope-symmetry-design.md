# Claude 基线源码范围对称性（测试与忽略目录排除）及受控预算对照设计

> 日期：2026-12-08  
> 状态：已实现核心代码与单测（生产范围 `__prod` 快照隔离 + Manifest v3 + Runner 一致性校验 + 对比页策略告警）；待执行受控预算在线实验。  
> 关联文档：[Claude Code 搜索 baseline 设计](2026-11-10-claude-search-baseline-design.md)、[CodeSense 源码发现与索引范围策略](2026-12-02-git-submodule-support-design.md)、[统一 Token 消耗统计设计](2026-12-08-unified-token-usage-accounting-design.md)

---

## 1. 背景与问题证据

在审计 [claude-evaluation-taskflow-qwen3.7-1206.json](../../../evaluation/claude/outputs/claude-evaluation-taskflow-qwen3.7-1206.json) 的 16 条原生 `session.jsonl` 后，发现一处明确的**信息源不对称**：

| 对比维度 | CodeSense 索引范围（`codesense/source/scope.py`） | Claude Code 快照（`evaluation/claude/projects.py`） | 实际影响 |
| :--- | :--- | :--- | :--- |
| **默认忽略目录** | 排除 `vendor / _vendor / vendored / node_modules / .venv / venv / __pycache__ / .tox / .nox / .pytest_cache / .mypy_cache / .ruff_cache / .eggs / site-packages / build / dist / target / generated / test / tests`（允许 `.gitignore` 反向规则定向放行如 `!vendor/infogami/`） | 导出 Git tracked 全量文件（天然不含未跟踪 `.venv`/`__pycache__`，但**完整包含 Git tracked 的 `test/`、`tests/`、构建产物与未放行 `vendor/`**） | 信息范围不一致 |
| **测试文件** | `include_test_files=False` 时通过目录黑名单 + `is_test_source()` 完整排除测试源码 | **全部保留在工作目录内**；实测 7 / 16 题中 Claude 共调用 `Read` 读取 **15 次单元测试文件**（如 `test_affiliate_server.py`、`test_elf.py`），借测试用例反推生产函数职责与边界 | 评测声明 `include_test_files=False`，但 Claude 额外获得了单元测试作为“行为说明书” |
| **交互预算对照** | `codegen` 1 轮 / `ultra-codegen` 2 轮 | 默认 `MAX_TURNS = 100`，实测均值 **20.0 轮**（最高 35 轮） | 缺少低轮次受控对照点，无法直接绘制完整的“效果 × 预算 Pareto 曲线” |

---

## 2. 目标与非目标

### 目标

1. **源码可见性严格对称**：当 `include_test_files=False` 时，Claude 源码快照在导出阶段按与 CodeSense **完全一致的范围策略**排除测试文件、环境/缓存/构建目录以及未被 `.gitignore` 反向放行的 `vendor/` 目录。
2. **缓存与 Manifest 严格隔离**：避免含测试文件的旧快照与排除测试文件的新快照混淆复用；快照目录键与 `manifest` 显式记录 `source_scope_mode` 与 `include_test_files` 状态。
3. **支持受控预算阶梯实验**：利用现有 `MAX_TURNS` 流水线参数，规划标准的 `max_turns = 3 / 5 / 10 / 100` 对照方案，并区分“预算截断但仍返回部分结果”与“硬报错”，为 Pareto 曲线提供完整坐标点。

### 非目标

- 不放宽 Claude 现有的安全与隔离边界（仍保持 no-checkout blob 导出、只读快照、禁用 `Bash/WebSearch/WebFetch/Write/Edit/MCP`、关闭自动记忆）。
- 不修改 CodeSense 索引范围规则（`codesense/source/scope.py` 作为单一事实来源直接被复用，不复制两份黑名单）。
- 不修改现有评分公式（`evaluation/retrieval_metrics.py`）。

---

## 3. 详细设计

### 3.1 复用 `codesense/source` 过滤规则导出生产快照（`evaluation/claude/projects.py`）

为什么选择**快照导出阶段直接不物化**，而非仅靠 Claude `--settings` 的 `permissions.deny` 或 Prompt 禁止？
1. **彻底防绕过**：`Grep`、`Glob` 与 `Read` 在物理磁盘上看不到测试文件，既不会漏进 `Grep` 搜索命中列表（防止被测试文件名剧透），也杜绝任何工具绕过或规则语法漂移。
2. **完全可审计**：导出的文件清单与摘要直接写入快照 `manifest`，可通过单测与磁盘目录 100% 验证“零测试文件、零 `.venv`/构建目录”。

#### 过滤判定规则（与 `codesense/source/scope.py` 单一事实来源对齐）

- 新增显式构造参数注入：`ClaudeProjectManager(..., include_test_files: bool = False)`（由 `scripts/evaluate_claude.py` 的 `INCLUDE_TEST_FILES` 一路透传，与 `ClaudeRunner.include_test_files` 强制一致校验）。
- 导出阶段判定流程：
  1. **当 `include_test_files=True`**：保持现有“导出全部 Git tracked 文件（含递归固定版本子模块）”行为不变，向后兼容。
  2. **当 `include_test_files=False`（默认严格生产对照模式）**：
     - 复用 `codesense/source/scope.py` 的共享默认排除目录规则与项目 `.gitignore` 反向放行语义（确保 `internetarchive/openlibrary` 的 `!vendor/infogami/` 子模块照常保留，与 CodeSense 完全一致！）；
     - 同时对候选相对路径调用 `codesense/lang/paths.py::is_test_source(path)`，排除所有语言专属测试文件（如 `test_*.py`、`*_test.py`、`src/test/**`、`*Test.java`）；
     - 被排除路径记录汇总计数 `excluded_counts: {"test": ..., "default_excluded": ...}` 到快照 `manifest`（不逐条刷屏），便于核对排除规模。
- **关键保护**：在 `ClaudeRunner` 启动阶段已有的 `gold_problems()` 检查仍然保留——因为主 gold 本身已排除测试文件，任何被误排的生产文件都会在跑第一个 query 前立刻暴露，绝不静默丢 gold。

### 3.2 快照缓存键与 Manifest v3 隔离

为防止同一 `(repo, base_commit)` 在 `include_test_files=False` 与 `True` 之间误复用同一份目录：

- **目录命名**：
  - `include_test_files=True`：沿用 `<owner>__<repo>__<full_commit>`（可继续无痛复用已有历史快照）；
  - `include_test_files=False`：使用独立后缀 `<owner>__<repo>__<full_commit>__prod`（或由 `scope_tag = "prod" if not include_test_files else "all"` 决定），物理隔离两套只读快照。
- **Manifest 升级（`schema_version = 3`，兼容旧 `v1`/`v2` 只读校验）**：
  - 新增字段：
    - `"include_test_files": bool`
    - `"source_scope_policy": "codesense-default:2"`（`include_test_files=False` 时）或 `"git-tracked-all"`（`True` 时）
    - `"excluded_file_counts": {"test": ..., "default_excluded": ...}`
  - 复用校验：请求 `include_test_files=False` 时，若目标快照 manifest 中 `include_test_files != False` 或缺失该字段，一律拒绝复用并报 `snapshot_mismatch`。
- **报告元数据**：`report["config"]` 与 `report["snapshots"]` 同步记录 `source_scope_policy` 与 `excluded_file_counts`，供多报告对比 Viewer 做可比性检查（当一份报告允许读测试文件而另一份禁止时，对比页给出清晰提示）。

### 3.3 受控预算阶梯实验设计（支撑 Pareto 曲线）

在统一生产源码快照（`include_test_files=False`）下，规划 4 档 `MAX_TURNS` 受控实验：

| 档位 | `MAX_TURNS` | 预期定位 | 论文作用 |
| :--- | :---: | :--- | :--- |
| **Ultra-low** | `3` | 对标 CodeSense `ultra-codegen`（2 轮 + 64ms 探针） | 验证同等极低交互预算下，无索引 Agent（只能 1–2 次 Grep + 1 次输出）的效果断崖 |
| **Low** | `5` | 对标 CodeSense + Snippet Rerank（3 轮） | 对比低预算区间的 Recall / MRR / Token 性价比 |
| **Medium** | `10` | 中等探索预算 | 绘制中间拐点，观察边际收益递减 |
| **Unbounded** | `100` | 全量 Agent 上界（实测均 ~20 轮） | 给出无约束全量读盘 Agent 的性能天花板与真实 Token 成本 |

> **工程细节注意**：当前 Claude CLI 触发 `error_max_turns` 时会直接退出且不产出 `structured_output`，导致记为 `budget_exceeded` 错误。在论文受控实验说明中需如实区分两项指标：**① `budget_completion_rate`（预算内成功产出结果的完成率）** 与 **② 已完成题的平均质量**，必要时也可在 `prompt` 中仅告知当前可用工具轮次上限（不泄露任何 gold），验证模型在紧预算下提前收口的能力。

---

## 4. 验收标准

1. **本地离线 Fixture 回归**：
   - 构造含 `src/app.py`、`tests/test_app.py`、`src/test_helper.py`、`vendor/third_party/x.py`、`.gitignore`（含 `!vendor/infogami/`）及 `vendor/infogami/core.py` 子模块的本地 Git 仓库；
   - 验证 `include_test_files=False` 导出结果：**精确包含** `src/app.py` 与 `vendor/infogami/core.py`，**精确排除** `tests/test_app.py`、`src/test_helper.py` 与 `vendor/third_party/x.py`；
   - 验证 `include_test_files=True` 保留全部 tracked 文件且目录缓存互不覆盖；
   - 验证 `ClaudeProjectManager.include_test_files != ClaudeRunner.include_test_files` 时启动前快速失败抛 `ValueError`。
2. **既有任务兼容性**：在 OpenLibrary / Ansible / Qutebrowser 真实快照上，所有 TaskFlow v3 的 16 条主 gold 文件在 `prod` 快照中 100% 可见（`gold_problems` 无新增生产文件缺失）。
3. **质量门禁**：Claude 全套单测、`ruff check .`、`ruff format --check .` 全通过。
