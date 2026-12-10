# Stage C：`ultra-codegen` 两阶段解耦与确定性索引探测（Retrieval Brief + Grounded Probe）实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. 配套设计文档见 [2026-12-06-ultra-codegen-brief-and-grounded-probe-design.md](../specs/2026-12-06-ultra-codegen-brief-and-grounded-probe-design.md)。Phase 1 已实现并修复审查发现；Phase 2 真实模型在线实验待手工触发，不自动提交或推送。

**Goal:** 将 `ultra-codegen` 升级为 `Retrieval Brief → 确定性 Grounded Probe → Grounded Script Synthesis` 架构：
1. 新增与 `planned` 解耦的 `RetrievalBrief` Strict Schema（含 `intent_kind`、相对于返回主体的 `core` / `context` 角色与原子词项规范化）及 `RetrievalBriefExtractor`；
2. 在 `codesense/ql/probe.py` 实现纯标准库确定性 `GroundedProbe`（严格复用与 `match()` 一致的过滤口径计算 `raw_df` / `eligible_df` / `eligible_icf`、共享单次 `TermResolver`、有界 1-hop 索引图关系证据与显式截断保护）；
3. 升级 `ScriptGenerator`（仅 `ultra-codegen` 注入 Brief + Probe，保持普通 `codegen` 与 `planned` 不变）；
4. 在 `codesense/search.py` 完成健壮回退编排（Brief 失败 → `codegen`，Probe 异常 → Brief-only，零命中正常传递）、独立审计状态字段、`enable_probe` / `precomputed_brief` 流水线参数注入，以及 viewer / `script_replay.py` 兼容验证。

**Architecture:** 严格遵守 `ARCHITECTURE.md`：`codesense/ql/probe.py` 与 `collect_term_hits` 扩展保持**纯标准库**（`tests/contract/test_ql_isolation.py` 强门禁），绝不导入 `pydantic` 或 `codesense.llm`；`codesense/llm/schema.py`、`brief.py`、`codegen.py` 承担 LLM Schema 与 Prompt；`codesense/search.py` 负责桥接、Target Guard、降级与可观测记录。

**Tech Stack:** Python >=3.10（conda `codesearch`）、标准库 QL、`pydantic`、`requests`、`pytest`、`ruff`。

---

## Global Constraints

- 运行命令前先激活 conda 环境 `codesearch`。
- `codesense/ql/` 严禁导入第三方库或 `codesense.search` / `codesense.llm` / `codesense.indexing`，每次修改 `ql/` 必须通过 `pytest tests/contract/test_ql_isolation.py`。
- 所有参数走流水线（函数参数 / 构造函数 / `ProbeConfig` 注入），不进硬编码配置文件，不写任何语言特判或特定词黑名单。
- **不修改 Stage B 已定型的排序权重与去重参数**，不改索引 `FORMAT_VERSION`，不改普通 `codegen` 与 `planned` 行为。
- **统计口径严格对齐 `match()`**：Probe 的 `eligible_df` 与 `eligible_icf` 必须经过与 `collect_term_hits` 相同的 `_too_generic` 与 `min_hit_score` 过滤；整体 `selectivity` 由 `eligible_icf` 计算，严禁取单落地词 `max(icf_ratio)`。
- **有界防爆与确定性**：不调用全量 `EdgeStore.degree()` 做 hub 判定，改为对 `out_edges`/`in_edges` 长度应用 `max_edges_scanned_per_dir` 保护；任何上限触发必须置 `truncated=True` 并记录 `truncation_reasons`；所有输出按确定性键排序。
- **独立审计与回退安全**：`probe_status` / `probe_error` / `probe_truncated` 独立于 `understanding["status"]`，Probe 异常回退 Brief-only 时不得把 `status` 标为 `"failed"`。
- 严格 TDD：每项任务先写失败单测并确认按预期失败，再最小实现直至绿灯；完成后通过 `ruff check .`、`ruff format --check .`、QL 隔离与全套相关单测。
- 未获授权不提交或推送；Phase 2 在线 4 组对照验收后再记录 `CHANGELOG.md`。

---

## 文件与职责

