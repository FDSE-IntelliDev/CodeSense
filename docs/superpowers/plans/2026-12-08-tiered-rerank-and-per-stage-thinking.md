# 分层保留 Snippet Rerank 与分阶段 `enable_thinking` 控制实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. 配套设计文档见 [2026-12-08-tiered-rerank-and-per-stage-thinking-design.md](../specs/2026-12-08-tiered-rerank-and-per-stage-thinking-design.md)（Rev.2）。未获用户授权前不自动提交或推送。

**Goal:** 在复用现有检索与重排流水线的前提下，完成两项正交且可独立消融的改进：
1. 为 5 个 LLM 调用模块（`brief.py`、`codegen.py`、`compiler.py`、`judge.py`、`rerank.py`）建立独立的 `enable_thinking` 三态控制（`None` 不发字段 / `True` / `False`）与构造器四态覆盖语义（`INHERIT_THINKING` 哨兵区分“继承 config”与显式 `None`），并在 `LlmConfig`、客户端构造器与 `thinking_payload()` 三处统一校验；
2. 将 `SnippetReranker` 升级为**分层保留 + 片段截断保守约束**的 Prompt，并将后处理改为「全量合法解析去重 → 稳定分层排序（`high < medium < low`）→ 截断至 `limit`」；
3. 将 `rerank_min_keep` 纳入参数流水线（默认 `10`，CLI 与 `scripts/evaluation.py` 注入，不新增硬编码阈值），并在既有 `SearchResult.rerank → route_result["rerank"]` 审计块中补齐 `llm_selected_count`、`topped_up_count`、`min_keep`、`tier_counts`（仅统计 LLM 选中条目）、`input_file_count`、`output_file_count`、`kept_files`、`dropped_files`；
4. 补齐完整单元测试与全链路回归门禁，支撑阶段一（冻结完整候选池 2×2 Rerank × Thinking + `min_keep` 扫描）与阶段二（上游各阶段 Thinking 独立消融）实验。

**Architecture:** 严格遵守 `ARCHITECTURE.md` 与 `AGENTS.md`：`codesense/ql/` 零改动且保持纯标准库（由 `tests/contract/test_ql_isolation.py` 强制门禁）；LLM 配置与请求构造收敛在 `codesense/llm/`；搜索编排与 `SearchResult.rerank` 审计留在 `codesense/search.py`；参数一律经 CLI / `scripts/evaluation.py` → 构造函数注入，不进配置文件、不写死模型厂商默认值。

**Tech Stack:** Python >=3.10（conda `codesearch`）、标准库 `dataclasses`/`typing`、`pytest`、`ruff`。

**实施结果（2026-12-09）：** 六项任务已完成。独立审查发现的 positional-only 适配器关键字兼容问题已补回归并修复；相关测试与 QL 隔离共 457 项通过，Ruff / 格式检查通过，QL 源码哈希未变。全仓 2121 passed、4 项既有失败、118 slow deselected；失败为 CodeGraph 启动超时及三项手动脚本路径默认值断言，保留用户设置。尚未执行真实模型及冻结候选池消融，效果与耗时收益未验收；未 commit / push。

---

## Global Constraints

- 运行测试与检查前激活 conda 环境 `codesearch`（如 `conda run -n codesearch ...`）。
- `codesense/ql/` 不做任何修改；完成后必须通过 `pytest tests/contract/test_ql_isolation.py`。
- 绝不向日志、报告或异常中写入 `CODESENSE_API_KEY`、请求头或 Prompt/源码正文；`LlmConfig.__repr__` 仍隐藏 `api_key`。
- 当任意阶段的 `enable_thinking` 最终解析为 `None` 时，HTTP JSON payload **绝不能包含** `"enable_thinking"` 键，保持跨 OpenAI 兼容网关无损。
- `tier_counts` 只统计 LLM 实际选中并进入最终列表的条目，**绝不给静态补入项伪造 LLM 层级**，静态补入项单独记在 `topped_up_count` 且 `hit.why` 不加 `rerank:` 前缀。
- `route == "lexical"` 保持零 LLM，跳过 Stage 1 扩展与 Stage 2 重排。
- 严格 TDD：每个 Task 先写失败测试并运行确认失败，再做最小实现直至绿灯；全部完成后执行 `ruff check .`、`ruff format --check .`、`pytest tests/contract/test_ql_isolation.py` 及相关单测套件。
- 仅在用户授权实施并完整验收后记录 `CHANGELOG.md`；不自动 commit 或 push。

