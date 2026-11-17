# 固定 Top 20、Lexical 补齐与多 K 评估 Implementation Plan

> **执行状态（2026-11-09）：** 用户已批准，当前会话 inline implementation 已完成 Tasks 1、1B、2–4，并完成统一审查和验证。默认pytest为1121 passed / 1项已有失败，离线slow为39 passed；ruff和格式检查通过。Task5完整绿色门禁仍受已有CodeGraph超时测试阻断；没有commit/push，未运行真实benchmark。下列清单保留原验收要求。

**Goal:** 统一默认Top20、固定codegen候选预算，并在不足用户K时用lexical去重补齐，同时提供原始/最终结果和多K指标。

**Architecture:** 保持Project.search → route → 公共收尾，成功codegen增加末尾lexical补齐子阶段；primary顺序保留，补齐项追加。共享evaluation metrics/report扩展原始/最终指标，两套入口注入相同cutoffs；实时和离线viewer复用同一渲染。

**Tech Stack:** Python、标准库、既有 QL/LLM client、CodeGraph CLI adapter、pytest、ruff、既有只读 HTTP viewer。

**Spec:** [2026-11-09-search-budget-and-ranking-metrics-design.md](../specs/2026-11-09-search-budget-and-ranking-metrics-design.md)

## Global Constraints

- 业务代码在 spec/plan 审批前不修改；不因审批文档而自动运行付费 LLM、改写结果报告或提交 Git。
- K 的单位是原始代码元素，保持原返回顺序；默认 `SEARCH_LIMIT=20`、`METRIC_CUTOFFS=(1,5,10,20)`。
- 一次query/route只调用一次公开search；成功codegen内部最多执行一次lexical补齐。cutoffs取最终列表前缀，不按gold数改变预算。
- 所有入口默认20；codegen候选预算固定20，调用方K在1..20内；历史K=0保持空返回，lexical/planned显式大于20的能力保留。
- 保留所有旧根级和augmented指标、trace coverage、匹配规则、失败及降级语义；原始和补齐分数不能混排，hard target不可放宽。
- 用户已确认judge=True时新增候选做一次intent，过滤后不足K直接返回；不循环补齐或重判primary，judge=False不增加LLM调用。
- 新参数通过已有调用链注入；无新配置文件、依赖或 codesense → evaluation 反向依赖。
- 当前 dev 具有大量用户未提交代码；只触碰本计划列出的相关区域。实施前再次核对 HEAD/status/diff，不 reset、不覆盖、不搬移旧产物。
- `evaluation/retrieval_metrics.py`、`retrieval_report.py` 与 CodeGraph 目录虽未跟踪，但已是现役工作区实现，增量修改，不重复创建替代实现。
- 命令使用 conda codesearch 环境；实际功能验证前不宣称性能或召回提升。

## Review Focus

1. 同文件的多个元素占多个排名位置，不能去重后冒充更多文件预算——Task 2 的重复文件 fixture。
2. 返回不足K、补齐失败、整路降级须区分；不能丢primary或改变gold分母——Task 1B/2/3。
3. generation/repair固定Top20，调用方K不进入prompt；默认20与codegen范围校验——Task 1。
4. 多 K 不增加搜索调用次数，最大 cutoff 超预算须在外部副作用前失败——Task 3。
5. 旧报告与缺少函数/类 gold 时不能出现假零分或 UI 异常——Task 2/4。

---

## Task 1: 固定 Codegen Top20 与统一默认值

**Files:**
- Modify: `codesense/llm/codegen.py`（PROMPT、generate、repair）。
- Modify: `codesense/search.py`（默认limit、_codegen runtime cap）、`codesense/project.py`（默认limit）。
- Check: `codesense/cli.py`（已有默认20，保持）。
- Test: `tests/unit/llm/test_codegen_prompt.py`、`tests/unit/test_search.py`、`tests/unit/test_cli.py`。

**Interfaces:**
- Consumes: 已有 `Project.search(..., limit: int)` 与search的limit。
- Produces: Python API默认limit=20；`codesense/llm/codegen.py::CODEGEN_CANDIDATE_LIMIT=20`；生成/修复固定预算20、runtime最多20个候选。取消旧稿新增result_limit参数/namespace变量的计划。

