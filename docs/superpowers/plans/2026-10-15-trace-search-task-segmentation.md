# Trace Search Task Segmentation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 从一条 Open-SWE Java trace 中抽取多个独立搜索任务，每个任务生成一条语义 query 和经片段内证据确认的文件/函数答案，并按任务记录 CodeSense 的搜索质量与耗时。

**Architecture:** 第一次 LLM 调用只返回 `event_ids + summary` 任务集合；程序校验 event 与工具结果关联，并用原 trace 的搜索 producer 顺序、片段内使用证据和已有 `FunctionGrounder` 构造答案。第二次 LLM 对每个有效任务只读取 issue 和对应 event，生成一条 query。现有命令级 mining API 保持可用；任务记录增量扩展 JSONL、viewer 和 evaluator。

**Tech Stack:** Python 3.11、OpenAI-compatible `QueryGenerator`、dataclasses、Java AST `FunctionGrounder`、pytest、ruff

**Spec:** `docs/superpowers/specs/2026-10-15-trace-search-task-segmentation-design.md`

## Global Constraints

- 执行代码前在独立 worktree 工作；用 `superpowers:using-git-worktrees` 建立或复用工作树，基于当前 `dev`，不覆盖主工作树的用户改动。
- 运行 Python、ruff 和 pytest 前激活 conda 环境 `codesearch`；密钥只从 `CODESENSE_API_KEY`/现有未跟踪密钥加载方式读取，不写入仓库。
- benchmark 逻辑沿用仓库现有 `evaluation/` 包；入口脚本只负责参数、依赖注入与输出。保留用户已选的手工参数入口，不添加 CLI 框架。
- 不执行 trace 中的 shell 命令；不把 reference patch、最终 `trace_answer` 或另一任务的 event 传给第二次 LLM。
- 主 gold 只含生产 Java 文件；函数仍需片段内精确读取、片段内更晚独立使用、base-commit AST 存在。
- 无 gold 的任务在第二次 LLM 调用前跳过；单任务失败不影响同 trace 的其他任务。
- 在线耗时围绕一次 `Project.search` 测量；离线索引准备与 benchmark 挖掘时间单列，不进入在线搜索耗时。
- 首次分片 prompt 的每段文本最多 4000 字符、总长最多 200000 字符；入口注入该上限，超限跳过 trace 并记 `trace_too_large`。
- 使用测试先行；提交前运行 `ruff check .`、`ruff format --check .`、`pytest`。不提交输出 JSONL、模型、密钥或本地仓库缓存。

## Review Focus

- 同一 assistant event 的两个搜索调用若分别进入不同任务，必须靠各自 `tool_call_id`/结果识别；没有可靠关联时跳过任务。Task 1 的多调用测试固定。
- 稀疏片段漏掉中间同文件的新搜索时，后续读取不能回填旧任务的 gold。Task 2 的 producer supersession 测试固定。
- 精确读取单个函数之后没有更晚使用，函数仍不能进 gold；只有片段外确认也不行。Task 2 的函数门禁测试固定。
- LLM 返回未知 event ID、重复搜索归属或非法 JSON，必须有明确 skip reason，且有效任务继续处理。Task 1 与 Task 3 的测试固定。
- `codegen` 请求降级到 `lexical` 时，仍报告实际准确率和耗时，但 route fidelity 为 false。Task 5 的汇总测试固定。

---

## 执行前检查

- [ ] 核对 worktree 分支、`git status` 和 spec；确认没有覆盖用户改动。
- [ ] 激活 `codesearch` 后运行现有定向测试，记录基线：`pytest tests/unit/evaluation/test_query_mining.py tests/unit/evaluation/test_trace_search.py tests/unit/test_mine_trace_queries_script.py tests/unit/test_evaluation_script.py -q`。

### Task 1：任务分片 prompt、解析与校验

**Files:**
- Create: `evaluation/task_segmentation.py`
- Modify: `evaluation/models.py`
- Create: `tests/unit/evaluation/test_task_segmentation.py`

**Interfaces:**
- Produces: `SearchTaskSegment(event_ids: tuple[int, ...], summary: str)`，放在 `evaluation/models.py`。
- Produces: `build_segmentation_prompt(case: TraceCase, *, prompt_version: str, max_prompt_chars: int) -> str`；超限抛 `ValueError("trace_too_large")`。
- Produces: `parse_task_segments(case: TraceCase, raw: str | None) -> TaskSegmentation`；`TaskSegmentation` 含 `segments` 与 `skip_reasons`。
- Consumes: `find_search_episodes(case.events)` 和搜索调用/工具结果的现有绑定规则。