---

## 文件与职责清单

| 文件 | 操作与职责 |
| :--- | :--- |
| `codesense/llm/config.py` | 新增 `ThinkingStage`、`INHERIT_THINKING`、`validate_enable_thinking()`；`LlmConfig` 新增 5 个 `*_enable_thinking: bool \| None = None` 字段、`__post_init__` 校验、`enable_thinking_for()`、`thinking_payload()`。 |
| `codesense/llm/__init__.py` | 导出 `INHERIT_THINKING`、`ThinkingStage`、`validate_enable_thinking`。 |
| `codesense/llm/brief.py` | `RetrievalBriefExtractor.__init__` 新增 `enable_thinking: object = INHERIT_THINKING` 并校验；`_ask()` 展开 `self._config.thinking_payload("brief", self._enable_thinking)`（覆盖 `brief` 与 `brief_repair`）。 |
| `codesense/llm/codegen.py` | `ScriptGenerator.__init__` 新增 `enable_thinking: object = INHERIT_THINKING` 并校验；`_ask()` 展开 `self._config.thinking_payload("codegen", self._enable_thinking)`（覆盖 `codegen` 与 `codegen_repair`）。 |
| `codesense/llm/compiler.py` | `QueryUnderstanding.__init__` 新增 `enable_thinking: object = INHERIT_THINKING` 并校验；`_ask()` 展开 `self._config.thinking_payload("compiler", self._enable_thinking)`（覆盖 `understanding` 与 `understanding_repair`）。 |
| `codesense/llm/judge.py` | `OpenAICompatibleJudge.__init__` 新增 `enable_thinking: object = INHERIT_THINKING` 并校验；`_ask()` 展开 `self._config.thinking_payload("judge", self._enable_thinking)`。 |
| `codesense/llm/rerank.py` | 1）`SnippetReranker.__init__` 新增 `enable_thinking: object = INHERIT_THINKING` 并校验，`_ask()` 展开 `thinking_payload("rerank", ...)`；2）更新 `PROMPT` 为分层保留 + 截断保守约束；3）`_parse_selections()` 改为先全量合法解析去重 → 稳定分层排序（`high < medium < low`）→ 截断至 `limit`。 |
| `codesense/search.py` | `search()` 与 `_rerank_snippets()` 接入参数化 `rerank_min_keep: int = 10`（含非负非 bool 校验）；在 `SearchResult.rerank` 字典扩展 `llm_selected_count`、`topped_up_count`、`min_keep`、`tier_counts`、`input_file_count`、`output_file_count`、`kept_files`、`dropped_files`（含 `fallback` 路径一致结构）。 |
| `codesense/cli.py` | `query` 子命令新增 `--brief-thinking`、`--codegen-thinking`、`--compiler-thinking`、`--judge-thinking`、`--rerank-thinking`（`auto \| on \| off`）与 `--rerank-min-keep`（默认 `10`），透传至 `_llm()` 与 `project.search()`。 |
| `scripts/evaluation.py` | 顶部新增 5 个 `*_ENABLE_THINKING: bool \| None = None` 与 `RERANK_MIN_KEEP = 10`（带清晰注释）；参数校验、`LlmConfig.load(...)`、`project.search(...)` 与报告 `config` / Viewer meta 透传。 |
| `tests/unit/llm/test_thinking_config.py`（新建） | 覆盖 `LlmConfig` 校验、哨兵继承/显式 `None` 覆盖、以及 5 个客户端发包 payload 断言（`None` 省略 / `True` / `False` / 构造器覆盖 / 非法值拒收）。 |
| `tests/unit/ql/test_expansion_and_rerank.py` | 补充 Rerank 新版 Prompt 关键词、乱序稳定分层排序、超 `limit` 先排后截、`rerank_min_keep` 参数化（`0/5/10/20` 及非法值）、`tier_counts` 与 `topped_up_count` 严格分离、文件留删审计字段、`fallback` 审计结构及 `lexical` 豁免测试。 |
| `tests/unit/test_cli.py`、`tests/unit/test_evaluation_script.py`、`tests/unit/test_search.py` | 补充 CLI 三态思考开关与 `--rerank-min-keep` 解析/透传测试，以及 `evaluation.py` 顶部配置透传与报告 `config` 落盘测试。 |

