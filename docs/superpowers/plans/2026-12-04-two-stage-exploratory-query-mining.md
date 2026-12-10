# 两阶段隔离式模糊语义 Query 生成实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking. 已获用户授权实施；不自动提交或推送。

**Goal:** 将 `sequential` 轨迹 Query 生成拆分为 **Stage 1（知情上下文总结与去标识化意图提炼）** 与 **Stage 2（信息隔离盲写前期模糊语义 Query）** 两个物理隔离阶段，剥离 TaskFlow `issue_statement` 中的 `## Requirements`/`## Interface` 规格书，补齐程序化防泄漏闸门、后置质检单次重写与批量请求退避重试，产出贴近真实前期探索的 benchmark Query。

**Architecture:** 改动完全局限在 `evaluation/` 脚手架与 `scripts/mine_trace_queries.py` 薄入口，零改动 `codesense/` 核心代码，零改动搜索事件发现（`trace_search.py`）、证据缓存（`trace_evidence.py`）、任务切分（`task_segmentation.py`）与答案监督清洗（`task_supervision.py`、`function_grounding.py`、`answer_cleaning.py`）。`PreparedQuery` 顶层字段保持向后兼容，新增审计信息全部落入 `provenance` 与 `MiningBatch` 统计字段。

**Tech Stack:** Python >=3.10（conda `codesearch`）、标准库 `re`/`json`/`time`、`requests`、`pytest`、`ruff`；不引入新第三方依赖。

**Spec:** [两阶段隔离式模糊语义 Query 生成设计](../specs/2026-12-04-two-stage-exploratory-query-mining-design.md)。

---

## Global Constraints

- 运行命令前先激活 conda 环境 `codesearch`。API Key 仅从环境变量 `CODESENSE_MINING_API_KEY`（回退 `CODESENSE_API_KEY` / 未跟踪 `config.yml`）读取，严禁写入源码、测试、文档或日志。
- 严格遵守性能与复杂度原则：禁止符号提取、正则匹配与文本脱敏均按单任务线性扫描，避免重复全轨迹遍历。
- 参数走流水线：新增版本常量、重试参数（`max_retries`、`retry_backoff`、`sleep`）与裁剪阈值均通过函数/构造函数参数显式注入，不写死进配置文件。
- 严格 TDD：每个任务先写失败单测并确认按预期失败，再做最小实现直至绿灯。
- 完成后三项门禁全绿：`ruff check .`、`ruff format --check .`、`pytest`。
- 保持 `retrospective`、`episode` 模式与既有 `PreparedQuery` JSONL 契约向后兼容；不覆盖旧版 `outputs/taskflow_python/codesense-task-query.jsonl`。
- 未获授权不提交或推送；完整实现并通过验证后再一次性更新 `CHANGELOG.md`。

## Review Focus

1. **物理隔离可证性**：Stage 2 的 prompt 在构造层面绝对不接收 `## Requirements`、`## Interface`、`CURRENT SEARCH AND LATER OBSERVATIONS`、`BETWEEN SEARCHES`、`FOLLOWUP` 与 `segment_summary`；自动化单测直接断言这些内容绝不出现在 Stage 2 输入中。
2. **三个泄漏暗门闭环**：
   - `goal_focus` 经 `forbidden_symbols` + 路径正则闸门校验（命中则最多 1 次脱敏重写，仍残留则占位遮蔽）；
   - `actions`/`findings` 沿用 `parse_context` 的 `event_ids` 强制绑定校验且禁止抄录 `Requirements` 改造计划；
   - `cutoff` 轮纯文本 `THOUGHT` 拆入 `before_search` 而不带入工具调用，Stage 2 显式忽略其中的修复计划语气。
3. **非探索任务与失败隔离**：`context_only` 任务及 Stage 1 标记 `exploratory == false` 的任务不调用 Stage 2，但其合法的 `actions`/`findings` 仍合入 `history` 供后续任务使用。
4. **质检不过度丢样本**：首次命中 `design_or_fix_query` / `query_leaks_symbol` / `compound_or_verbose_query` / `invalid_query_basis` 等规则时先触发最多 1 次带原因反馈重写，仅二次校验仍失败才跳过。
5. **稳健性与可对比性**：`OpenAIQueryGenerator` 仅对瞬时网络错误与 HTTP `429/500/502/503/504` 做指数退避重试，对 `400/401/403/404` 立即失败；新产出写入独立文件 `codesense-task-query-v3.jsonl`。

---

## 文件与职责

