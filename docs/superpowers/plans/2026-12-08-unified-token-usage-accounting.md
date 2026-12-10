# CodeSense 与 Claude Code 统一 Token 消耗统计与 Viewer 展示实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking. 配套设计文档见 [2026-12-08-unified-token-usage-accounting-design.md](../specs/2026-12-08-unified-token-usage-accounting-design.md)。已获用户授权实施；不自动提交或推送。

**Goal:** 建立横跨 CodeSense（OpenAI 兼容端点）、Claude Code（Anthropic Messages 端点）与零 LLM 基线（`lexical` / `codegraph-search`）的统一 Token 消耗统计与展示体系：
1. 新增 `codesense/llm/usage.py`，实现双协议归一化至四互斥原子桶的 `token-usage:1` 契约、单 query `UsageTracker`（`ContextVar` + 显式注入）与展示折算函数；
2. 接入 CodeSense 全部 4 个 LLM 调用点（`brief.py`、`compiler.py`、`codegen.py`、`judge.py`）、`codesense/search.py` 与 `scripts/evaluation.py`，完整记录正常调用、repair、judge 及失败降级前的全部请求；
3. 对齐 `evaluation/claude/runner.py`（Anthropic 归一化 + `session.jsonl` 精确 API 请求计数）与 `evaluation/codegraph/runner.py`（真实零消耗标记）；
4. 在 `evaluation/retrieval_report.py` 新增 `summary[route]["token_usage"]` 聚合，并在 `evaluation/viewer/reports.py` 实现旧版 Claude 报告的离线内存无损补算；
5. 升级 `evaluation/viewer/runtime.py`、`live.py`、`comparison.py`，在单 query 与顶部汇总表提供**折叠态折算总消耗 + 展开箭头（`Input / Cached / Output / 原始累计 / 轮次 / stages`）**。

**Architecture:** 严格遵守 `ARCHITECTURE.md`：`codesense/ql/` 零改动且保持纯标准库（由 `tests/contract/test_ql_isolation.py` 强制门禁）；Token 归一化与采集留在 `codesense/llm/` 与 `codesense/search.py`；报告汇总与 Viewer 渲染留在 `evaluation/`；落盘 JSON 仅存纯净原始原子桶，展示折算系数（默认 `1.25× write / 0.10× read`）仅用于展示层计算。

**Tech Stack:** Python >=3.10（conda `codesearch`）、标准库 `contextvars`/`dataclasses`、`pytest`、`ruff`、Node.js（用于 Viewer JS 渲染单测）。

**实施结果（2026-12-08）：** 六项任务已完成，独立审查发现的失败成本丢失问题已修复并增加 8 项回归测试。Ruff、格式与 QL 隔离门禁通过；全仓 2035 passed、4 项既有失败、118 slow deselected。4 项失败为 CodeGraph 0.3s 启动超时及 query_viewer / evaluate_codegraph / mine_trace_queries 的手动路径默认值断言，保留用户运行设置。历史 Claude 16/16 条记录补算均值约 70,777，旧 CodeSense 64 条 runtime 缺失记录保持未知；未提交或推送。

**增量同步验收：** 新增 §5.3 与 Tasks 7–9 已实现，补充 11 项测试，相关回归 59 项通过。
独立审查问题已修复；Ruff、格式、QL 隔离通过，全仓 2047 passed、3 项既有手动路径断言失败、
118 slow deselected，CodeGraph 超时测试本轮通过。旧 Claude 命中数补算为文件 31 / 函数 20 / 类 12，
历史文件及 QL 代码哈希未变；未提交或推送。

---

## Global Constraints

- 运行命令前先激活 conda 环境 `codesearch`。
- `codesense/ql/` 不做任何修改；每次修改后必须通过 `pytest tests/contract/test_ql_isolation.py`。
- 绝不向日志、报告或异常中写入 `CODESENSE_API_KEY`、请求头或 Prompt/源码正文。
- 严格区分**真实零消耗**（`protocol="none"`, `llm_calls=0`, 原子桶 `0`）与**缺失未上报**（`usage_available=False`, 原子桶 `None`），绝不把缺失按 `0` 填充或稀释汇总均值。
- **不隐藏失败/修复成本**：无论 `brief` schema 修复、`codegen` 静态/运行期修复还是路线降级到 `lexical`，所有已发出的 HTTP LLM 请求必须完整计入当前 query 的 `token_usage` 与 `llm_calls`。
- 保留既有 `runtime.usage` / `runtime.model_usage` 与 `Agent runtime` 渲染兼容，不破坏 `tests/unit/evaluation/test_claude_viewer_runtime.py` 等既有测试。
- 严格 TDD：每个 Task 先写失败测试并运行确认失败，再最小实现直至绿灯；全部完成后执行 `ruff check .`、`ruff format --check .` 与全套相关测试。
- 仅在用户授权实施并完成验收后更新 `CHANGELOG.md`；未获授权不提交或推送。