依赖顺序：`Task 1 → Task 2 → Task 3 → Task 4 → Task 5 → Task 6`（Task 2 与 Task 3 可在 Task 1 完成后并行实施）。

---

## Task 1：`LlmConfig` 5 阶段 `enable_thinking` 字段、哨兵与统一校验

**Files:**
- Modify: `codesense/llm/config.py`, `codesense/llm/__init__.py`
- Create: `tests/unit/llm/test_thinking_config.py`

**Interfaces & Exact Semantics:**
- `ThinkingStage = Literal["brief", "codegen", "compiler", "judge", "rerank"]`
- `INHERIT_THINKING: Final[object] = object()`
- `validate_enable_thinking(value: object, *, name: str = "enable_thinking", allow_inherit: bool = False) -> bool | None | object`：
  - `allow_inherit=True` 且 `value is INHERIT_THINKING` → 通过；
  - `value is None` 或 `isinstance(value, bool)` → 通过；
  - 其余任意类型（`"false"`, `"true"`, `0`, `1`, `[]` 等）→ 抛 `ValueError(f"{name} must be a bool or None, got {type(value).__name__}")`。
- `LlmConfig` 新增 5 个字段（默认均为 `None`）：
  - `brief_enable_thinking: bool | None = None`
  - `codegen_enable_thinking: bool | None = None`
  - `compiler_enable_thinking: bool | None = None`
  - `judge_enable_thinking: bool | None = None`
  - `rerank_enable_thinking: bool | None = None`
- `LlmConfig.__post_init__` 对 5 个字段调用 `validate_enable_thinking`。
- `LlmConfig.enable_thinking_for(stage: ThinkingStage) -> bool | None`：无效 `stage` 抛 `ValueError`（用白名单集合校验，避免意外 `getattr`）。
- `LlmConfig.thinking_payload(stage: ThinkingStage, override: object = INHERIT_THINKING) -> dict[str, bool]`：
  - 先调用 `validate_enable_thinking(override, name="enable_thinking", allow_inherit=True)`；
  - 若 `override is INHERIT_THINKING` 取 `self.enable_thinking_for(stage)`，否则取 `override`；
  - 最终值为 `None` 返回 `{}`，为 `True`/`False` 返回 `{"enable_thinking": value}`。

- [x] **Step 1: 写失败测试。** 创建 `tests/unit/llm/test_thinking_config.py`：
  - `test_llm_config_defaults_omit_enable_thinking_for_all_stages`
  - `test_llm_config_per_stage_isolation`（仅设 `rerank_enable_thinking=False`，验证 `rerank` 返回 `{"enable_thinking": False}`，其余 4 个阶段返回 `{}`）
  - `test_thinking_payload_distinguishes_inherit_from_explicit_none`（`config.rerank_enable_thinking=False` 时：`override=INHERIT_THINKING` → `{"enable_thinking": False}`；`override=None` → `{}`；`override=True` → `{"enable_thinking": True}`）
  - `test_validate_enable_thinking_rejects_non_bool_values`（参数化 `"false"`, `"true"`, `0`, `1`，分别测试 `LlmConfig(...)` 与 `thinking_payload(..., override=...)` 均抛 `ValueError`）
  - `test_enable_thinking_for_rejects_unknown_stage`
  - `test_llm_config_repr_still_hides_api_key`
- [x] **Step 2: 运行确认失败。** `conda run -n codesearch pytest tests/unit/llm/test_thinking_config.py -q`，确认因未定义符号而失败。
- [x] **Step 3: 最小实现。** 更新 `codesense/llm/config.py` 与 `codesense/llm/__init__.py`。
- [x] **Step 4: 验证绿灯。** `conda run -n codesearch pytest tests/unit/llm/test_thinking_config.py -q`。

---

## Task 2：5 个 LLM 客户端独立接入 `enable_thinking`（含构造器覆盖与校验）

**Files:**
- Modify: `codesense/llm/brief.py`, `codesense/llm/codegen.py`, `codesense/llm/compiler.py`, `codesense/llm/judge.py`, `codesense/llm/rerank.py`
- Modify: `tests/unit/llm/test_thinking_config.py`