| 文件 | 操作与职责 |
| --- | --- |
| `evaluation/task_context.py` | 微调 `TraceContext.render`：当 `event.index == cutoff` 同时含 assistant 纯文本/`think` 与非 `think` 工具调用时，将纯文本归入 `before_search[cutoff]`，仅将非 `think` 工具调用留在 `during_and_after[cutoff]`。 |
| `evaluation/query_mining.py` | 新增 `_issue_problem_only`、`_extract_forbidden_symbols`、`_find_leaked_terms`、`_mask_leaked_terms`；扩展 `_exploratory_query_error`；拆分 Stage 1/2 Prompt 与解析器、`goal_focus` 脱敏闸门与 Stage 2 单次反馈重写；改造 `_generate_sequential` 与 `MiningBatch` 计数；为 `OpenAIQueryGenerator` 增加可注入退避重试。 |
| `scripts/mine_trace_queries.py` | 新增 `CONTEXT_PROMPT_VERSION = "trace-task-context-v1"`，升级 `SEQUENTIAL_QUERY_PROMPT_VERSION = "trace-task-query-sequential-v3"`，更新 `TASKFLOW_OUTPUT` 为独立对照路径 `outputs/taskflow_python/codesense-task-query-v3.jsonl`，透传版本参数并在 `model_calls` 输出 Stage 1/2 与重写细分统计。 |
| `tests/unit/evaluation/test_task_context.py` | 新增 `cutoff` 轮混合消息（纯文本 + 工具调用）拆分单测与纯工具调用回归单测。 |
| `tests/unit/evaluation/test_query_mining.py` | 新增规格剥离、符号泄漏检查、两阶段物理隔离、`goal_focus` 闸门、Stage 2 质检与单次重写单测；更新 5 个既有 sequential 桩测试为两阶段响应格式。 |
| `tests/unit/evaluation/test_query_generator.py` | 新增 429/5xx/超时重试成功、400 不重试、重试耗尽返回 `None` 单测。 |
| `tests/unit/test_mine_trace_queries_script.py` | 更新 `test_open_swe_mining_writes_final_query_directly` 为两阶段桩，补充 `CONTEXT_PROMPT_VERSION` 透传与细分 `model_calls` 统计测试。 |

依赖顺序：Task 1 → Task 2 → Task 3 → Task 4 → Task 5 → Task 6。

---

## Phase 1：基础组件与确定性规则

### Task 1: `TraceContext` 在 `cutoff` 轮拆分搜索前纯文本说明

**Files:** Modify `evaluation/task_context.py`, `tests/unit/evaluation/test_task_context.py`。

**Interfaces:**
- 保持 `TraceContext.render(segment, cutoff, initial_prefix=None, *, max_context_chars=12000, followup_messages=2) -> RenderedSlice` 签名不变。
- 新增内部方法 `_split_cutoff_event(self, event: TraceEvent, owned_calls: set[str | None]) -> tuple[str, str]`：
  - 返回 `(pre_search_text, tool_call_text)`；
  - 若 `event` 是 `assistant` 且同时具有搜索前说明（`event.text.strip()`、`raw_messages[event.index].reasoning_content` 或 `think` 调用）与至少一个非 `think` 的工具调用（或 `tool_name`/`tool_input`），分别渲染：
    - `pre_search_text`：保留 `text`、`reasoning_content`、`think` 调用，剥离其他 `tool_calls`/`tool_name`/`tool_input`；
    - `tool_call_text`：保留非 `think` 工具调用，剥离 `text`/`reasoning_content`/`think`；
  - 否则返回 `("", self._render_event(event, owned_calls))`。

- [x] **Step 1: 写失败测试。** 在 `tests/unit/evaluation/test_task_context.py` 添加：
  - `test_cutoff_assistant_prose_is_placed_in_before_search_without_tool_call`：
    - 构造 `cutoff=1` 的 `TraceEvent(1, "assistant", "Check how retries work", tool_calls=(ToolCall("a", "bash", "rg retry ."),))`；
    - 断言 `1 in rendered.before_search` 且 `"Check how retries work" in rendered.before_search[1]` 且 `"rg retry" not in rendered.before_search[1]`；
    - 断言 `1 in rendered.during_and_after` 且 `"rg retry" in rendered.during_and_after[1]` 且 `"Check how retries work" not in rendered.during_and_after[1]`；
  - `test_cutoff_tool_only_event_leaves_before_search_empty`：
    - 构造 `cutoff=1` 的 `TraceEvent(1, "assistant", "", tool_calls=(ToolCall("a", "bash", "rg retry ."),))`；
    - 断言 `1 not in rendered.before_search` 且 `1 in rendered.during_and_after`。