- [ ] **Step 1: 添加预算测试。** `test_codegen_generation_and_repair_always_request_top_twenty`：请求K=5和10时generation/repair的预算描述均为20，修复仍含script、diagnostic、judge capability且无词表；旧ScriptGenerator调用签名不变。
- [ ] **Step 2: 添加入口和执行测试。** `test_public_search_defaults_to_twenty`、`test_codegen_rejects_limit_above_twenty_before_llm`、`test_codegen_runtime_caps_candidates_at_twenty`、`test_codegen_zero_limit_keeps_empty_result`：错误脚本返回30项时runtime限制20；K=7按公共收尾返回7；K=0空返回。已有planned limit=120回归仍通过。
- [ ] **Step 3: 运行 RED。** `conda run -n codesearch pytest tests/unit/llm/test_codegen_prompt.py tests/unit/test_search.py -q`；确认新增测试因固定Top20约束、默认值或runtime cap尚未实现而失败，非网络或环境错误。
- [ ] **Step 4: 最小实现。** 修改Python默认值；generation和repair从同一固定常量渲染Top20；_codegen在返回成功Frag前top20。请求codegen且K>20的ValueError放在路由异常降级try之外。不要修改top算子、namespace、增加AST改写或新重试。
- [ ] **Step 5: 验证 GREEN 和边界。** 上述测试通过；现有文件 target、空 Frag 降级、修复次数和付费 intent 防重放测试继续通过。本任务不改SearchResult/Hit结构；Task 1B只在SearchResult末尾追加可选字段。
- [ ] **Step 6: 完成后记录候选提交范围。** `fix(search): standardize codegen candidate budget at twenty`；只记录，是否实际commit取决于用户单独指示。

## Task 1B: 成功 Codegen 的 Lexical 补齐

**Files:**
- Modify: `codesense/search.py`（typed supplementation、末尾补齐helper、进度事件）。
- Test: `tests/unit/test_search.py`。

**Interfaces:**
- Consumes: 既有_lexical、_enforce_target、intent、共享query judge/cache及固定预算20；primary_hits是完成现有公共收尾后的结果。
- Produces: spec §3.1 的 `CodegenSupplementation`，SearchResult最后追加可选supplementation；`_backfill_codegen(primary_hits: Sequence[Hit], query: str, ctx: EvalContext, *, project: str, vocabulary: Sequence[tuple[str, int]], target: tuple[str, ...], limit: int, judge: bool, progress: Progress | None) -> tuple[list[Hit], CodegenSupplementation, list[str]]`。

- [ ] **Step 1: 添加去重/顺序测试。** `test_codegen_backfill_preserves_primary_and_appends_lexical`：K=10有6个primary，lexical前3个重复、后有4个新项，返回原6+新4，primary顺序和score不变，rank=1..10。`test_codegen_backfill_deduplicates_elements_and_file_targets` 验证普通元素按symbol_id、文件节点再按相对path；同文件不同方法可同时保留。
- [ ] **Step 2: 添加不足和失败测试。** `test_codegen_backfill_returns_partial_when_candidates_exhausted` 返回8或6；`test_codegen_backfill_failure_retains_primary` 保留主结果、script、route=codegen和错误notes；`test_codegen_full_result_does_not_run_lexical_backfill`、`test_codegen_route_fallback_is_not_counted_as_backfill` 验证不多跑和不混淆整路降级。公共target过滤后primary=0也允许补齐，但脚本空Frag仍按原有失败降级路径处理。
- [ ] **Step 3: 添加judge测试。** `test_codegen_backfill_judges_only_new_candidates_once`：6+4候选中拒绝2个，返回8；送审criterion为原query、threshold=0.5，只判一次补齐批次、原6项不重判、不从lexical尾部循环补齐。`test_codegen_backfill_without_judge_has_no_extra_llm_calls` 覆盖judge=False与NullJudge skip。
- [ ] **Step 4: 运行RED。** `conda run -n codesearch pytest tests/unit/test_search.py -q`，确认新增测试因缺失补齐/元数据失败。
- [ ] **Step 5: 实现补齐子阶段。** 在primary完成既有target/intent/_rank后按条件调用helper；_lexical使用同query/context且显式沿用effective_target。一次排序后跳过重复、最多选缺额，按确认规则判一次新候选。使用dataclasses.replace更新最终rank；异常只影响补齐，保留primary。记录 `codegen.backfill.start/done/failed` 及新增数量，完整elapsed包含补齐和判定。
- [ ] **Step 6: 验证GREEN。** 上述tests通过；type/file约束、script诊断、intent调用次数和现有降级测试通过。candidate score不跨来源混排、不执行二次公开Project.search。
- [ ] **Step 7: 记录候选提交范围。** `feat(search): backfill short codegen results with lexical hits`。