---

## 文件与职责清单

| 文件 | 操作与职责 |
| :--- | :--- |
| `codesense/llm/usage.py` | **新建**：`TOKEN_USAGE_SCHEMA`、`DEFAULT_CACHE_WRITE_WEIGHT`、`DEFAULT_CACHE_READ_WEIGHT`、`TokenUsageRecord`、`UsageTracker`、`track_usage`、`record_active_openai_usage`、`normalize_openai_usage`、`normalize_anthropic_usage`、`zero_token_usage`、`effective_token_count`、`extract_token_usage`。 |
| `codesense/llm/__init__.py` | 导出 `usage.py` 公共符号。 |
| `codesense/llm/brief.py`、`compiler.py`、`codegen.py`、`judge.py` | 各构造器支持可选 `usage_tracker: UsageTracker | None = None`；`_ask()` 拿到 `response.json()` 后立刻调用 `record_active_openai_usage(stage, body.get("usage"), model=...)`（先于结果校验，确保失败与修复均记账）。 |
| `codesense/search.py` | `SearchResult` 新增可选 `runtime: dict[str, object] | None = None`；`search()` 全程用 `with track_usage() as tracker:` 包裹，汇总本次查询全部 LLM 阶段及降级前消耗并写入 `SearchResult.runtime`。 |
| `scripts/evaluation.py` | 透传 `result.runtime` 至 `route_result["runtime"]`（补充 `wall_elapsed_ms`）。 |
| `evaluation/claude/runner.py` | `_count_session_api_calls()` 统计 `session.jsonl` 唯一 API `message.id` 数（缺失回退 `num_turns`）；`_runtime()` 写入 `token_usage`（保留原有 `usage`/`model_usage`）。 |
| `evaluation/codegraph/runner.py` | 为 `codegraph-search` 写入 `zero_token_usage()` 的 `runtime`，明确标识零 LLM 消耗。 |
| `evaluation/retrieval_report.py` | `_summarize()` 新增 `summary[route]["token_usage"]`（`completed` 均值/中位/P95/总计 + `all_executed_sum`）。 |
| `evaluation/viewer/reports.py` | 新增 `complete_saved_token_usage()`，为历史 Claude 报告在内存加载时无损补算 `runtime.token_usage` 与 `summary[route]["token_usage"]`，不改写磁盘文件。 |
| `evaluation/viewer/runtime.py`、`live.py`、`comparison.py` | 新增可展开 `<details>` 折算 Token 单元格组件（折叠态显示折算总消耗，展开态显示 `Input / Cached / Output / 原始累计 / 轮次 / stages`），接入单 query 卡片与顶部总体对比表。 |
| `tests/unit/llm/test_usage.py`（新建）及 `tests/unit/test_search.py`、`tests/unit/evaluation/test_claude_runner.py`、`tests/unit/evaluation/test_claude_viewer_runtime.py`、`tests/unit/evaluation/test_viewer_summary.py` 等 | 补齐双协议归一化、失败/修复归账、报告聚合、旧报告离线补算与 Node JS 折叠/展开渲染单测。 |

依赖顺序：Task 1 → Task 2 → Task 3 → Task 4 → Task 5 → Task 6。

---

## Task 1：统一 Token 归一化与 `UsageTracker`（`codesense/llm/usage.py`）

**Files:** Create `codesense/llm/usage.py`, `tests/unit/llm/test_usage.py`; Modify `codesense/llm/__init__.py`。

**Interfaces & Exact Semantics:**
- `normalize_openai_usage(raw, *, calls=1)`：
  - 读取 `prompt_tokens`/`input_tokens`、`completion_tokens`/`output_tokens`、`prompt_tokens_details.cached_tokens`、`prompt_tokens_details.cache_creation_input_tokens`、`completion_tokens_details.reasoning_tokens`；
  - `uncached_input_tokens = max(0, prompt - cache_read - cache_create)`（当 `cache_read + cache_create > prompt` 时按序钳位，绝不产出负数）；
  - 缺少 `prompt` 或 `completion` 时返回 `usage_available=False`（四桶全 `None`）。