- [x] **Step 2: 运行失败用例。** 运行 `pytest tests/unit/evaluation/test_task_context.py -q`，确认新增第一条失败。
- [x] **Step 3: 最小实现。** 修改 `evaluation/task_context.py`：
  - 实现 `_split_cutoff_event`；
  - 在 `TraceContext.render` 循环中，当 `event.index == cutoff` 且 `event.role.lower() == "assistant"` 时调用 `_split_cutoff_event`，分别写入非空的 `before[cutoff]` 与 `after[cutoff]`；
  - 确保已有 `test_group_context_keeps_agent_prose_and_stops_before_next_action` 仍全部断言通过。
- [x] **Step 4: 验证。** 运行 `pytest tests/unit/evaluation/test_task_context.py tests/unit/evaluation/test_task_segmentation.py -q`，确认全绿。

---

### Task 2: Issue 规格书剥离、禁止泄漏符号表与后置质检规则

**Files:** Modify `evaluation/query_mining.py`, `tests/unit/evaluation/test_query_mining.py`。

**Interfaces:**
- `_issue_problem_only(issue_statement: str, *, min_chars: int = 80) -> tuple[str, bool]`：
  - 按 `re.compile(r"(?im)^##\s+(?:Requirements|Interface)\b")` 截断；
  - 未匹配或截断后长度 `< min_chars` 时回退 `(issue_statement, False)`，否则返回 `(stripped, True)`。
- `_extract_forbidden_symbols(case: TraceCase, segment: SearchTaskSegment, supervised: SupervisedTask, *, problem_text: str, prior_text: str) -> frozenset[str]`：
  - 汇总三类高置信标识符：
    1. `supervised.answer` 中全部 `functions`（完整名及 `.` 分隔末段简单名）与 `classes`；
    2. `supervised.answer` 中非泛化文件名 stem（过滤 `_GENERIC_FILE_STEMS` 如 `init`/`utils`/`helpers`/`base`/`main`/`models`/`common`/`config`/`core`/`types`/`bar`/`app`/`client`/`server`）；
    3. `segment` 内搜索工具调用命令中的代码标识符（`snake_case`、`_private`、`__dunder__`、内部 `CamelCase`）；
  - 过滤长度 `< 4` 的极短串和通用技术词白名单 `_DOMAIN_TERM_WHITELIST`（如 `http`/`json`/`url`/`uri`/`qt`/`qobject`/`qtwebengine`/`elf`/`solr`/`html`/`xml`/`utf`/`ascii`/`sql`/`yaml`/`marc`/`isbn`/`api`/`cli`/`mime`/`base64`/`oauth`/`tls`/`ssl`/`regex`/`async`/`sync`）；
  - 按后续审核修正规则：候选必须为限定名（含 `.`）、含 `_` 或多词 `CamelCase` 才保留，并继续应用长度和领域词白名单。单个普通词无论是否在问题中出现均放行，避免词形变化导致误报；`problem_text` / `prior_text` 参数保留兼容，不再参与词表推断。
- `_find_leaked_terms(text: str, forbidden_symbols: frozenset[str]) -> tuple[str, ...]`：
  - 一次线性分词/词边界扫描返回命中的 `forbidden_symbols`（去重有序）与路径正则命中项。
- `_mask_leaked_terms(text: str, leaked_terms: Sequence[str]) -> str`：
  - 确定性按词边界将泄露路径与标识符替换为 `"the relevant component"`，用于兜底遮蔽。
- `_exploratory_query_error(generated: GeneratedQuery, *, forbidden_symbols: frozenset[str] = frozenset(), max_words: int = 26) -> str | None` 及 `_exploratory_query_issue(generated: GeneratedQuery, *, forbidden_symbols: frozenset[str] = frozenset(), max_words: int = 26) -> tuple[str, tuple[str, ...]] | None`：
  - 保留既有检查（`missing_semantic_constraint`、`query_leaks_result`、`direct_lookup_query`）；
  - 新增 3 项确定性检查：
    1. `design_or_fix_query`：拦截修复/设计方案语态（如 `where should ... be added/placed/introduced`、`how can/should ... be replaced/refactored/extended/overridden/migrated`、`preserving backward compatibility through`、`to allow/support adding`）；
    2. `query_leaks_symbol`：拦截 `_find_leaked_terms(generated.query, forbidden_symbols)` 非空；
    3. `compound_or_verbose_query`：拦截词数 `> max_words`、多个问号（`query.count("?") > 1`）或匹配 `,\s*and\s+(?:how|where|what)\b`。