## Task 2: 共享前缀指标与返回数量

**Files:**
- Modify: `evaluation/retrieval_metrics.py`、`evaluation/retrieval_report.py`。
- Test: `tests/unit/evaluation/test_retrieval_metrics.py`、`tests/unit/evaluation/test_retrieval_report.py`。

**Interfaces:**
- Consumes: 现有 runtime Hit 或 saved hit mapping；现有 gold 校验、匹配规则。
- Produces: `normalise_metric_cutoffs(cutoffs: Sequence[int], *, limit: int) -> tuple[int, ...]`；`retrieval_stats(hits: Sequence[object], *, requested_limit: int, primary_count: int | None = None) -> dict[str, object]`；`score_query(..., metric_cutoffs: Sequence[int] = ())`；已有summarize接口保持，聚合新增块与CodeSense成功查询的primary块。

- [ ] **Step 1: 添加手算指标测试。** `test_at_k_preserves_raw_element_positions` 使用 spec §6 的 A.run/A.class/B.work 输入：K=1/2/3/5 的 file recall 为 0.5/0.5/1/1、function recall 为 0/0/1/1、class recall 为 0/1/1/1；列表包含的 rank 数字即使不连续也按列表位置计算。
- [ ] **Step 2: 添加失败模式测试。** `test_at_k_mrr_respects_prefix_boundary` 验证首个 gold 在第3项时 MRR@2=0、MRR@3=1/3；`test_at_k_zero_hits_and_undefined_gold` 验证空 hits 与 None；`test_augmented_at_k_deduplicates_gold_without_promoting_candidates` 验证加分集合；`test_empty_cutoffs_preserve_legacy_metrics` 逐键检查旧返回。
- [ ] **Step 3: 添加数量和参数测试。** `test_retrieval_stats_exposes_underfill_and_unique_files` 验证请求5返回3项/2文件、primary1项时counts=3/2、primary=1、backfill=2、fill_ratio=0.6、underfilled=true；无primary_count时默认primary3/backfill0。覆盖primary_count<0或大于返回数；`test_metric_cutoffs_are_normalised_and_validated` 覆盖 `(5,1,5)` → `(1,5)`、bool/浮点/零/负数和超预算；`test_retrieval_stats_rejects_over_budget_results` 拒绝fill_ratio>1。
- [ ] **Step 4: 添加汇总测试。** `test_at_k_summary_reports_macro_means_and_valid_counts` 验证两条file R@5为1/0得到0.5，只有一条有函数gold时function_queries=1；`test_retrieval_stats_summary_skips_legacy_missing_fields` 验证返回数2/4均值3和旧字段缺失不填零；`test_primary_summary_excludes_route_failures_and_separates_backfill` 验证补齐前后宏平均和样本数独立，整路降级不假扮primary。
- [ ] **Step 5: 运行 RED。** `conda run -n codesearch pytest tests/unit/evaluation/test_retrieval_metrics.py tests/unit/evaluation/test_retrieval_report.py -q`；确认缺少新接口/字段导致失败。
- [ ] **Step 6: 实现shared helpers。** 使用递增前缀集合维护文件/函数/类命中和首个gold rank。原 `_location_metrics` 匹配/去重语义复用，`_score` 与 `score_query` 别名继续兼容。输出主/augmented.at_k；stats和summary严格按spec §4.3/4.4，并从已有primary记录汇总补齐前指标，不重新调用搜索。
- [ ] **Step 7: 验证 GREEN。** 上述命令通过；核对相同 hits 的旧 root P/R/F1/MRR 和 labels 完全相同。检查复杂度无每个 K 的搜索或全仓遍历。
- [ ] **Step 8: 记录候选提交范围。** `feat(evaluation): add shared ranking cutoffs and retrieval counts`。