- `normalize_anthropic_usage(raw, *, calls=None)`：
  - 读取 `input_tokens`、`output_tokens`、`cache_creation_input_tokens`（默认 0）、`cache_read_input_tokens`（默认 0）、`thinking_tokens`（为 0 时记 `None`）；
  - `unique_input_tokens = uncached + cache_creation`，`total_input_tokens = unique_input + cache_read`。
- `effective_token_count(token_usage, *, cache_write_weight=1.25, cache_read_weight=0.10)`：
  - 任一原子桶为 `None` 时返回 `None`；否则返回 `uncached + 1.25 * cache_write + 0.10 * cache_read + output`。
- `extract_token_usage(runtime)`：
  - 优先读 `runtime["token_usage"]`（需匹配 `schema_version == "token-usage:1"`）；否则从历史 Claude `runtime["usage"]` 无损派生。
- `UsageTracker` + `track_usage()`：
  - 多次 `record_openai(stage, raw_usage, model=...)` 按 stage 顺序汇总；若同一次搜索中任意调用缺少 `usage`，聚合顶层 `usage_available=False`（四桶为 `None`），同时 `stages` 保留各自明细与 `llm_calls`。

- [x] **Step 1: 写失败测试。** 创建 `tests/unit/llm/test_usage.py`：
  - `test_openai_usage_subtracts_cached_and_cache_creation_from_prompt_tokens`（验证 `prompt_tokens=1000, cached_tokens=300, cache_creation=200, completion=150, reasoning=80` → `uncached=500, unique_input=700, cache_read=300, output=150, total=1150` 且 `reasoning` 不重复叠加）；
  - `test_anthropic_usage_sums_exclusive_buckets_and_computes_effective_tokens`（用 `claude-evaluation-taskflow-qwen3.7-1206.json` Case 0 真实数值 `120 / 25750 / 322722 / 4508` 验证 `unique_input=25870, total=353100, effective=69087.7`）；
  - `test_missing_or_partial_usage_never_fabricates_zero`；
  - `test_zero_token_usage_explicitly_marks_non_llm_route`；
  - `test_usage_tracker_accumulates_stages_and_isolates_contextvars`；
  - `test_extract_token_usage_derives_from_legacy_claude_runtime`。
- [x] **Step 2: 运行失败用例。** `conda run -n codesearch pytest tests/unit/llm/test_usage.py -q`，确认失败。
- [x] **Step 3: 最小实现。** 新建 `codesense/llm/usage.py` 并更新 `codesense/llm/__init__.py`。
- [x] **Step 4: 验证。** `conda run -n codesearch pytest tests/unit/llm/test_usage.py -q` 全绿。

---

## Task 2：接入 CodeSense 四个 LLM 调用点、`search.py` 与 `scripts/evaluation.py`

**Files:** Modify `codesense/llm/brief.py`, `codesense/llm/compiler.py`, `codesense/llm/codegen.py`, `codesense/llm/judge.py`, `codesense/search.py`, `scripts/evaluation.py`, `tests/unit/llm/test_brief.py`, `tests/unit/test_search.py`, `tests/unit/test_evaluation_script.py`。

**Interfaces & Exact Semantics:**
- 四个 LLM 类的 `__init__` 增加可选参数 `usage_tracker: UsageTracker | None = None`（默认 `None` 向后兼容）；
- `_ask()` 在 `response.raise_for_status()` 解析 `body = response.json()` 后立刻调用 `record_active_openai_usage(...)`：
  - `brief.py`：首轮 stage `"brief"`，修复轮 stage `"brief_repair"`；
  - `compiler.py`：首轮 stage `"understanding"`，修复轮 stage `"understanding_repair"`；
  - `codegen.py`：`generate()` stage `"codegen"`，`repair()` stage `"codegen_repair"`；
  - `judge.py`：stage `"judge"`。
- `codesense/search.py`：
  - `SearchResult` 新增 `runtime: dict[str, object] | None = None`；
  - `search()` 全程 `with track_usage() as tracker:`：
    - `requested_route == "lexical" and not judge` 且 `tracker.calls == 0` → 写入 `zero_token_usage()`；
    - `tracker.calls > 0` → 写入 `tracker.snapshot()`（含降级到 `lexical` 前已经发生的所有 LLM 请求）；
    - `tracker.calls == 0` 且为 LLM 路线（例如测试 mock 跳过 HTTP）→ `runtime` 保留 `None` 或不伪造 `0`。