- [x] **Step 1: 写失败测试。** 在 `tests/unit/evaluation/test_query_mining.py` 新增纯确定性单测：
  - `test_issue_problem_only_strips_requirements_and_interface_with_short_fallback`：验证含 `## Requirements` / `## Interface` 的 TaskFlow issue 准确截断返回 `stripped=True`；验证无这些标题或截断后 `< 80` 字符时回退原文返回 `stripped=False`。
  - `test_extract_forbidden_symbols_keeps_code_identifiers_and_exempts_domain_terms`：验证 `prepare_multipart`、`_get_next_task_from_state`、`PrioritizedISBN`、`play_iterator` 被提取，而 `HTTP`/`QObject`/`Solr`/`utils` 被豁免。
  - `test_exploratory_query_error_rejects_design_voice_symbol_leak_and_compound_queries`：使用真实坏样本模式断言分别返回 `design_or_fix_query`、`query_leaks_symbol`、`compound_or_verbose_query`，而干净的单焦点模糊语义查询（12–18 词）返回 `None`。
- [x] **Step 2: 运行失败用例。** `pytest tests/unit/evaluation/test_query_mining.py -k "issue_problem_only or forbidden_symbols or design_voice" -q`，确认失败。
- [x] **Step 3: 最小实现。** 在 `evaluation/query_mining.py` 实现上述纯函数与正则常量；保持既有 `_exploratory_query_error(generated)` 单参数调用完全兼容。
- [x] **Step 4: 验证。** 运行 `pytest tests/unit/evaluation/test_query_mining.py -q`，确认新增与既有测试均通过。

---

## Phase 2：两阶段 Prompt、闸门与顺序流水线改造

### Task 3: Stage 1 / Stage 2 Prompt 模板、解析器与 `goal_focus` 脱敏闸门

**Files:** Modify `evaluation/query_mining.py`, `tests/unit/evaluation/test_query_mining.py`。

**Interfaces:**
- `_Stage1Result`（frozen dataclass）：`exploratory: bool, goal_focus: str, non_exploratory_reason: str, context: tuple[ContextEntry, ...], valid_fields: bool`。
- `_stage1_context_prompt(*, issue: str, version: str, task_index: int, cutoff: int, prior: str, overview: str, before: str, after: str, between: str, followup: str, context_only: bool) -> str`：
  - 看完整 `issue` 与全部事件切片；
  - 明确要求 `actions`/`findings` 只总结本任务 trace 中实际观测到的动作与事实，**禁止把 `Requirements`/`Interface` 中的待改造计划写入 `findings`**；
  - 非 `context_only` 任务要求输出 `exploratory`、`goal_focus`（1–2 句纯功能/行为/职责描述，严禁路径、代码标识符、命令词、修复方案）与 `non_exploratory_reason`。
- `_parse_stage1_payload(payload: object, *, task_index: int, allowed_event_ids: set[int], context_only: bool) -> tuple[_Stage1Result | None, str | None]`：
  - 校验 `task_index` 与 `parse_context`；
  - 对 `context_only` 任务不强制要求 `goal_focus`；对 `eligible` 任务校验 `exploratory` 布尔值及 `exploratory=True` 时 `goal_focus` 非空。
- `_sanitize_goal_focus(goal_focus: str, *, generator: QueryGenerator, forbidden_symbols: frozenset[str]) -> tuple[str, bool, int]`：
  - 返回 `(sanitized_focus, was_sanitized, rewrite_calls)`；
  - 若 `_find_leaked_terms(goal_focus, forbidden_symbols)` 与路径检查均为空，直接返回 `(goal_focus, False, 0)`；
  - 若命中，构造 `_goal_focus_rewrite_prompt(goal_focus, leaked_terms)` 调用 `generator.generate` 最多 1 次；
  - 若重写失败或仍命中泄露词，用 `_mask_leaked_terms` 确定性占位遮蔽并返回 `(masked, True, 1)`，保证物理隔离不失效。
- `_stage2_query_prompt(*, problem_statement: str, version: str, task_index: int, cutoff: int, prior: str, overview: str, before: str, goal_focus: str) -> str`：
  - **不包含** `after`、`between`、`followup`、`segment_summary` 或 `Requirements`/`Interface`；
  - 内置四条硬准则（单焦点 10–20 词、只问现状不问方案、忽略 `BEFORE FIRST SEARCH` 中的修改计划语气、模糊语义化不抄代码符号）及设计文档 §4.5 的 3 组对照 Few-shot。