## Task 3: 接入两套评测入口

**Files:**
- Modify: `scripts/evaluation.py`、`scripts/evaluate_codegraph.py`（参数与透传）。
- Modify: `evaluation/codegraph/runner.py`（构造校验、调用计分、报告 config）。
- Test: `tests/unit/test_evaluation_script.py`、`tests/unit/test_evaluate_codegraph_script.py`、`tests/unit/evaluation/test_codegraph_runner.py`。

**Interfaces:**
- Consumes: Task 2 的 normalise_metric_cutoffs、retrieval_stats、score_query。
- Produces: `_evaluate_query(..., metric_cutoffs: Sequence[int] = ())`；`CodeGraphRunner(..., metric_cutoffs: Sequence[int] = ())`；config规范化metric_cutoffs及CodeSense的codegen_candidate_limit=20；每个成功route的retrieval_stats；成功codegen的primary、supplementation、retrieval_mode和Hit source。

- [ ] **Step 1: 添加入口实际行为测试。** 两个runner的 `test_multi_k_scores_one_search_result_without_extra_calls` 验证fake公开Project/CLI每个query/route只调用一次，report含stats、主/augmented.at_k和config。`test_runners_share_ranked_metric_semantics` 比较相同最终hits计分一致。`test_codegen_primary_metrics_and_hit_sources_are_preserved` 验证6+4补齐后root计10项、primary计6项，metadata标明混合而非整路降级，Hit source正确且数量之和一致。
- [ ] **Step 2: 添加副作用边界测试。** `test_invalid_cutoffs_fail_before_external_side_effects` 验证 cutoff=50、limit=20 在 `_llm`、viewer、prepare/search 和输出文件创建前失败；空 cutoffs 仍保留 root 指标与数量统计。异常/取消/降级/zero-hit 的既有状态不改；RUN_ONLY/START_FROM 继续在原位置筛选。
- [ ] **Step 3: 运行 RED。** `conda run -n codesearch pytest tests/unit/test_evaluation_script.py tests/unit/test_evaluate_codegraph_script.py tests/unit/evaluation/test_codegraph_runner.py -q`。
- [ ] **Step 4: 实现透传。** 两套脚本声明 `METRIC_CUTOFFS=(1,5,10,20)`，SEARCH_LIMIT保持20；CodeSense若ROUTES含codegen需在外部副作用前拒绝limit>20。shared score带规范化cutoffs；CodeSense根据SearchResult.supplementation保存primary及补齐来源。CodeGraphRunner构造参数注入，不让adapter读globals，不增加每个K的CLI查询。公开search计时包含内部补齐/判断，计分在计时结束后执行。
- [ ] **Step 5: 验证 GREEN。** 上述 tests 全绿；两份报告 field schema 一致；原 OUTPUT/INPUT/PORT、仓库与索引路径保持用户现值。确认 benchmark 和 query ID 未修改。
- [ ] **Step 6: 记录候选提交范围。** `feat(evaluation): apply common budgets across retrieval runners`。

## Task 4: Viewer 展示与文档

**Files:**
- Modify: `evaluation/live_results.py`、`evaluation/evaluation_viewer.py`。
- Modify: `evaluation/README.md`、`evaluation/codegraph/README.md`、`CHANGELOG.md`。
- Test: `tests/unit/evaluation/test_live_results.py`、`tests/unit/evaluation/test_evaluation_viewer.py`。