| 文件 | 操作与职责 |
| --- | --- |
| `codesense/ql/satisfiers/base.py` | `collect_term_hits` 增加可选参数 `resolver: TermResolver | None = None`（默认 `None` 向后兼容），供 `probe.py` 共享单次 `TermResolver` 缓存。 |
| `codesense/ql/probe.py` | **新建**（纯标准库）：`ProbeConfig`、`ProbeTerm`、`ProbeConcept`、`ProbeInput`、`TermProbe`、`ConceptProbe`、`BaseCandidatePreview`、`GraphEvidence`、`ProbeReport`（含 `to_dict()` 与 `render_for_prompt()`）及 `probe_brief(probe_input, ctx, config=None) -> ProbeReport`。 |
| `codesense/llm/schema.py` | 新增 `IntentKind`、`ConceptRole`、`BriefTerm`、`BriefConcept`、`RetrievalBrief`（含原子词项规范化、`core` 必选与关系端点校验）及 `retrieval_brief_response_format()`。 |
| `codesense/llm/brief.py` | **新建**：`RetrievalBriefExtractor`（Prompt 明确相对返回主体的 `core`/`context` 角色、原子词项规则、保守 Targets 规则；支持 Strict JSON Schema、`max_repairs=1`、失败安全返回 `None`）。 |
| `codesense/llm/__init__.py` | 导出 `RetrievalBriefExtractor` 及新增 `RetrievalBrief` 相关类型。 |
| `codesense/llm/codegen.py` | `_generation_prompt`、`ScriptGenerator.generate`、`ScriptGenerator.repair` 增加可选 `brief` 与 `probe` 参数（保留 `understanding` 兼容，普通 `codegen` 零变化），注入 Grounded Script Synthesis 原则与 `probe.render_for_prompt()`。 |
| `codesense/search.py` | `ultra-codegen` 切换为 `_extract_retrieval_brief → _resolve_understanding_target → probe_brief → _codegen`；实现完整回退矩阵（Brief 失败 → `codegen`，Probe 异常 → Brief-only，零命中正常传递）；新增 `enable_probe: bool = True`、`probe_config: ProbeConfig | None = None`、`precomputed_brief: RetrievalBrief | None = None`；新增 `ultra-codegen.brief.*` 与 `ultra-codegen.probe.*` 进度事件；记录 `schema="retrieval_brief:1"` 及独立 `probe_*` 审计字段。 |
| `evaluation/viewer/understanding.py` | 若 `record.probe` 存在，在折叠块内额外展示 `probe_status` / `probe_elapsed` / `probe_truncated` 及摘要内容（兼容历史报告）。 |
| `tests/unit/ql/test_probe.py`、`tests/unit/llm/test_brief.py`、`tests/unit/llm/test_codegen_prompt.py`、`tests/unit/test_search.py`、`tests/unit/evaluation/test_script_replay.py` | 补齐统计口径反例、共享缓存、图证据与 hub 截断、Schema 原子化、回退矩阵、`precomputed_brief` 复用及 `script_replay` 兼容测试。 |

依赖顺序：Task 1 → Task 2 → Task 3 → Task 4 → Task 5 → Phase 2 在线 4 组对照验收。

---

## Phase 1：代码实现与单元测试

### Task 1: `RetrievalBrief` Schema 与 `RetrievalBriefExtractor`

**Files:** Modify `codesense/llm/schema.py`, `codesense/llm/__init__.py`; Create `codesense/llm/brief.py`, `tests/unit/llm/test_brief.py`。

**Interfaces & Validation Rules:**
- `codesense/llm/schema.py` 新增：
  - `IntentKind`：`explore` / `locate_definition` / `trace_flow` / `find_callers_or_consumers` / `find_implementations`
  - `ConceptRole`：`core` / `context`
  - `BriefTerm(value, source, weight)`、`BriefConcept(name, concept, role, terms)`、`RetrievalBrief(intent_kind, concepts, relations, targets, criterion)`
  - `retrieval_brief_response_format() -> dict[str, object]`（`strict: True`）
  - `RetrievalBrief.validate_contract`（`model_validator(mode="after")`）：
    1. `concepts` 名称唯一且**至少包含 1 个 `ConceptRole.CORE`**；
    2. `relations` 端点校验（引用已知 concept、禁自环、至多 1 个 `$result`）；
    3. 原子词项规范化：若 `term.value.isidentifier()` 保持原样；否则若含空白或连字符（`re.split(r"[\s\-]+", value)`），拆为长度 `>= 2` 的原子片段继承原 `weight` / `source`；每个 concept 内按 `value.casefold()` 去重保留最大 `weight`（同分优先 `literal > synonym > derived`）；若某 concept 规范化后无有效词项则抛 `ValueError`；
    4. `targets` 保序去重。