- `_stage2_rewrite_prompt(*, original_prompt: str, previous_output: str, violation_code: str, leaked_terms: tuple[str, ...]) -> str`：
  - 将具体违规原因（及命中的泄露符号/词数）反馈给 Stage 2 做最多 1 次修正，不引入任何 Stage 1 信息。

- [x] **Step 1: 写失败测试。** 在 `tests/unit/evaluation/test_query_mining.py` 新增：
  - `test_stage2_prompt_physically_excludes_spec_and_search_observations`：验证 `_stage2_query_prompt` 包含裁剪后的问题与 `goal_focus`，不包含任何 `CURRENT SEARCH AND LATER OBSERVATIONS`、`BETWEEN SEARCHES`、`FOLLOWUP` 区块，包含 3 组正反例与硬准则；
  - `test_sanitize_goal_focus_rewrites_once_then_masks_remaining_leaks`：
    - 干净 `goal_focus` 零调用直接透传；
    - 命中 `prepare_multipart` 时触发 1 次重写，重写干净则直接采用；
    - 重写后仍残留 `urls.py` / `prepare_multipart` 时自动占位遮蔽，返回文本中不含原符号与路径。
- [x] **Step 2: 运行失败用例。** `pytest tests/unit/evaluation/test_query_mining.py -k "stage2_prompt or sanitize_goal_focus" -q`，确认失败。
- [x] **Step 3: 最小实现。** 在 `evaluation/query_mining.py` 实现 Stage 1/2 Prompt、解析器与 `_sanitize_goal_focus`。
- [x] **Step 4: 验证。** 运行 `pytest tests/unit/evaluation/test_query_mining.py -k "stage2_prompt or sanitize_goal_focus" -q`，确认通过。

---

### Task 4: 改造 `_generate_sequential` 与 `mine_task_queries` 串联两阶段流程

**Files:** Modify `evaluation/query_mining.py`, `tests/unit/evaluation/test_query_mining.py`。

**Interfaces:**
- `MiningBatch` 扩展可选字段（默认值 `0`，完全向后兼容）：
  - `stage1_calls: int = 0`
  - `stage2_calls: int = 0`
  - `goal_focus_rewrite_calls: int = 0`
  - `query_rewrite_calls: int = 0`
  - `sequential_calls` 保持为总调用数（`stage1_calls + stage2_calls + goal_focus_rewrite_calls + query_rewrite_calls`），保证现有统计口径连续。
- `mine_task_queries(...)` 新增可选参数 `context_prompt_version: str = "trace-task-context-v1"`（带默认值，所有旧调用方零改动兼容）。
- `_generate_sequential(...)` 接收 `eligible_tasks: Mapping[int, SupervisedTask]`（替代仅传 `set[int]`，便于取本任务 `answer` 构建 `forbidden_symbols`）及 `context_version: str`。
- 每个任务在 `_generate_sequential` 中的执行契约：
  1. 渲染 `RenderedSlice`，截取 `prior`，构建 `before_ids` / `prior_ids` / `known`；
  2. 执行 **Stage 1**（`stage1_calls += 1`）：
     - 解析并合入有效 `context` 到 `history`（即使后续失败或 `exploratory=False` 仍保留有效 `context`）；
     - 若 Stage 1 JSON 损坏或 `valid_fields=False`，记录 `invalid_model_json`/`generator_failed`/`invalid_task_context` 并 `continue`；
     - 若 `context_only`，直接 `continue`；
     - 若 `not stage1.exploratory`，记录 `skip_reason="non_semantic_query"` 并 `continue`；
  3. 构造 `forbidden_symbols`，对 `stage1.goal_focus` 执行 `_sanitize_goal_focus`（累加 `goal_focus_rewrite_calls`）；
  4. 执行 **Stage 2**（`stage2_calls += 1`）：
     - 仅传入 `_issue_problem_only(case.issue_statement)`、`prior_text`、`overview`、`before`、`sanitized_focus`；
     - 解析 query 与校验 `query_basis_event_ids` + `_exploratory_query_issue(..., forbidden_symbols=forbidden_symbols)`；
     - 若首次校验命中可修复规则（`design_or_fix_query`、`query_leaks_symbol`、`compound_or_verbose_query`、`query_leaks_result`、`direct_lookup_query`、`missing_semantic_constraint`、`invalid_query_basis`），触发 **最多 1 次** `_stage2_rewrite_prompt`（`query_rewrite_calls += 1`），再走一遍完整校验；
     - 校验通过则记录结果及完整 `provenance` 字段（`context_prompt_version`、`context_prompt`、`goal_focus`、`goal_focus_sanitized`、`issue_stripped_spec`、`prompt`、`query_rewritten`、`query_rewrite_reason` 等）；仍失败则记录最终 `skip_reason`。