- `scripts/evaluation.py`：若 `result.runtime` 非空，写入 `route_result["runtime"]` 并附 `wall_elapsed_ms = wall_elapsed * 1000`。

- [x] **Step 1: 写失败测试。**
  - 在 `tests/unit/llm/test_brief.py` 增加 `test_brief_extractor_records_usage_across_schema_repair`（验证首次 schema 校验失败 + 1 次修复共记录 `llm_calls=2`、`brief` + `brief_repair` 两阶段累加）；
  - 在 `tests/unit/test_search.py` 增加：
    - `test_lexical_search_records_explicit_zero_token_usage`；
    - `test_ultra_codegen_accumulates_brief_codegen_and_repair_usage`；
    - `test_degraded_codegen_retains_pre_fallback_token_usage`（脚本失败降级 `lexical` 后，`result.runtime["token_usage"]["llm_calls"] >= 1` 完整保留已消耗 token）；
    - `test_judge_usage_is_captured_via_active_tracker`。
  - 在 `tests/unit/test_evaluation_script.py` 增加 `test_evaluation_persists_route_runtime_token_usage`。
- [x] **Step 2: 运行失败用例。** 确认按预期失败。
- [x] **Step 3: 最小实现。** 修改上述 6 个生产文件。
- [x] **Step 4: 验证。** `conda run -n codesearch pytest tests/unit/llm/ tests/unit/test_search.py tests/unit/test_evaluation_script.py -q` 全绿。

---

## Task 3：对齐 Claude Code 与 CodeGraph 基线

**Files:** Modify `evaluation/claude/runner.py`, `evaluation/codegraph/runner.py`, `tests/unit/evaluation/test_claude_runner.py`, `tests/unit/evaluation/test_codegraph_runner.py`。

**Interfaces & Exact Semantics:**
- `evaluation/claude/runner.py`：
  - 新增 `_count_session_api_calls(command: CommandResult | None) -> int | None`：若 `command.agent_trace.transcript` 存在，单次扫描 JSONL 统计携带 `message.usage` 的唯一 `message.id` 数量；无效/缺失时回退到 `value.num_turns`；
  - `_runtime(...)` 在保留原有全部字段基础上增加 `"token_usage": normalize_anthropic_usage(value.usage, calls=llm_calls).to_dict()`（当 `value` 为 `None` 时 `token_usage` 为 `None`）。
- `evaluation/codegraph/runner.py`：
  - 为每条非报错 `codegraph-search` 结果写入 `"runtime": {"model_requested": None, "usage_available": True, "search_elapsed_ms": elapsed * 1000, "token_usage": zero_token_usage().to_dict()}`。

- [x] **Step 1: 写失败测试。**
  - `tests/unit/evaluation/test_claude_runner.py` 增加 `test_claude_runner_writes_normalized_token_usage_and_session_call_count`（验证 Anthropic 四桶精确归一化 + `session.jsonl` 去重计数与回退 `num_turns`）；
  - `tests/unit/evaluation/test_codegraph_runner.py`（检查现有文件名）增加零 LLM `token_usage` 断言。
- [x] **Step 2: 运行失败用例。** 确认失败。
- [x] **Step 3: 最小实现。** 更新 `evaluation/claude/runner.py` 与 `evaluation/codegraph/runner.py`。
- [x] **Step 4: 验证。** 运行 Claude 与 CodeGraph 全部单测确认全绿。

---

## Task 4：报告级 Token 汇总与旧报告离线无损补算

**Files:** Modify `evaluation/retrieval_report.py`, `evaluation/viewer/reports.py`; Create or update `tests/unit/evaluation/test_viewer_summary.py`, `tests/unit/evaluation/test_retrieval_report.py`（若存在则复用）。