- `codesense/llm/brief.py` 新增 `RetrievalBriefExtractor`：
  - 构造签名 `RetrievalBriefExtractor(config: LlmConfig, session: object | None = None, *, max_repairs: int = 1)`；
  - `extract(query, project, vocabulary, *, languages=()) -> RetrievalBrief | None`；
  - Prompt 明确：① `core` 对应返回主体、`context` 对应背景/限定（调用方/消费方在 `find_callers_or_consumers` 下属 `core`）；② 原子词项或合法标识符，禁连字符/空格短语与伪词根；③ 保留高区分度 query 原词；④ 沿用保守 Targets 规则；
  - 支持 schema 校验失败最多 `max_repairs` 次修复，请求异常或最终无效返回 `None` 并记录日志。

- [x] **Step 1: 写失败测试。** 创建 `tests/unit/llm/test_brief.py`：
  - `test_retrieval_brief_response_format_uses_strict_json_schema`；
  - `test_retrieval_brief_normalizes_hyphen_and_space_phrases_but_preserves_identifiers`：验证 `"personal-name"` → `["personal", "name"]`、`"subfield 6"` → `["subfield"]`、`"PlayIterator"` 与 `"run_state"` 原样保留，concept 内重复词保留最大权；
  - `test_retrieval_brief_requires_at_least_one_core_concept_and_valid_relations`：验证全 `context` 抛 `ValidationError`、未知端点/自环/双 `$result` 抛 `ValidationError`、`find_callers_or_consumers` 下调用方为 `core` 合法通过；
  - `test_brief_extractor_repairs_invalid_schema_once_and_degrades_on_failure`：mock session 验证首次 schema 失败后触发 1 次 repair 成功；二次失败或网络异常返回 `None`；
  - `test_brief_prompt_defines_core_relative_to_returned_answer`：断言 Prompt 不把调用方/消费方一刀切归为 `context`，并明确原子词项和保守 Targets 约束。
- [x] **Step 2: 运行失败用例。** `pytest tests/unit/llm/test_brief.py -q`，确认失败。
- [x] **Step 3: 最小实现。** 更新 `codesense/llm/schema.py`、`codesense/llm/__init__.py`，创建 `codesense/llm/brief.py`。
- [x] **Step 4: 验证。** `pytest tests/unit/llm/test_brief.py tests/unit/llm/test_compiler.py -q`，确认全绿且 `planned` 编译器未受影响。

---

### Task 2: `collect_term_hits` 共享 Resolver 与纯标准库 `GroundedProbe`（`codesense/ql/probe.py`）

**Files:** Modify `codesense/ql/satisfiers/base.py`; Create `codesense/ql/probe.py`, `tests/unit/ql/test_probe.py`。

**Interfaces & Exact Semantics:**
- `codesense/ql/satisfiers/base.py::collect_term_hits`：
  - 新增可选关键字参数 `resolver: TermResolver | None = None`，内部使用 `resolver = resolver or TermResolver(ctx)`（完全兼容所有既有调用方）。