- [x] **Step 1: 写失败测试。** 在 `tests/unit/evaluation/test_query_mining.py` 新增两阶段集成测试：
  - `test_sequential_two_stage_isolates_requirements_and_search_results_from_stage2`：
    - 构造含 `## Requirements\n- Edit secret_helper in pkg/loader.py\n## Interface\n...` 的 `TraceCase`；
    - 断言 Stage 1 prompt 包含完整 `Requirements` 与搜索输出；
    - 断言 Stage 2 prompt **不含** `Requirements`、`Interface`、`secret_helper`、grep 命令和工具输出，且包含裁剪后的问题描述与 `goal_focus`；
    - 断言 `provenance` 包含 `issue_stripped_spec=True`、`goal_focus`、`goal_focus_sanitized=False`、`query_rewritten=False`、`context_prompt_version`。
  - `test_sequential_stage1_non_exploratory_skips_stage2_but_keeps_history`：
    - Task 1 的 Stage 1 返回 `exploratory=false` 但带有效 `findings`；
    - 断言 Task 1 不触发 Stage 2、记 `non_semantic_query`，而 Task 2 的 Stage 1/2 仍收到 Task 1 的 `findings`。
  - `test_sequential_stage2_rewrites_once_on_violation_and_drops_persistent_violation`：
    - 首次 Stage 2 返回带 `where should a new helper be added`（命中 `design_or_fix_query`）或泄露 `loader_entry`（命中 `query_leaks_symbol`），触发 1 次重写；
    - 重写返回干净 query 时成功写出并标 `query_rewritten=True`、`query_rewrite_calls == 1`；
    - 重写仍违规时跳过并记录最终 `skip_reason`。
- [x] **Step 2: 适配既有 sequential 桩测试并运行确认失败。**
  - 梳理 `tests/unit/evaluation/test_query_mining.py` 中 5 个既有 sequential 测试（`test_sequential_mining_carries_only_evidence_available_at_each_search`、`test_sequential_mining_continues_after_a_failed_summary`、`test_sequential_mining_ends_at_last_slice_with_symbols`、`test_compound_search_extracts_only_its_paired_output`、`test_search_command_with_quoted_and_operator_stays_on_static_path`），先运行新测试确认失败。
- [x] **Step 3: 实现两阶段 `_generate_sequential` 与 `mine_task_queries`。**
  - 按上述接口改造 `evaluation/query_mining.py`，并同步更新上述 5 个既有 sequential 测试的 mock 响应队列（`context_only` 1 轮响应，`eligible` 2 轮响应，重写场景按需补 1 轮响应），保持它们原有断言意图完全不弱化。
- [x] **Step 4: 验证。** 运行 `pytest tests/unit/evaluation/test_query_mining.py -q`，确认全部通过。

---

## Phase 3：工程稳健性与脚本集成

### Task 5: `OpenAIQueryGenerator` 瞬时故障指数退避重试

**Files:** Modify `evaluation/query_mining.py`, `tests/unit/evaluation/test_query_generator.py`。

**Interfaces:**
- `OpenAIQueryGenerator.__init__(self, config: Any, session: object | None = None, *, max_retries: int = 3, retry_backoff: float = 1.0, sleep: Callable[[float], None] = time.sleep) -> None`
- `_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})`
- 重试规则：
  - `requests.HTTPError` 且 `response.status_code in _RETRYABLE_STATUS_CODES`，或 `requests.RequestException`（网络超时、断连等）→ 退避 `retry_backoff * (2 ** attempt)` 后重试，最多重试 `max_retries` 次；
  - `requests.HTTPError` 且状态码为 `400/401/403/404` 等非瞬时错误，或其他非 `RequestException` 异常（如测试桩中的 `RuntimeError`）→ 立即失败返回 `None`，不触发 `sleep`；
  - 所有异常都不中断整批挖掘，返回 `None`。