**Interfaces & Exact Semantics:**
- `evaluation/retrieval_report.py::_summarize()`：
  - 对每条 route 收集所有可经 `extract_token_usage(result.get("runtime"))` 提取的记录；
  - 若至少 1 条存在，输出 `summary[route]["token_usage"]`：
    - `schema_version`: `"token-usage:1"`
    - `queries_with_usage`: 有效题（`"metrics" in result`）中 `usage_available == True` 的数量
    - `all_executed_with_usage`: 含失败/报错题中 `usage_available == True` 的数量
    - `completed`: `{llm_calls, unique_input_tokens, uncached_input_tokens, cache_creation_input_tokens, cache_read_input_tokens, output_tokens, total_tokens}` 各含 `{mean, median, p95, sum}`，另含 `reasoning_tokens: {mean, sum}`
    - `matched_gold_counts`: `{"files": int, "functions": int, "classes": int}`（对应 `queries_with_usage` 有效题的实际命中总数，供 Viewer 无硬编码折扣计算 `Tokens / Gold Hit`）
    - `quality_evidence` / `latency_evidence`：原始数值的实际样本数、质量均值及逐结果计时范围，避免把 token 上报数作为所有坐标的分母。
    - `all_executed_sum`: `{llm_calls, unique_input_tokens, uncached_input_tokens, cache_creation_input_tokens, cache_read_input_tokens, output_tokens, total_tokens}`
- `evaluation/viewer/reports.py`：
  - 新增 `complete_saved_token_usage(records, summary_routes)`：仅在内存中为单题缺失 `runtime.token_usage` 但已有 `runtime.usage` 的记录派生副本，并在 `summary_routes[route]` 缺失 `token_usage` 时补齐汇总；绝不修改磁盘文件。

- [x] **Step 1: 写失败测试。**
  - 验证 `summarize()` 在混合“正常题 + 缺失 usage 题 + 报错但有 usage 题”时，分母、均值、`all_executed_sum` 均精确无偏；
  - 验证 `normalise_evaluation_report()` 加载旧版 Claude 报告结构时，自动在内存中补齐单题与 `summary.routes["claude-search"]["token_usage"]`。
- [x] **Step 2: 运行失败用例。** 确认失败。
- [x] **Step 3: 最小实现。** 更新 `evaluation/retrieval_report.py` 与 `evaluation/viewer/reports.py`。
- [x] **Step 4: 验证。** 运行相关单测确认全绿。

---

## Task 5：Viewer 可展开折算 Token 组件与页面集成

**Files:** Modify `evaluation/viewer/runtime.py`, `evaluation/viewer/live.py`, `evaluation/viewer/comparison.py`, `tests/unit/evaluation/test_claude_viewer_runtime.py`, `tests/unit/evaluation/test_unified_viewer_page.py`, `tests/unit/evaluation/test_evaluation_viewer.py`。

**Interfaces & Exact Semantics:**
- `evaluation/viewer/runtime.py`：
  - 注入常量 `TOKEN_CACHE_WRITE_WEIGHT = 1.25`、`TOKEN_CACHE_READ_WEIGHT = 0.1`（直接从 `codesense.llm.usage` 同步，单一事实来源）；
  - 新增 JS 辅助函数：
    - `resolveTokenUsage(runtime)`：读取 `runtime.token_usage`，兼容旧报告从 `runtime.usage`（Anthropic / OpenAI 判定）派生；
    - `effectiveTokens(tu)`：计算 `uncached + 1.25 * cache_write + 0.1 * cache_read + output`（缺失返回 `null`）；
    - `renderTokenDisclosure(tu, {perQueryLabel})`：生成原生 `<details class="token-disclosure">`：
      - `<summary>`（未展开态）：显示折算最终总消耗（千分位整数；零 LLM 显示 `0`；缺失显示 `—`）；
      - 展开体：清晰列出 `Input (唯一新输入)`（含 `cache_write ×1.25` 括注）、`Cached (缓存读 ×0.1)`、`Output (输出)`（含可选 `reasoning` 括注）、`原始累计 · LLM 轮次`，以及可选的 `stages` 分阶段明细；
    - `paretoChart(entries, {comparableWarning})`：零外部依赖原生 SVG 曲线图，支持客户端切换 Y 轴（`File@20 / Fn@20 / Cls@20 / File MRR / Fn MRR / File F1`）、X 轴（`折算 Token / 唯一新输入 / LLM 轮次 / 平均延迟`）与线性/对称对数刻度，高亮全局 Pareto 最优前沿并在悬停时展示完整成本与 `Tokens / Gold Hit` 明细；
  - 升级 `runtimeTable(rows)`：新增“折算 Token（可展开）”与“LLM 轮次”列，同时保留既有 `Input/Output`、时间、模型与 `Agent runtime` 标题文本确保向后兼容。