- [ ] **Step 1: 写失败测试。** `test_task_prompt_renders_all_assistant_tool_event_ids_without_system_user_or_patch` 断言 issue、所有可用 event ID、动作和结果都在首次 prompt，system/user 和 patch 不在；超预算时返回明确 `trace_too_large` 错误，不静默删掉 event。
- [ ] **Step 2: 写分片解析失败测试。** `test_segments_accept_sparse_events_and_sort_by_first_search` 断言稀疏 ID 和两任务按首个搜索排序；`test_segments_reject_unknown_duplicate_or_missing_result` 断言非法 ID、同搜索跨任务重复和缺少绑定结果分别记 skip reason；`test_segments_disambiguate_same_event_by_tool_call_id` 覆盖有/无可靠调用结果关联的多调用情况。
- [ ] **Step 3: 跑测试确认 RED。** Run: `pytest tests/unit/evaluation/test_task_segmentation.py -q`。Expected: 缺少接口或断言失败。
- [ ] **Step 4: 实现最小分片模块。** 首次 prompt 返回 `{"tasks":[{"event_ids":[...],"summary":"..."}]}`；每段文本最多 4000 字符、整段最多 `max_prompt_chars`；解析复用现有 JSON 提取习惯，按原始 `TraceEvent.index` 还原事件；不从 summary 推断答案；不包含最终 `finish` event。
- [ ] **Step 5: 跑测试确认 GREEN。** Run: `pytest tests/unit/evaluation/test_task_segmentation.py -q`。Expected: PASS。
- [ ] **Step 6: 提交。** `git add evaluation/task_segmentation.py evaluation/models.py tests/unit/evaluation/test_task_segmentation.py`，提交信息：`feat(evaluation): extract semantic search tasks from traces`。

### Task 2：片段内证据与任务级 gold

**Files:**
- Modify: `evaluation/trace_search.py`
- Create: `evaluation/task_supervision.py`
- Modify: `tests/unit/evaluation/test_trace_search.py`
- Create: `tests/unit/evaluation/test_task_supervision.py`

**Interfaces:**
- Consumes: Task 1 的 `SearchTaskSegment`、现有 `SearchEpisode`、`CodeLocation`、`UsageEvidence` 与 `FunctionGrounder`。
- Extends: `supervise_search_episodes(case: TraceCase, *, grounder: FunctionGrounder | None = None, strict_functions: bool = False, allowed_event_ids: frozenset[int] | None = None, include_final_answer: bool = True) -> SupervisionBatch`；默认值保持旧调用行为。
- Produces: `supervise_search_task(case: TraceCase, segment: SearchTaskSegment, *, grounder: FunctionGrounder | None = None, strict_functions: bool = True) -> SupervisedTask | None`；`SupervisedTask` 包含 `answer`、`candidate_answers`、`usage_evidence`、`search_event_indices`、`result_event_indices`。

- [ ] **Step 1: 写片段证据失败测试。** `test_task_merges_two_searches_into_one_file_and_function_gold` 使用两次搜索、精确读取和更晚使用；断言同一文件/函数去重且无证据命中保留 candidate。
- [ ] **Step 2: 写隔离失败测试。** `test_task_excludes_evidence_from_other_task`、`test_task_uses_global_latest_producer_when_middle_search_is_omitted` 和 `test_task_requires_read_and_confirmation_inside_segment` 分别覆盖跨任务证据、稀疏片段的新 producer、单函数读取及片段外确认；`finish` 只给 `trace_answer`，不提升任务 gold。
- [ ] **Step 3: 跑测试确认 RED。** Run: `pytest tests/unit/evaluation/test_task_supervision.py tests/unit/evaluation/test_trace_search.py -q`。Expected: 新测试失败，旧测试仍可运行。
- [ ] **Step 4: 实现证据范围。** 在完整 trace 上保留所有搜索 producer 的顺序；只允许 `allowed_event_ids` 中的读取/确认 event 更新本任务证据，关闭任务级 `final_answer` 确认。默认参数不改变旧 episode 行为。
- [ ] **Step 5: 实现任务归并。** 从已选搜索调用的工具结果解析候选；将本任务内各 producer 的 gold 按路径合并、函数去重；剩余候选按路径去重并与 gold 互斥。复用按文件缓存的 `FunctionGrounder`；无 gold 返回 `None`。
- [ ] **Step 6: 跑测试确认 GREEN。** Run: `pytest tests/unit/evaluation/test_task_supervision.py tests/unit/evaluation/test_trace_search.py -q`。Expected: PASS。
- [ ] **Step 7: 提交。** `git add evaluation/trace_search.py evaluation/task_supervision.py tests/unit/evaluation/test_trace_search.py tests/unit/evaluation/test_task_supervision.py`，提交信息：`feat(evaluation): ground answers within semantic tasks`。