- [x] **Step 1: 写失败测试。** 在 `tests/unit/evaluation/test_query_generator.py` 新增：
  - `test_openai_query_generator_retries_transient_http_and_request_errors`：前 2 次返回 429 / 抛出 `requests.Timeout`，第 3 次成功，断言返回正常内容且记录的 `sleep` 间隔为 `[1.0, 2.0]`；
  - `test_openai_query_generator_does_not_retry_client_400_error`：返回 400 `HTTPError`，断言仅调用 1 次 `post`、零次 `sleep`、返回 `None`；
  - `test_openai_query_generator_returns_none_after_retries_exhausted`：连续 4 次 503，断言调用 `1 + max_retries` 次后返回 `None`。
- [x] **Step 2: 运行失败用例。** `pytest tests/unit/evaluation/test_query_generator.py -q`，确认新增 3 条失败。
- [x] **Step 3: 最小实现。** 更新 `evaluation/query_mining.py::OpenAIQueryGenerator`，保持现有 `test_openai_query_generator_sends_configured_model_and_prompt` 与 `test_openai_query_generator_degrades_on_request_failure` 零改动通过。
- [x] **Step 4: 验证。** 运行 `pytest tests/unit/evaluation/test_query_generator.py -q`，确认全绿。

---

### Task 6: 入口脚本配置升级、细分统计与全量门禁验证

**Files:** Modify `scripts/mine_trace_queries.py`, `tests/unit/test_mine_trace_queries_script.py`。

**Interfaces:**
- `scripts/mine_trace_queries.py` 顶部配置更新：
  - `TASKFLOW_OUTPUT = "outputs/taskflow_python/codesense-task-query-v3.jsonl"`（避免覆盖旧版 `codesense-task-query.jsonl`）；
  - `CONTEXT_PROMPT_VERSION = "trace-task-context-v1"`；
  - `SEQUENTIAL_QUERY_PROMPT_VERSION = "trace-task-query-sequential-v3"`；
  - `MAX_RETRIES = 3`（注入 `OpenAIQueryGenerator(_load_llm_config(), max_retries=MAX_RETRIES)`）。
- `_run_cases` 新增可选参数 `context_prompt_version: str = CONTEXT_PROMPT_VERSION` 透传给 `mine_task_queries`；
- `model_calls` 统计在保留 `query_and_context`（等于 `batch.sequential_calls`）基础上，增加 `stage1_context`、`stage2_query`、`goal_focus_rewrite`、`query_rewrite` 字段，清晰观测每步开销。

- [x] **Step 1: 写失败测试。** 在 `tests/unit/test_mine_trace_queries_script.py`：
  - 更新 `test_open_swe_mining_writes_final_query_directly` 的 `responses` 队列（segmentation → Stage 1 → Stage 2），新增断言验证 `row["provenance"]["context_prompt_version"]` 与 `row["provenance"]["goal_focus"]`；
  - 新增 `test_sequential_summary_reports_two_stage_call_breakdown`：验证 `summary["model_calls"]` 正确汇总 `stage1_context`、`stage2_query`、`goal_focus_rewrite`、`query_rewrite` 且不重复计入 `query_and_context`。
- [x] **Step 2: 运行失败用例。** `pytest tests/unit/test_mine_trace_queries_script.py -q`，确认新增/更新断言失败。
- [x] **Step 3: 最小实现。** 修改 `scripts/mine_trace_queries.py` 并确认 `test_manual_taskflow_settings_apply_issue_limit_before_mining` 等既有脚本测试兼容通过。
- [ ] **Step 4: 全量门禁验证。**（已运行，仍有一个既有 CodeGraph 超时测试失败，见下方记录。） 激活 `codesearch` 后依次执行：
  - `ruff check .`
  - `ruff format --check .`
  - `pytest`
  确认全部通过、零新增警告或风格问题。

---

## Phase 4：实跑对照验收（手动触发，不进入自动化单测）

完成 Task 1–6 并通过全部门禁后，由人工或显式授权触发真实模型实跑：

```bash
conda activate codesearch
export CODESENSE_MINING_API_KEY="<poixe API key>"
python scripts/mine_trace_queries.py
```

产出的 `outputs/taskflow_python/codesense-task-query-v3.jsonl` 与旧版 `outputs/taskflow_python/codesense-task-query.jsonl` 逐条对照以下核查项：
1. **词长与单焦点**：平均词长从 24.2 词收敛至 12–20 词，无多问串烧；
2. **零规格/符号泄漏**：抽检全部产出行，确认不出现 `## Requirements`/`## Interface` 中的内部函数名、私有属性名与路径；
3. **零修复方案语态**：确认不出现 `where should ... be added` / `how can ... be replaced` 等修改设计问句；
4. **开销与重写率**：检查 stderr 摘要中 `stage1_context` / `stage2_query` / `goal_focus_rewrite` / `query_rewrite` 的比例与跳过原因分布；
5. **后续检索对比**：确认新 benchmark 质量满意后，再用同一份 `codesense-task-query-v3.jsonl` 跑 `scripts/evaluation.py`，观察各路线检索区分度。