**Interfaces & Exact Semantics:**
- 5 个客户端构造器均新增关键字参数 `enable_thinking: object = INHERIT_THINKING`：
  - `RetrievalBriefExtractor.__init__(..., enable_thinking: object = INHERIT_THINKING)`
  - `ScriptGenerator.__init__(..., enable_thinking: object = INHERIT_THINKING)`
  - `QueryUnderstanding.__init__(..., enable_thinking: object = INHERIT_THINKING)`
  - `OpenAICompatibleJudge.__init__(..., enable_thinking: object = INHERIT_THINKING)`
  - `SnippetReranker.__init__(..., enable_thinking: object = INHERIT_THINKING)`
- 构造器内立即执行 `validate_enable_thinking(enable_thinking, allow_inherit=True)` 并存至 `self._enable_thinking`。
- 各客户端 `_ask()` 在传给 `session.post(..., json={...})` 的字典中展开 `**self._config.thinking_payload("<stage>", self._enable_thinking)`：
  - `brief.py` → `"brief"`（`extract()` 首轮与 `brief_repair` 共用 `_ask()`）
  - `codegen.py` → `"codegen"`（`generate()` 与 `repair()` 共用 `_ask()`）
  - `compiler.py` → `"compiler"`（`understand()` 首轮与 `understanding_repair` 共用 `_ask()`）
  - `judge.py` → `"judge"`
  - `rerank.py` → `"rerank"`

- [x] **Step 1: 写失败测试。** 在 `tests/unit/llm/test_thinking_config.py` 新增针对 5 个客户端的 Fake Session 请求体断言：
  - `test_all_five_clients_omit_enable_thinking_when_config_is_none`（捕获 5 个客户端发出的 `json`，均满足 `"enable_thinking" not in payload`）
  - `test_all_five_clients_read_only_their_own_config_stage`（参数化 5 个 stage：只将目标 stage 置 `False`，确认目标客户端发送 `"enable_thinking": False`，其余 4 个客户端仍不含该键）
  - `test_all_five_clients_support_constructor_override_including_explicit_none`（`config` 全设 `False`，分别验证构造器传 `enable_thinking=None` 省略字段、传 `enable_thinking=True` 发 `True`）
  - `test_all_five_clients_reject_invalid_constructor_enable_thinking`（5 个客户端构造时传入 `enable_thinking="false"` 均在 `__init__` 立刻抛 `ValueError`，无需发请求）
  - `test_repair_calls_inherit_stage_enable_thinking`（验证 `brief_repair` / `understanding_repair` / `codegen_repair` 沿用对应阶段设置）
- [x] **Step 2: 运行确认失败。** `conda run -n codesearch pytest tests/unit/llm/test_thinking_config.py -q`。
- [x] **Step 3: 最小实现。** 依次修改 `brief.py`、`codegen.py`、`compiler.py`、`judge.py`、`rerank.py` 的 `__init__` 与 `_ask()`。
- [x] **Step 4: 验证绿灯。** `conda run -n codesearch pytest tests/unit/llm/ -q`。

---

## Task 3：温和分层 Snippet Rerank（Prompt + 稳定分层后处理）

**Files:**
- Modify: `codesense/llm/rerank.py`
- Modify: `tests/unit/ql/test_expansion_and_rerank.py`

**Interfaces & Exact Semantics:**
- `PROMPT` 更新为设计文档 §3.2 版本：
  - 明确 `high` / `medium` / `low` 三层职责（排序优先、保守剔除）；
  - 明确**片段截断保守约束**：`Snippets are bounded excerpts (and may be truncated, missing, or only show a declaration/signature). Do NOT drop a candidate merely because the relevant logic is not visible in the excerpt; when uncertain, keep it as "low" at the tail instead of deleting it.`；
  - 明确多文件任务尽量为每个相关文件保留至少 1 个代表符号；
  - `rerank_response_format()` 严格 JSON Schema 保持不变。
- `_RELEVANCE_RANK = {"high": 0, "medium": 1, "low": 2}`。
- `_parse_selections(content, id_to_symbol, *, limit)`：
  1. 解析 JSON 中 `selected` 列表，**遍历全部条目**（最多 `M <= pool_limit`），过滤非整型/布尔 `id`、不在 `id_to_symbol` 内的幻觉 `id`、重复 `symbol_id`；`relevance` 归一化为 `high | medium | low`（异常值回落 `medium`），`reason` 截断 240 字符；**不在循环内按 `limit` 提前 `break`**；
  2. 执行稳定排序：`selections.sort(key=lambda item: _RELEVANCE_RANK[item.relevance])`，保证 `[all high] -> [all medium] -> [all low]` 且同层内部严格保留 LLM 原始相对顺序（时间复杂度 `O(M log M)`，`M <= pool_limit`）；
  3. 排序后再截断返回 `selections[:limit]`。