- `evaluation/viewer/comparison.py`：
  - `renderOverallComparison` 的 `final` 表增加 `折算 Token（均值）`（带展开箭头）、`LLM 轮次`、`Tokens / Gold Hit` 与 `Recall / 10K 唯一输入` 列；并在总体对比表下方嵌入 `paretoChart()` 曲线图。
- `evaluation/viewer/live.py`：
  - `renderSummaryOverview` 的 `final` 行增加 `折算 Token（均值）`（带展开箭头）与 `Tokens / Gold Hit` 列；多路线报告同步在总表下方复用 `paretoChart()`；单 query route 卡片通过 `appendRuntime` 自动复用新版 `runtimeTable`。

- [x] **Step 1: 写失败测试。**
  - 在 `tests/unit/evaluation/test_claude_viewer_runtime.py` 保留既有断言，并新增 Node 渲染测试验证：
    - 单 query 卡片同时渲染 CodeSense（OpenAI 含 `stages`）与 Claude（Anthropic 含 `cache_creation`/`cache_read`）的 `<details>` 折算总消耗与展开明细；
    - 顶部汇总表（`renderSummaryOverview` 与 `renderOverallComparison`）正确渲染均值折算 Token 及展开细分；
    - 缺失 `token_usage` 渲染 `—`（不伪造 `0`），零 LLM 路线渲染 `0`，不安全字符串全部安全转义。
- [x] **Step 2: 运行失败用例。** 确认失败。
- [x] **Step 3: 最小实现。** 更新 `runtime.py`、`live.py`、`comparison.py`。
- [x] **Step 4: 验证。** 运行全部 viewer 单测确认全绿。

---

## Task 6：真实历史产物离线核验与全仓质量门禁

- [x] **Step 1: 真实历史报告离线加载验证。** 用 `read_evaluation_report()` 读取 `evaluation/claude/outputs/claude-evaluation-taskflow-qwen3.7-1206.json` 与 `outputs/taskflow_python/codesense-evaluation-qwen3.7-1206-4.json`：
  - 确认旧 Claude 报告 16/16 题自动派生出 `unique_input ≈ 26,331`、`cache_read ≈ 341,212`、`output ≈ 3,767`、折算均值 `≈ 70,777`；
  - 确认旧 CodeSense 报告缺失 `runtime` 时安全显示 `—`、不崩溃、不补零。
- [x] **Step 2: 运行全部质量门禁。**
  - `conda run -n codesearch pytest tests/contract/test_ql_isolation.py -q`
  - `conda run -n codesearch ruff check .`
  - `conda run -n codesearch ruff format --check .`
  - `conda run -n codesearch pytest -q`（单独核对 4 项既有无关失败外 0 新增回归）。
- [x] **Step 3: 同步更新 `CHANGELOG.md`。** 实施验收通过后记录本次变更。

---

## Task 7：增量同步命中计数与历史兼容

原 Tasks 1–6 的记录属于首版实现；本次新增 §5.3 的验收单独追踪。

- [x] **Step 1:** 先验证新增 matched-gold 统计与既有 normalized summary 的增量补算测试失败。
- [x] **Step 2:** 仅计入有效且完整上报 usage 的 query，缺失命中数组保留 `null`；既有 summary 仅在成本子集一致时补齐缺失的 `matched_gold_counts`，不覆盖已有值或改写磁盘。
- [x] **Step 3:** 运行 `test_retrieval_report.py`、`test_saved_token_usage.py`。

## Task 8：增量同步性价比指标与 SVG Pareto 图

- [x] **Step 1:** 先验证 `test_pareto_viewer.py` 的计算、真实 DOM/SVG 与页面集成测试失败。
- [x] **Step 2:** 复用原始桶计算展示比值；新增共享 `pareto.py`，通过 `runtime_script()` 接入实时、单报告与对比页面。支持六种质量指标、四种成本、两种刻度、家族轨迹、非支配前沿、悬停/聚焦详情与不可比提示。
- [x] **Step 3:** 验证新增测试以及原有 token、summary、unified viewer 渲染回归测试。

## Task 9：增量验收与独立审查

- [x] **Step 1:** 历史报告只读复核、Ruff、格式、QL 隔离与全仓回归；既有无关失败单列。
- [x] **Step 2:** 对本轮增量进行一次独立只读审查，修复重要问题后重新验证。
- [x] **Step 3:** 同步 README、CHANGELOG 与本计划验收状态；不提交或推送。