### Task 3：每个任务一次 query 生成及 JSONL 契约

**Files:**
- Modify: `evaluation/query_mining.py`
- Modify: `evaluation/models.py`
- Modify: `tests/unit/evaluation/test_query_mining.py`
- Modify: `tests/unit/evaluation/test_models.py`

**Interfaces:**
- Produces: `build_task_query_prompt(case: TraceCase, segment: SearchTaskSegment, *, prompt_version: str) -> str`。
- Produces: `mine_task_queries(case: TraceCase, generator: QueryGenerator, *, segmentation_prompt_version: str, query_prompt_version: str, max_segmentation_prompt_chars: int, grounder: FunctionGrounder | None = None, strict_functions: bool = True) -> MiningBatch`。
- Consumes: Task 1 的 `parse_task_segments()`、Task 2 的 `supervise_search_task()` 和现有 `GeneratedQuery` 解析/语义门禁。

- [ ] **Step 1: 写两次调用失败测试。** `test_mine_task_queries_calls_segmenter_once_then_query_model_per_valid_task` 断言一条 trace 首次生成任务列表，后续只为两个有 gold 的任务各调用一次；无 gold 任务不触发第二次调用。
- [ ] **Step 2: 写 prompt 与 schema 失败测试。** `test_task_prompt_contains_only_issue_and_selected_events` 断言另一任务、patch 和独立 trace answer 不在第二次 prompt；`test_task_record_has_segment_fields_and_stable_id` 断言 `strategy`、`segment_event_indices`、`segment_summary`、`source_event_indices`、`result_event_indices` 与旧字段序列化正确；`test_invalid_query_does_not_drop_other_tasks` 固定局部失败。
- [ ] **Step 3: 跑测试确认 RED。** Run: `pytest tests/unit/evaluation/test_query_mining.py tests/unit/evaluation/test_models.py -q`。Expected: 新测试失败。
- [ ] **Step 4: 实现 prompt 与编排。** 第一调用输出直接进入 Task 1 解析；对每个合法分片先运行 Task 2 答案门禁，再调用第二次模型并沿用 `_parse_result()` / `_query_error()`。`query_id` 使用排序后 `trajectory_id:task:<zero-based-index>`；provenance 记录两版 prompt、模型、原始分片输出和跳过原因，不存密钥。
- [ ] **Step 5: 实现新字段序列化。** `PreparedQuery` 新增 `segment_event_indices: tuple[int, ...] = ()` 和 `segment_summary: str = ""`；旧记录读取方对缺失字段保持兼容。
- [ ] **Step 6: 跑测试确认 GREEN。** Run: `pytest tests/unit/evaluation/test_query_mining.py tests/unit/evaluation/test_models.py -q`。Expected: PASS，旧 `mine_queries()` 测试不变。
- [ ] **Step 7: 提交。** `git add evaluation/query_mining.py evaluation/models.py tests/unit/evaluation/test_query_mining.py tests/unit/evaluation/test_models.py`，提交信息：`feat(evaluation): generate one query per search task`。

### Task 4：入口与可读性

**Files:**
- Modify: `scripts/mine_trace_queries.py`
- Modify: `evaluation/query_viewer.py`
- Modify: `tests/unit/test_mine_trace_queries_script.py`
- Modify: `tests/unit/evaluation/test_query_viewer.py`

**Interfaces:**
- Consumes: Task 3 的 `mine_task_queries()` 和现有 `clean_record()` / `resolve_repo()`。
- Produces: 一行一任务的新 benchmark JSONL；query viewer 可从同一文件显示 trace → task → 所选 event / query / gold。