- [x] **Step 1: 写失败测试。** 在 `tests/unit/ql/test_expansion_and_rerank.py` 新增：
  - `test_rerank_prompt_includes_tiered_retention_and_truncation_safeguard`（断言 `PROMPT` 含分层保留、多文件代表保留及片段截断不误删约束）
  - `test_parse_selections_stable_sorts_by_relevance_tier`（输入 `[id=3(low), id=1(high), id=4(medium), id=2(high), id=5(medium)]`，验证输出顺序严格为 `[1, 2, 4, 5, 3]`，同层保序）
  - `test_parse_selections_sorts_before_truncating_to_limit`（构造 `limit=2`，输入前 2 条为 `low`/`medium`、第 3 和第 4 条为 `high`，验证输出保留的是那两条 `high` 而非被提前截断丢弃）
  - `test_parse_selections_normalizes_unknown_relevance_and_deduplicates_before_sort`
- [x] **Step 2: 运行确认失败。** `conda run -n codesearch pytest tests/unit/ql/test_expansion_and_rerank.py -q`。
- [x] **Step 3: 最小实现。** 修改 `codesense/llm/rerank.py` 的 `PROMPT`、`_RELEVANCE_RANK` 与 `_parse_selections()`。
- [x] **Step 4: 验证绿灯。** `conda run -n codesearch pytest tests/unit/ql/test_expansion_and_rerank.py -q`。

---

## Task 4：参数化 `rerank_min_keep` 与 `SearchResult.rerank` 审计增强

**Files:**
- Modify: `codesense/search.py`
- Modify: `tests/unit/ql/test_expansion_and_rerank.py`, `tests/unit/test_search.py`

**Interfaces & Exact Semantics:**
- `DEFAULT_RERANK_MIN_KEEP = 10`（导出模块默认常量，用于参数默认值与 CLI / `evaluation.py` 对齐）。
- `search(...)` 新增关键字参数 `rerank_min_keep: int = DEFAULT_RERANK_MIN_KEEP`，在入口校验：
  ```python
  if isinstance(rerank_min_keep, bool) or not isinstance(rerank_min_keep, int) or rerank_min_keep < 0:
      raise ValueError("rerank_min_keep must be a non-negative integer")
  ```
- `_rerank_snippets(..., min_keep: int)`：
  - `effective_min_keep = min(min_keep, limit, len(static_hits))`；
  - `llm_selections = list(outcome.selections[:limit])`；
  - 统计 `tier_counts = {"high": 0, "medium": 0, "low": 0}` **仅遍历 `llm_selections`**（绝不含静态补入项）；
  - 当 `len(selected_ids) < effective_min_keep` 时，从 `static_hits` 按静态序补齐，并精确计数 `topped_up_count`；补入项**不加** `rerank:` 前缀，状态记为 `"completed_topped_up"`；
  - 文件级审计：
    - `input_files = {c.file for c in candidates if c.file}`
    - `output_files = {h.file for h in annotated if h.file}`
    - 在现有 `SearchResult.rerank` 字典（由 `scripts/evaluation.py:551` 直接透传至 `route_result["rerank"]`）中新增字段：
      - `"llm_selected_count": len(llm_selections)`
      - `"topped_up_count": topped_up_count`
      - `"min_keep": effective_min_keep`
      - `"tier_counts": tier_counts`
      - `"input_file_count": len(input_files)`
      - `"output_file_count": len(output_files)`
      - `"kept_files": sorted(output_files)`
      - `"dropped_files": sorted(input_files - output_files)`
  - `fallback` 路径同样填充一致字段：`llm_selected_count=0`、`topped_up_count=0`、`min_keep=effective_min_keep`、`tier_counts={"high": 0, "medium": 0, "low": 0}`，以及基于 `candidates` vs `static_hits` 实算的 `input_file_count` / `output_file_count` / `kept_files` / `dropped_files`。
- `route == "lexical"` 仍完全豁免 Rerank 与扩展（`result.rerank is None`，`token_usage == zero_token_usage()`）。