- `codesense/ql/probe.py`（纯标准库，**严禁导入 `pydantic` / `codesense.llm` / `codesense.search`**）：
  - 数据类：`ProbeConfig`（含 `max_brief_terms=24`, `max_unlisted_query_terms=6`, `max_total_terms=30`, `example_max_df=60`, `example_min_icf=0.40`, `max_examples_per_term=3`, `max_base_candidates=10`, `max_graph_anchors=5`, `max_edges_scanned_per_dir=200`, `max_neighbors_per_group=4`, `max_total_neighbors=32`, `max_path_chars=120`, `max_rendered_chars=10_000` 及 `__post_init__` 合法性校验）、`ProbeTerm`、`ProbeConcept`、`ProbeInput`、`LandedSurface`、`TermProbe`、`ConceptProbe`、`BaseCandidatePreview`、`GraphEvidence`、`AnchorGraphDigest`、`ProbeReport`；
  - `probe_brief(probe_input: ProbeInput, ctx: EvalContext, config: ProbeConfig | None = None) -> ProbeReport`：
    1. 创建唯一 `resolver = TermResolver(ctx)` 贯穿全流程；
    2. **Term Grounding**：
       - 对每个词计算 `raw_df`（`resolver.resolved_postings(val)` 去重符号数）与真实 `match()` 过滤口径（调用 `collect_term_hits(..., weight=0.5, resolver=resolver)`）的 `eligible_df`；
       - 按有效覆盖率计算 `eligible_icf = max(0.0, log(N / eligible_df) / log(N))`（`N = ctx.population > 1` 且 `eligible_df > 0`，否则 `0.0`），基于 `eligible_icf` 判定 `selectivity`（`"miss"` / `"high"` / `"medium"` / `"generic"`）；
       - 汇总有效落地词 `(target, reason, df, icf_ratio)`；
       - 当 `0 < eligible_df <= config.example_max_df` 且 `eligible_icf >= config.example_min_icf` 时抽取最多 `max_examples_per_term` 个代表符号（完整相对路径，超 `max_path_chars` 时中段省略）；
       - 抽取被 Brief 遗漏的高信号 query 原词 `unlisted_query_terms`（去停用词、排除已探测词、仅保留 `eligible_df > 0` 且 `eligible_icf >= config.example_min_icf`，受 `max_unlisted_query_terms` 与 `max_total_terms` 约束，超限记录 `truncation_reasons`）；
    3. **Concept Coverage & Mini-Base Preview**：
       - 复用同一 `resolver` 经 `collect_term_hits` 统计各 `ProbeConcept` 命中数与 `kind` 分布；
       - 合并所有 `role == "core"` 词项（同词取最大权）构建单宽底盘 `Frag`（经共享 `resolver`），执行 `cohere(..., ctx)` 后按 Stage B `rank_score(..., dedup_cross_unit=ctx.dedup_cross_unit_terms, kind_multipliers=low_priority_kind_multipliers(ctx, probe_input.target))` 排序，产出 `zero_hits`、`top20_kinds` 与 Top-`max_base_candidates` 预览（含完整相对路径）；
    4. **1-Hop 索引图关系证据摘要**：
       - 从 Mini-Base Top-20 选最多 `max_graph_anchors` 个锚点（跳过 `kind == "file"`，优先不同文件/不同 `kind`）；
       - 直接查 `out_edges`/`in_edges`（按 `contains`、`calls`、`references`、`extends`/`implements`/`overrides` 分组），**不调用 `EdgeStore.degree()`**；单方向边数超过 `max_edges_scanned_per_dir` 时标记 `hub_skipped` 与 `truncated=True`；
       - 每条 `GraphEvidence` 保留 `source`、`edge`、`direction`、`target`（完整相对路径）、`confidence`、`in_probe_pool`，按 `in_probe_pool > -confidence > callable/type > symbol_id` 排序，遵守 `max_neighbors_per_group` 与 `max_total_neighbors`；
    5. **`ProbeReport.render_for_prompt()`**：输出高信息密度纯文本；若超过 `config.max_rendered_chars`，按低优先级裁剪并在文本末尾附加 `[Probe output truncated: ...]`，同时置 `truncated=True`。

- [x] **Step 1: 写失败测试。** 创建 `tests/unit/ql/test_probe.py`：
  - `test_probe_distinguishes_raw_df_from_eligible_df_when_filtered_to_zero`（复现评审反例 1：Resolver 返回低 ICF 扩展 posting，但实际 `match()` 为 0 → `raw_df > 0`, `eligible_df == 0`, `eligible_icf == 0.0`, `status == "miss"`）；
  - `test_probe_selectivity_uses_eligible_coverage_not_max_surface_icf`（复现评审反例 2：801/1000 符号覆盖 + 1 个罕见落地词 → `eligible_df == 801`, `eligible_icf < 0.1`, `selectivity == "generic"`）；
  - `test_probe_surfaces_unlisted_high_signal_query_terms`（验证被 Brief 漏掉的高区分度 query 原词进入 `unlisted_query_terms`，停用词与高 `df` 泛词不进入）；
  - `test_probe_reuses_single_term_resolver_without_redundant_lookups`（统计 `PostingIndex.lookup` 调用次数，确认每个落地词条仅查盘一次）；
  - `test_probe_graph_digest_preserves_edge_direction_confidence_and_full_relative_path`（覆盖 `contains`/`calls`/`references`/`implements`/`overrides`、跨概念桥接邻居优先、不调用 `EdgeStore.degree()`、超 `max_edges_scanned_per_dir` 触发 hub 截断并标记 `truncated=True`）；
  - `test_probe_handles_zero_hits_and_enforces_rendered_char_budget`（验证全零命中时 `zero_hits=True` 正常返回；验证超 `max_rendered_chars` 确定性截断并输出标记）。