## 2026-12-04 实施与验证记录

Task 1–6 的代码改造已落地。旧 `retrospective` / `episode` 入口与正式 JSONL 顶层结构保持兼容，
既有 20 份 JSONL 未被覆盖，六个受保护的搜索/证据/切片/监督/接地/清洗模块 SHA256 未变。
代码未提交或推送，Phase 4 真实模型实跑未执行。

### 验证结果

- 新增行为均先执行失败测试，再实现通过；相关测试 **149 passed**。
- `ruff check .`、`ruff format --check .` 和 `git diff --check` 通过。
- 完整 `pytest`：**1780 passed, 1 failed, 118 deselected**。唯一失败为既有
  `tests/integration/evaluation/test_codegraph_cli.py::test_timeout_kills_child_and_keeps_partial_output`：
  在 0.3 秒超时前子进程未输出 `partial`；独立复跑仍失败，本轮未修改该测试或 CodeGraph 代码。
- 初次完整回归还发现 Claude 脚本的手动输出文件名已被改为 `-1204`，而 provider 测试写死旧文件名。
  已改为临时路径注入并保持原 model/provider/budget 断言，复跑通过；用户的脚本配置保持原值。
- 当前 47 条 TaskFlow 输入均成功剥离规格章节，保留问题长度为 **405–3818 字符**。
  这只是裁剪与输入契约验证，不是实际模型生成质量或覆盖率结论。
- 独立只读审查的两个重要问题组均已复现后修复：搜索前文本边界（含 TaskFlow 顺序和原生文本参数
  回退），以及配置文件/目录路径漏检。只使用临时夹具及本地输入，未调用外部模型。

日志与裁剪审计保存在本计划专用的 `.superpowers/sdd/2026-12-04-two-stage-exploratory-query-mining/`。

### 实施裁定

1. 在既有脏 `dev` 工作区保留用户改动，按文件备份与增量审查；代价是本轮改动尚未独立提交。
2. `_issue_problem_only` 的短问题原文回退契约保留，但 Stage 2 入口额外强制裁掉剩余规格章节；
   极短问题可能少一些规格信息，以维持盲写边界。
3. few-shot 的内部函数名使用虚构 `encode_lunar_attachment`，避免将真实 benchmark 的
   `prepare_multipart` 通过示例重新注入；三组正反例的行为约束保持一致。
4. Claude provider 测试只验证临时输出参数注入，不固定用户可手改的实验文件名。

### 已知小项与未验证项

- 按已审核接口对所有 `requests.RequestException` 重试，因此无效 URL、非法 header 等本地参数错误
  也可能退避重试。这不会把异常原文写入日志，合法 endpoint 下不受影响；细化异常分类留待后续。
- Stage 1 摘要的 `event_ids` 可校验来源与时间，事实是否忠实于这些事件仍依赖模型遵循 prompt。
  真实 query 的语义质量、覆盖率、重写率和后续检索效果均待 Phase 4 显式实跑验证。


### 普通英文词误报修正

按后续用户确认，禁止表改为只保留含 `.`、含 `_` 或多词 CamelCase 的候选；
移除“未在问题或前序摘要原样出现就禁止”的分支，不再依赖词形是否相同。
`problem_text` / `prior_text` 参数保留兼容，长度与领域词白名单、独立路径拦截保持不变。
裸模块名 `configtypes`、`eventfilter` 等不再单独加入禁止表；若另有 `eventFilter` 等
符合形态的代码符号，仍按原有忽略大小写的匹配规则检查。

新增普通 query/focus 放行、限定名/私有名/CamelCase 拦截及文件路径拦截回归，先失败再修复通过。
相关测试 **127 passed**，Ruff、格式及 diff 检查通过；完整 pytest 为
**1792 passed, 1 failed, 118 deselected**，剩余仍是上述既有 CodeGraph 0.3 秒超时用例。

只读复核现有 16 条 TaskFlow 样本，报告中的普通名称均未再加入禁止表；
旧 query 仍保留 Row 0 `prepare_multipart` 和 Row 4 `run_once` 的真实泄漏命中，
Row 11 `request` 与 Row 14 `String` 的误报消失。审计记录保存在
`/private/tmp/codesense-plain-symbols-audit.json`，未重写任何现有 JSONL，也未调用真实模型。