- [x] **Step 1: 写失败测试。** 在 `tests/unit/ql/test_expansion_and_rerank.py`（及 `tests/unit/test_search.py`）新增：
  - `test_search_rerank_min_keep_parameter_controls_top_up_and_separates_tier_counts`（对比 `rerank_min_keep=0 / 5 / 10`，验证 `topped_up_count`、`status="completed_topped_up"`、`tier_counts` 之和等于 `llm_selected_count` 且不含静态补入项、补入项 `hit.why` 不含 `rerank:`）
  - `test_search_rerank_records_file_retention_and_dropped_files`（构造跨 3 个文件的候选池、LLM 仅保留 2 个文件，验证 `SearchResult.rerank` 中 `input_file_count == 3`、`output_file_count == 2`、`kept_files` 与 `dropped_files` 准确）
  - `test_search_rerank_fallback_audit_has_consistent_fields`（验证失败降级时 `llm_selected_count == 0`、`topped_up_count == 0`、`tier_counts == {"high": 0, "medium": 0, "low": 0}` 及文件计数字段存在）
  - `test_search_rejects_invalid_rerank_min_keep`（`-1` 与 `True` 抛 `ValueError`）
  - `test_lexical_route_remains_exempt_from_rerank_and_min_keep`
- [x] **Step 2: 运行确认失败。** `conda run -n codesearch pytest tests/unit/ql/test_expansion_and_rerank.py tests/unit/test_search.py -q`。
- [x] **Step 3: 最小实现。** 修改 `codesense/search.py` 的 `DEFAULT_RERANK_MIN_KEEP`、`search()` 与 `_rerank_snippets()`。
- [x] **Step 4: 验证绿灯。** `conda run -n codesearch pytest tests/unit/ql/test_expansion_and_rerank.py tests/unit/test_search.py -q`。

---

## Task 5：CLI 与 `scripts/evaluation.py` 全流水线透传与报告落盘

**Files:**
- Modify: `codesense/cli.py`, `scripts/evaluation.py`
- Modify: `tests/unit/test_cli.py`, `tests/unit/test_evaluation_script.py`

**Interfaces & Exact Semantics:**
- `codesense/cli.py`：
  - 新增辅助解析函数 `_parse_thinking_mode(value: str) -> bool | None`：`"auto" -> None`, `"on" -> True`, `"off" -> False`；
  - `query` 子命令新增参数：
    - `--rerank-min-keep`（`type=int`, `default=DEFAULT_RERANK_MIN_KEEP`, `metavar="N"`）
    - `--brief-thinking` / `--codegen-thinking` / `--compiler-thinking` / `--judge-thinking` / `--rerank-thinking`（`choices=("auto", "on", "off")`, `default="auto"`）
  - `_llm(args)` 将 5 个解析后的三态值透传给 `LlmConfig.load(...)`；
  - `_query(args)` 将 `rerank_min_keep=args.rerank_min_keep` 透传给 `project.search(...)`。
- `scripts/evaluation.py`：
  - 顶部参数区新增并写清注释：
    - `RERANK_MIN_KEEP = 10`（Rerank 数量兜底底线，仅保最小返回条数，不保文件覆盖；0 关闭底线）
    - `BRIEF_ENABLE_THINKING: bool | None = None`
    - `CODEGEN_ENABLE_THINKING: bool | None = None`
    - `COMPILER_ENABLE_THINKING: bool | None = None`
    - `JUDGE_ENABLE_THINKING: bool | None = None`
    - `RERANK_ENABLE_THINKING: bool | None = None`
  - `main()` 入口校验 `RERANK_MIN_KEEP`（非负整数且非 `bool`）；
  - `_llm()` 将 5 个 `*_ENABLE_THINKING` 传入 `LlmConfig.load(...)`；
  - `_evaluate_query()` 接收 `rerank_min_keep: int = RERANK_MIN_KEEP` 并在支持该参数或 `**kwargs` 时透传给 `project.search(...)`；
  - 报告 `config` 与 `_start_viewer(meta)` 中新增 `"rerank_min_keep": RERANK_MIN_KEEP` 与：
    ```python
    "thinking": {
        "brief": BRIEF_ENABLE_THINKING,
        "codegen": CODEGEN_ENABLE_THINKING,
        "compiler": COMPILER_ENABLE_THINKING,
        "judge": JUDGE_ENABLE_THINKING,
        "rerank": RERANK_ENABLE_THINKING,
    }
    ```
  - 既有 `route_result["rerank"] = dict(rerank_info)`（`scripts/evaluation.py:553`）自动透传 Task 4 扩展的全部审计字段，无需改动其落盘路径。