- [x] **Step 2: 运行失败用例。** `pytest tests/unit/ql/test_probe.py -q`，确认失败。
- [x] **Step 3: 最小实现。** 更新 `codesense/ql/satisfiers/base.py`，创建 `codesense/ql/probe.py`。
- [x] **Step 4: 验证。** `pytest tests/contract/test_ql_isolation.py tests/unit/ql/test_probe.py tests/unit/ql/test_unit_eval.py -q`，确认全绿且 QL 纯标准库门禁通过。

---

### Task 3: Step 2 Grounded Script Synthesis 提示集成（`codesense/llm/codegen.py`）

**Files:** Modify `codesense/llm/codegen.py`, `tests/unit/llm/test_codegen_prompt.py`。

**Interfaces:**
- `_generation_prompt(...)`、`ScriptGenerator.generate(...)`、`ScriptGenerator.repair(...)`：
  - 新增可选关键字参数 `brief: RetrievalBrief | None = None`、`probe: ProbeReport | None = None`（保留既有 `understanding: QueryUnderstandingResult | None = None` 向后兼容）；
  - 当 `brief is None` 且 `probe is None` 且 `understanding is None` 时，普通 `codegen` Prompt 逐字不变；
  - 当提供 `brief` 时，注入精简 `Retrieval Brief` JSON 与 Grounded 合成原则（明确相对返回主体的 `core` vs `context` 用法、利用 `unlisted_query_terms`、剔除 `miss`/低区分度词、将图摘要视为索引中的关系证据且缺边不等于无关系）；若 `probe is not None`，紧随附加 `probe.render_for_prompt()`；
  - `repair(...)` 复用同一 `_generation_prompt`，保证修复阶段完整保留 Brief 与 Probe。

- [x] **Step 1: 写失败测试。** 在 `tests/unit/llm/test_codegen_prompt.py` 新增：
  - `test_plain_codegen_prompt_is_unchanged_without_brief_or_probe`；
  - `test_generation_and_repair_prompts_include_brief_and_probe_evidence`（验证 `Brief-only` 与 `Brief + Probe` 两种形态、验证 repair 保留 Probe 文本、验证 Prompt 明确“缺边不代表不存在关系”与“调用方/消费方可作为 core”）。
- [x] **Step 2: 运行失败用例。** `pytest tests/unit/llm/test_codegen_prompt.py -k "brief_or_probe or brief_and_probe" -q`，确认失败。
- [x] **Step 3: 最小实现。** 更新 `codesense/llm/codegen.py`。
- [x] **Step 4: 验证。** `pytest tests/unit/llm/test_codegen_prompt.py -q`，确认全绿。

---

### Task 4: `codesense/search.py` 编排、健壮回退、审计字段与 Viewer / Replay 兼容

**Files:** Modify `codesense/search.py`, `evaluation/viewer/understanding.py`, `tests/unit/test_search.py`, `tests/unit/evaluation/test_script_replay.py`。

**Interfaces:**
- `codesense/search.py::search(...)` 新增可选关键字参数（流水线注入，默认值保持生产即开）：
  - `enable_probe: bool = True`
  - `probe_config: ProbeConfig | None = None`
  - `precomputed_brief: RetrievalBrief | None = None`（仅作用于 `ultra-codegen`；提供时跳过 Step 1 LLM 调用、直接走 Target Guard + Probe + Step 2，支撑 4 组消融复用完全相同的 Brief）
- `codesense/search.py::_extract_retrieval_brief(...)`：
  - 调用 `RetrievalBriefExtractor(llm).extract(...)`，发出 `ultra-codegen.brief.start` / `done` 进度事件；
  - 构造 `understanding_record`（`schema="retrieval_brief:1"`, `status`, `elapsed`, `result`, `probe_status="skipped"`, `probe_elapsed=0.0`, `probe_truncated=False`, `probe_error=None`, `probe=None`, `error`）。