- [ ] **Step 1: 写入口失败测试。** `test_script_writes_one_row_per_valid_task_and_counts_skips` 断言一条 trace 的两任务写两行、每行共享 `trace_answer` 且 summary 统计任务数；`test_dry_run_emits_first_stage_prompt_only` 断言未调用 LLM 时只可预览首次分片 prompt，不伪造第二次 prompt。
- [ ] **Step 2: 写 viewer 失败测试。** 用含两条同 `trajectory_id` 的任务记录，断言导航展开两条 task、卡片展示 `segment_summary` 和全部 `segment_event_indices` 选中的原始 event；旧 JSONL 无新字段仍能显示。
- [ ] **Step 3: 跑测试确认 RED。** Run: `pytest tests/unit/test_mine_trace_queries_script.py tests/unit/evaluation/test_query_viewer.py -q`。Expected: 新测试失败。
- [ ] **Step 4: 实现最小入口适配。** 现有手工参数保留；为任务 benchmark 使用单独输出路径和两版 prompt version；复用仓库/AST 缓存、`clean_record()`；`DRY_RUN` 输出首次分片 prompt 与 trace ID。脚本不承载分片、query 或答案规则。
- [ ] **Step 5: 实现 viewer 增量展示。** 导航使用 summary 作任务标题，card 显示所选稀疏 event，保留旧字段回退。
- [ ] **Step 6: 跑测试确认 GREEN。** Run: `pytest tests/unit/test_mine_trace_queries_script.py tests/unit/evaluation/test_query_viewer.py -q`。Expected: PASS。
- [ ] **Step 7: 提交。** `git add scripts/mine_trace_queries.py evaluation/query_viewer.py tests/unit/test_mine_trace_queries_script.py tests/unit/evaluation/test_query_viewer.py`，提交信息：`feat(evaluation): expose task-level trace queries`。

### Task 5：任务级耗时报告与验收

**Files:**
- Modify: `scripts/evaluation.py`
- Modify: `tests/unit/test_evaluation_script.py`
- Update: `experiments/README.md`，记录人工抽查与指标口径；不提交生成数据。

**Interfaces:**
- Consumes: 每条任务的 `query`、`answer`、`trace_answer`、`base_commit`；现有 `Project.search()` 与 `_score()`。
- Produces: 每任务每 route 的 `wall_elapsed`，以及 `_summarize()` 中有效任务的耗时统计；保留 `result.elapsed` 和 `route_fidelity`。

- [ ] **Step 1: 写耗时失败测试。** `test_evaluate_query_records_wall_elapsed_for_one_search_call` 用可控 clock 和 fake Project 断言每 route 只调用一次、记录 `wall_elapsed`，索引准备不在计时范围；`test_summary_reports_time_only_for_completed_queries` 用完成样本 `[1, 2, 4, 8]` 秒固定均值 `3.75`、中位数 `3`、nearest-rank P95 `8`，错误与 skip 不入汇总但错误行保留 wall-clock。
- [ ] **Step 2: 写 fallback 失败测试。** `test_summary_keeps_fallback_latency_and_flags_route` 断言请求 `codegen`、实际 `lexical` 时保存耗时和准确率，并计入 `degraded`，不得作为 faithful codegen 样本。
- [ ] **Step 3: 跑测试确认 RED。** Run: `pytest tests/unit/test_evaluation_script.py -q`。Expected: 新测试失败。
- [ ] **Step 4: 实现计时与汇总。** 用 `time.perf_counter()` 包围单次 `project.search()`，包括抛异常路径；现有 `result.elapsed` 原样保留；summary 对完成任务输出 wall-clock 和 search elapsed 的平均值、中位数与 nearest-rank P95，另输出仅 faithful route 的 wall-clock 分布，空样本为 `None`。保留当前 Recall/Precision、route fidelity 与 trace-answer coverage。
- [ ] **Step 5: 更新实验记录说明。** 记录任务级准确率、函数 gold 覆盖率、调用次数、耗时分布、索引构建耗时另列，以及人工审查的错分片/错配/证据越界样本。与旧命令级 benchmark 并列，不混合平均。
- [ ] **Step 6: 跑测试确认 GREEN。** Run: `pytest tests/unit/test_evaluation_script.py -q`。Expected: PASS。
- [ ] **Step 7: 全量验收。** Run: `ruff check .`、`ruff format --check .`、`pytest`。Expected: 三项均通过；另用少量 resolved Java trace 手工检查生成片段、query、文件/函数证据链与 viewer，实际 LLM 调用仅在环境 key 可用时运行。
- [ ] **Step 8: 提交。** `git add scripts/evaluation.py tests/unit/test_evaluation_script.py experiments/README.md`，提交信息：`feat(evaluation): report task-level search latency`。

## 完成条件与交接

- 一条 trace 的多个搜索命令可被归并为独立任务，每个有效任务只有一条 query 和一份片段级 gold。
- 原始 event ID、两次 prompt、分片 summary、搜索结果与使用证据在 JSONL/viewer 中可核对。
- 严格函数链条没有被跨任务事件或最终回答绕过；旧命令级 API 与旧 JSONL 仍可读取。
- 任务级准确率与耗时来自同一次 `Project.search`；route fallback 有明确标记。
- 全量 ruff/pytest 通过后，请用户审核小样本 benchmark 的任务边界与 query/gold 质量，再决定是否扩大到更多 trace。