- [x] **Step 1: 写失败测试。**
  - 在 `tests/unit/test_cli.py` 新增：
    - `test_query_cli_parses_per_stage_thinking_flags_and_rerank_min_keep`（验证默认全 `None` / `10`，以及传 `--rerank-thinking off --codegen-thinking on --rerank-min-keep 5` 后正确注入 `LlmConfig` 与 `project.search`）
  - 在 `tests/unit/test_evaluation_script.py` 新增：
    - `test_evaluation_llm_threads_per_stage_thinking_switches`
    - `test_evaluation_query_forwards_rerank_min_keep_and_preserves_rerank_audit`
    - `test_evaluation_report_config_records_thinking_and_rerank_min_keep`
- [x] **Step 2: 运行确认失败。** `conda run -n codesearch pytest tests/unit/test_cli.py tests/unit/test_evaluation_script.py -q`。
- [x] **Step 3: 最小实现。** 修改 `codesense/cli.py` 与 `scripts/evaluation.py`。
- [x] **Step 4: 验证绿灯。** `conda run -n codesearch pytest tests/unit/test_cli.py tests/unit/test_evaluation_script.py -q`。

---

## Task 6：全链路回归门禁、文档与 `CHANGELOG.md` 同步

**Files:**
- Modify: `docs/superpowers/specs/2026-12-08-tiered-rerank-and-per-stage-thinking-design.md`（更新状态为“已实现核心代码与单测；待执行拆分消融实验”）
- Modify: `CHANGELOG.md`（仅在全部测试与检查通过后追加条目）

- [x] **Step 1: 运行 QL 隔离契约门禁。** `conda run -n codesearch pytest tests/contract/test_ql_isolation.py -q`，确认 `codesense/ql/` 纯标准库零污染。
- [x] **Step 2: 运行相关单元测试全集。**
  ```bash
  conda run -n codesearch pytest \
    tests/unit/llm/ \
    tests/unit/ql/test_expansion_and_rerank.py \
    tests/unit/test_search.py \
    tests/unit/test_cli.py \
    tests/unit/test_evaluation_script.py -q
  ```
- [x] **Step 3: 运行代码检查与格式门禁。**
  ```bash
  conda run -n codesearch ruff check .
  conda run -n codesearch ruff format --check .
  ```
- [x] **Step 4: 同步设计文档状态与 `CHANGELOG.md`。** 记录 5 阶段 `enable_thinking`、温和分层 Rerank、参数化 `rerank_min_keep` 及 `SearchResult.rerank` 文件级/分层审计；不执行 `git commit` 或 `git push`。

---

## 实施后的拆分消融执行清单（对照设计文档 §4.3）

代码合入并通过 Task 6 门禁后，按以下顺序执行低成本正交消融（所有收益均为待验证假设）：

1. **阶段一（冻结完整 `pool_limit` 候选池，固定 `RERANK_MIN_KEEP=5`）**：
   - `R1`（旧 Prompt/原始顺序，`RERANK_ENABLE_THINKING=None`）vs `R2`（新分层 Prompt/稳定排序，`RERANK_ENABLE_THINKING=None`）→ 验证纯分层策略对 `dropped_files`、`File@20`、`File F1`、`MRR` 的净影响；
   - `R3`（旧 Prompt，`RERANK_ENABLE_THINKING=False`）vs `R4`（新分层 Prompt，`RERANK_ENABLE_THINKING=False`）→ 验证关闭 `rerank` 思考对耗时、Token 与排序质量的独立影响；
   - 在胜出组合上扫描 `RERANK_MIN_KEEP ∈ {0, 5, 10, 20}`，观察 `topped_up_count` 与 Recall/F1 权衡。
2. **阶段二（固定阶段一胜出 Rerank 配置）**：
   - `U1`（仅 `CODEGEN_ENABLE_THINKING=False`）→ 检查脚本合法率、修复次数、`pre_rerank File@20` 与耗时变化；
   - `U2`（`BRIEF_ENABLE_THINKING=False` + `CODEGEN_ENABLE_THINKING=False`）→ 测 `ultra-codegen` 端到端收益与质量稳定性；
   - `U3`（`COMPILER_ENABLE_THINKING=False`）→ 测 `planned` 路由；
   - `U4`（阶段二最优上游关闭组合 + `RERANK=False`）→ 测无 Rerank 极速模式。