- `codesense/search.py` 回退矩阵：
  - Brief 失败 → `status="failed"`，记录 `preparation_notes`，回退普通 `codegen`；
  - Brief 成功 → 走 `_resolve_understanding_target` 校正 `targets` 并写 `effective_targets` / `target_adjustments`；
  - 若 `enable_probe=True`：在独立 `try/except Exception` 中运行 `probe_brief(...)`（发出 `ultra-codegen.probe.start/done/failed`）：
    - 成功（含零命中或截断）：写 `probe_status="completed"`, `probe_elapsed`, `probe_truncated=probe.truncated`, `probe=probe.to_dict()`；
    - 异常：写 `probe_status="failed"`, `probe_error=f"{type(exc).__name__}: {exc}"`, `probe=None`，记录 `preparation_notes`，**保持 `status="completed"` 并继续以 Brief-only 执行 Step 2**；
  - `_codegen(...)` 接收并透传 `brief` 与 `probe` 给 `ScriptGenerator.generate` / `repair`（保留既有 `understanding` 参数兼容旧测试）。
- `evaluation/viewer/understanding.py`：
  - 在 `<details>` 摘要与内容区兼容展示可选 `record.probe_status`、`record.probe_elapsed`、`record.probe_truncated`、`record.probe_error` 与 `record.probe` JSON（旧报告无这些字段时显示不变）。

- [x] **Step 1: 写失败测试。**
  - 在 `tests/unit/test_search.py` 新增/更新 `ultra-codegen` 测试：
    - `test_ultra_codegen_runs_brief_probe_and_grounded_synthesis`：验证全链路、进度事件、`understanding_record` 全部字段（`schema`, `status`, `probe_status`, `probe_elapsed`, `probe_truncated`, `effective_targets`, `probe`）；
    - `test_ultra_codegen_falls_back_to_brief_only_when_probe_raises`：mock `probe_brief` 抛异常，断言不降级回 `codegen`、保持 `route == "ultra-codegen"`、`understanding["status"] == "completed"`、`understanding["probe_status"] == "failed"`、Step 2 收到 `brief` 且 `probe=None`；
    - `test_ultra_codegen_passes_zero_hit_probe_as_completed_evidence`：验证零命中 Probe 保持 `probe_status="completed"` 与 `probe["zero_hits"] is True`，正常传给 Step 2；
    - `test_ultra_codegen_supports_enable_probe_false_and_precomputed_brief_reuse`：验证 `enable_probe=False` 与 `precomputed_brief` 复用（跳过 Step 1 LLM 调用）；
    - `test_ultra_codegen_still_falls_back_to_codegen_when_brief_fails`：验证 Brief 失败平滑降级 `codegen` 且 `status="failed"`。
    - 同步调整依赖旧 `ultra-codegen` 调用 `QueryUnderstanding.understand` 的既有单测（`planned` 仍调用 `QueryUnderstanding.understand`，不受影响）。
  - 在 `tests/unit/evaluation/test_script_replay.py` 新增：
    - `test_replay_supports_retrieval_brief_records_and_probe_failure_does_not_mark_brief_failed`：验证 `retrieval_brief:1` 格式报告（含 `probe_status="failed"` 但 `status="completed"` 及 `effective_targets=[]`）的批量重放与独立导出均正确识别为 `ultra-codegen` 且保留 `effective_targets`。
- [x] **Step 2: 运行失败用例。** `pytest tests/unit/test_search.py tests/unit/evaluation/test_script_replay.py -k "ultra_codegen or retrieval_brief" -q`，确认失败。
- [x] **Step 3: 最小实现。** 更新 `codesense/search.py` 与 `evaluation/viewer/understanding.py`。
- [x] **Step 4: 全量门禁验证。** 激活 `codesearch` 后依次执行：
  - `pytest tests/contract/test_ql_isolation.py`
  - `ruff check .`
  - `ruff format --check .`
  - `pytest tests/unit/ql/ tests/unit/llm/ tests/unit/test_search.py tests/unit/evaluation/ -q`
  确认全部通过。

---

## Phase 2：控制变量 4 组在线对照验收与收尾（手工触发）

完成 Phase 1 且所有单测与门禁绿灯后，按 Spec 第 6 节的预先约定标准执行在线验收：