**Interfaces:**
- Consumes: spec中的主/augmented.at_k、retrieval_stats、primary、supplementation、retrieval_mode、Hit source及summary。
- Produces: 共用只读页面与旧报告兼容；offline meta 只在字段存在时透传 search_limit/metric_cutoffs。

- [ ] **Step 1: 添加页面行为测试。** `test_viewer_snapshot_preserves_ranked_metrics` 验证HTTP snapshot原样传递新块；`test_offline_meta_preserves_optional_budget_fields` 验证新旧metadata。浏览器或DOM fixture核对“返回3/请求5、不同文件2”、“原始1+lexical补齐2”和各档指标、primary折叠区、Hit来源。旧报告无假零分和报错；原gold/trace颜色不被来源样式覆盖。HTML字段断言只作补充。
- [ ] **Step 2: 运行 RED。** `conda run -n codesearch pytest tests/unit/evaluation/test_live_results.py tests/unit/evaluation/test_evaluation_viewer.py -q`；端口限制通过正常审批运行测试，不改测试绕过。
- [ ] **Step 3: 实现视图和metadata。** 新增renderAtK与原始/补齐统计，按数值K排序；使用textContent，缺新块则隐藏或标注旧报告。透传已存在的固定codegen候选预算；不编辑离线INPUT/PORT，不给trace coverage加新指标。
- [ ] **Step 4: 完成文档。** 解释固定候选Top20、用户K、lexical去重追加、可选新增批次judge、补齐前/后指标及来源；解释多K是单次最终列表前缀，不是独立重跑。普通QL脚本不需要新增namespace变量。补全CHANGELOG，不宣称召回已提高。
- [ ] **Step 5: 验证 GREEN 与视觉。** 上述 tests 通过；用人工 fixture 同时检查新旧报告页面和 underfill 状态。无可用浏览器/DOM 环境时如实列明未验证项，不宣称视觉验收。
- [ ] **Step 6: 记录候选提交范围。** `feat(viewer): display ranked recall and result budgets`。

## Task 5: 统一验收与交付

**Files:** Tasks 1、1B、2–4 的全部相关实现/测试；不扩展其他工作区文件。

**Interfaces:**
- Consumes: Tasks 1、1B、2–4 的接口和新报告 schema。
- Produces: 可审阅 diff、离线 fixture 验证证据、真实模型评测前的待办清单。

- [ ] **Step 1: 核对spec覆盖。** 固定Top20、默认20、K范围；6+4追加、去重耗尽、失败保留primary、一次新增批次judge；cutoffs校验、原始/最终主/augmented指标、样本数、zero/None/error/fallback、旧报告、显式file/mixed target、计时和调用次数均有测试。
- [ ] **Step 2: 运行仓库门禁。** `conda run -n codesearch ruff check .`、`conda run -n codesearch ruff format --check .`、`conda run -n codesearch pytest`、`git diff --check`。报告所有独立阻断，不覆盖用户其他改动。
- [ ] **Step 3: 运行检索 slow 回归。** `conda run -n codesearch pytest -m slow -rs`；报告依赖/产物缺失导致的 skip，不能把 skip 说成真实验证。
- [ ] **Step 4: 无付费离线验收。** 固定in-memory/已有索引fixture，完整候选、6+4补齐、候选耗尽、补齐失败和fake judge拒绝各一次，记录primary数、补齐数、来源及多K；不得重写现存benchmark报告。若需要重排替换primary或扩大hard target，停下讨论。
- [ ] **Step 5: 交付范围与局限。** 不承诺相关答案恰好K；明确最终可能是codegen+lexical混合并列primary分数；不是TopK独立文件、没有真实LLM提升结论。列出真实对照运行所需版本、IDs、K、cutoffs、费用/输出路径批准。
- [ ] **Step 6: 根据用户后续指示决定提交。** 如获 commit 授权，按上面功能范围显式暂存；不要将所有未提交内容整体 stage。

## 审批与停点

本计划及对应spec已获用户批准并实施。若需要跨来源混排或替换primary、循环付费判断、改gold/匹配规则、扩大hard target、独立文件预算、付费真实重评，或共享文件有无法兼容的并行变更，仍须暂停讨论。