1. **Python 4 组在线对照**（固定模型 `qwen3.7-plus`，冻结 `outputs/taskflow_python/codesense-task-query-1204.jsonl`）：
   - 组 A（普通 `codegen`）、组 B（`1206-2` 旧 `ultra-codegen` 基线）、组 C（新 `ultra-codegen` `enable_probe=False`）、组 D（新 `ultra-codegen` `enable_probe=True`，**通过 `precomputed_brief` 复用组 C 的完全相同 16 份 `RetrievalBrief`**）；
   - 同步校验 `lexical` 与 `1206-2` 零漂移；
   - 输出 4 组 `primary`/`final` 全指标、降级率、repair 次数、分阶段耗时、Prompt/Completion token 实测值与 16 题 per-query 涨跌归因；
   - 核验预设门槛：组 D vs 组 B 满足 `Fn@20 >= +5.0 pp`、`Fn@10 >= +4.0 pp`、`Cls@20 >= +0.0 pp`、`File@20` 回撤 `<= 2.0 pp`、`MRR` 回撤 `<= 3.0 pp`；组 D vs 组 C 至少 1 项核心指标净增 `>= +2.0 pp` 且无 `> 2.0 pp` 回撤。
2. **Java 跨语言验收**（`outputs/open_swe_traces`，固定 `qwen3.7-plus` 12 题）：
   - 验证组 D 相对同模型基线在 `File@20`、`Fn@20`、`Cls@20`、`MRR` 上均无 `> 2.0 pp` 回撤。
3. **更新 `CHANGELOG.md`**：
   - 仅在完成实现与双语言在线验收结论明确后，一次性记录 Stage C 架构改动、4 组实测数据与已知边界。
4. **后续模型扩展实验（Stage C 稳定后）**：
   - 在冻结代码与 benchmark 上更换更强编码/推理模型跑一轮，对比 `lexical`、`codegen` 与 `ultra-codegen` 的模型能力扩展曲线。

## 执行记录（2026-12-06）

- Phase 1 四项任务完成；纯标准库数据契约与渲染拆至 codesense/ql/probe_model.py，入口仍为 codesense/ql/probe.py。
- 普通 codegen Prompt 字节快照未变；Python 1206-2 的 lexical 16/16 精确复现命中及分数。
- 相关套件 1345 passed（排除 6 项 slow 与 1 项已知 viewer 手动默认路径断言）；完整 pytest 保留本轮前相同 4 项失败，无新增失败。独立审查发现成功 Probe 的 Element.modifiers 无法 JSON 序列化，已改为精简符号身份并补齐成功落盘、批量重放和独立导出测试；另修复遗漏 query 原词的大小写去重及路径/样例截断标记。审查 agent 因用量限制提前结束，余项由实现者自查完成。
- Phase 2 尚未执行：未调用真实模型、未更新 Stage C 的 CHANGELOG 实测条目，也不据离线契约测试宣称检索收益。

### 使用与边界

- `Project.search(query, route="ultra-codegen")` 默认启用 Brief + Probe；`enable_probe=False` 仅保留 Brief。
- `probe_config=ProbeConfig(...)` 注入预算；`precomputed_brief=RetrievalBrief.model_validate(saved_record["result"])` 支持相同 Brief 的两组对照。类型从 codesense.ql.probe / codesense.llm 导入。
- 保留原始 result 与有效 effective_targets，Probe 抛异常不会污染 Brief 的 status；正常零命中和截断均作为证据传入脚本生成及修复。
- 图摘要只保证返回邻接后的处理有界；现有 EdgeStore 获取邻接时仍可能扫描 hub，未承诺常数延迟。
- 相关测试排除了既有 viewer 默认路径断言；完整 pytest 未过滤，并记录四项既有失败：`test_timeout_kills_child_and_keeps_partial_output`、`test_benchmark_viewer_keeps_independent_repository_relative_default`、`test_user_home_paths_expand_before_repository_resolution`、`test_sequential_summary_reports_two_stage_call_breakdown`。
- 实施保留现有 dirty dev 与改前快照，不提交；纯 QL contracts/rendering 拆为内部 probe_model 模块，使用标准计分辅助函数避免第二个 Resolver；计划依赖列表中的 Task5 是笔误，按实际四个任务执行。真实模型在线四组对照仍需手工触发，未依据离线测试写入 Stage C 收益结论。

最终验证：`ruff check .`、`ruff format --check .`、`git diff --check` 通过；完整 `pytest` 为 **1928 passed / 4 项既有失败 / 118 deselected**，无新增失败。相关套件 **1345 passed / 7 deselected**。日志保存在本计划的 `.superpowers/sdd/2026-12-06-ultra-codegen-brief-and-grounded-probe/` 工作目录中。
