# Ultra-codegen Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans for inline execution; use superpowers:subagent-driven-development only if the user chooses delegation. Steps use checkbox syntax. 用户已批准并按 Inline Execution 实现；不自动提交。

**Goal:** 增加独立 ultra-codegen route，组合现有 query understanding 与 codegen，同轮评估并列产生四条策略结果。

**Architecture:** planned 和 ultra 共用一个私有 understanding helper；codegen 与 ultra 共用现有 `_codegen` runner。search 分发准备阶段负责 ultra 的理解调用、上下文与真实 route 身份，公共收尾继续负责 target、intent、排名和 lexical 补齐。

**Tech Stack:** 现有 Python、Pydantic、QL AST/执行器、pytest、原生 JS viewer；无新增依赖。

**Spec:** [已批准设计](../specs/2026-11-17-ultra-codegen-design.md)

## Global Constraints

- 四个独立公开 route：lexical、planned、codegen、ultra-codegen；不是 enable_ultra 开关。API/CLI 默认仍为 codegen；评估入口默认并列四条。
- 不复制 QueryUnderstanding、schema、LLM 请求、codegen 执行链或 evaluator；不执行完整 planned 来产生 ultra 上下文。
- 原三条正常行为不变，尤其普通 codegen prompt 不增加空 understanding 区块，不发送项目词表。
- 候选预算 20，两个脚本型 route 的 limit 都是整数 0..20（拒绝 bool）；复用现有 max_codegen_repairs。
- understanding 耗时和失败调用计入端到端 elapsed；无 LLM 直接 lexical；有 LLM 但理解失败先退回普通 codegen，脚本路径失败再按现有逻辑 lexical，不重新理解或盲目执行重试。
- 调用方显式 target 优先；成功抽取的空 targets 是明确决定。脚本失败降级不能丢掉已知 target hint。
- 只写任务范围内文件，保留当前 dirty 工作区；密钥仅沿用现有配置注入，不提交、推送或运行真实模型/benchmark。
- 所有命令用 conda codesearch；端口受限时为本机 HTTP 测试申请合规升级，不把环境失败误报为代码失败。

## Review Focus

1. 普通 codegen 的 generate/repair prompt 字符串保持一致，没有隐式开启新策略（Task 2）。
2. understanding 返回 None 或抛异常，只进入一次普通 codegen；本轮单独 codegen 结果不被借用/覆盖（Tasks 3、4）。
3. 明确空 targets、调用方覆盖，以及已理解但脚本失败后的 target 保留（Task 3）。
4. ultra 漏掉 codegen 专属公共补齐、primary 序列化或预算校验，导致两策略不可比（Tasks 3、4）。
5. 修复遗漏理解上下文、失败脚本被覆盖、旧报告缺记录或 JSON 字符串被作为 HTML 注入（Tasks 2—4）。

## Files / Responsibilities

- `codesense/search.py`：共享理解 helper、route 分发/真实身份、上下文、codegen 家族公共规则与结果记录。
- `codesense/llm/codegen.py`：公共 prompt builder 及可选 understanding 入参；复用现有 generate/repair 请求。
- `codesense/cli.py`：沿用 ROUTES choices，补帮助文字；`codesense/project.py` 现有透传已足够，不新增包装。
- `scripts/evaluation.py`：四策略配置、共同预算校验、理解记录和 codegen 家族 primary/source 序列化；评分公式不改。
- `evaluation/viewer/live.py`、`comparison.py`：可选理解详情；新增 `evaluation/viewer/understanding.py` 提供两处共用的安全文本组件，避免重复渲染。
- 对应 tests、README、evaluation/README、CHANGELOG；`codesense/llm/compiler.py` 和 schema 默认不需要改。

### Task 1: 提取 planned 的 understanding 公共片段

**Files:** `codesense/search.py`；测试 `tests/unit/test_search.py`、`tests/unit/llm/test_compiler.py`。

**Interfaces:**
- `_understand_query(query: str, project: str, vocabulary: Sequence[tuple[str, int]], llm: Any, progress: Progress | None, *, route: str) -> tuple[QueryUnderstandingResult | None, dict[str, object]]`。
- record 固定键：status（completed/failed）、elapsed（秒）、result（JSON dict/None）、error（str/None）。不保存密钥或虚构 usage；None 的错误为“query understanding returned no usable result”。
- unexpected exception 可向上传播；ultra 的准备边界在 Task 3 转为失败记录并退回 codegen，planned 保留既有外层异常处理。

- [x] **1. RED tests:** 添加 `test_understand_query_shares_bounded_vocabulary_and_record`，输入 1201 个代表词，捕获 QueryUnderstanding 调用恰好一次且只收前 1200 个；成功 record 包含 JSON 可序列化结果和非负 elapsed。添加返回 None 的 failed/error/result=None 断言。
- [x] **2. Verify RED:** `conda run -n codesearch pytest tests/unit/test_search.py -k understand_query -q`；预期因 helper 未存在而失败。
- [x] **3. Implement:** 仅提取 `_planned` 当前开头的词表截取、调用、日志和耗时；route 决定事件前缀，保持 planned.understand.start/done 的已有字段。`_planned` 之后的 target、build_spec、plan 和执行不动。
- [x] **4. GREEN/regression:** 运行新增测试及 `conda run -n codesearch pytest tests/unit/test_search.py tests/unit/llm/test_compiler.py -q`；planned 既有 schema 修复、结果、target 和日志测试必须继续通过，不新增公开 planned repair 参数。
- [x] **5. Checkpoint:** 记录改动及测试证据，不自动 commit。

### Task 2: 为原 ScriptGenerator 添加可选结构化上下文

**Files:** `codesense/llm/codegen.py`；测试 `tests/unit/llm/test_codegen_prompt.py`。

**Interfaces:**
- generate/repair 保留全部现有入参，新增 keyword-only `understanding: QueryUnderstandingResult | None = None`。
- 公共私有函数 `_generation_prompt(query: str, project: str, *, symbols: int, edges: int, judge_enabled: bool, understanding: QueryUnderstandingResult | None = None) -> str`。
- 无上下文原样格式化 PROMPT；有上下文才追加带标签的 JSON 区块及“关键词/关系为提议、原始 query 仍需遵守”的说明。target 的硬约束由公共流程保障。

- [x] **1. RED tests:** `test_plain_codegen_prompt_is_unchanged_with_optional_context` 比较捕获请求与原 PROMPT.format 的字符串；覆盖 generation/repair。`test_understanding_is_json_context_in_generate_and_repair` 断言原始 query、literal/synonym/derived、relations、targets 和 criterion 出现在可解析 JSON 中，两次使用相同结果；不出现原词表；仍要求 Top20、ctx 和无 imports。
- [x] **2. Verify RED:** `conda run -n codesearch pytest tests/unit/llm/test_codegen_prompt.py -q`；新参数/行为缺失应失败，记录原因。
- [x] **3. Implement:** 提取当前重复格式化逻辑到 `_generation_prompt`；用 model_dump(mode="json") 和 json.dumps 序列化，repair 用同一个 helper 构造 original_prompt，再附加原有 script/diagnostic。不创建新的生成器、算子说明或请求路径。
- [x] **4. GREEN:** 同命令全部通过；加入中文、引号、换行等上下文以验证 JSON 编码，不把上下文作为可执行脚本片段拼接。
- [x] **5. Checkpoint:** 记录兼容性和测试证据，不自动 commit。

### Task 3: 注册独立 ultra route 并复用 codegen 与公共收尾

**Files:** `codesense/search.py`、`codesense/cli.py`；测试 `tests/unit/test_search.py`、`tests/unit/test_cli.py`。

**Interfaces:**
- 新增 `CODEGEN_ROUTES = ("codegen", "ultra-codegen")`，供 search/evaluator 共同使用；ROUTES 增加 ultra。
- `_codegen` 仅新增 keyword-only `understanding: QueryUnderstandingResult | None = None`，仍返回现有四元组。
- SearchResult 最后增加 `understanding: dict[str, object] | None = None`（Task 1 record），旧位置参数与旧调用不破坏；plain/未调用理解的搜索为 None。

- [x] **1. RED identity tests:** 添加正常 ultra→ultra、理解 None→codegen、理解异常→codegen、理解失败且脚本失败→lexical 的参数化测试，检查实际 route、理解次数、脚本生成次数、notes、script 与 record；无 LLM 时两种模型调用都是零。不能把整个 search mock 掉。
- [x] **2. RED semantics tests:** 覆盖显式 target 覆盖、成功空 targets、有效 file target 在静态/执行失败后仍保留；生成修复携带同一 understanding；执行后不重新生成普通 codegen；API/CLI 都可选择 ultra，默认仍 codegen。
- [x] **3. RED shared-completion tests:** 将既有预算、静态修复、失败脚本、judge、Top20、去重补齐及仅判断新增批次的测试扩展到两个脚本型 route；assert 原始与补齐后候选/来源，不单测常量文本。
- [x] **4. Verify RED:** `conda run -n codesearch pytest tests/unit/test_search.py tests/unit/test_cli.py -q`；新增 route 目前应被拒绝，记录失败。
- [x] **5. Implement preparation:** 在现有 search 总计时内、runner 分发前，仅为 ultra 调 Task 1 helper；保存 request 身份/record/target hint。helper 返回 None 或抛异常时记录原因并切实际 route 至 codegen，不重复理解。无 LLM 保持现有直接 lexical 行为。
- [x] **6. Implement shared runner:** 两个脚本型 route 都选 `_codegen`；只有有有效理解时传新上下文，避免普通 codegen 的测试替身/调用额外变化。generate 和每次 repair 共用上下文，namespace、normalize、validate、run_script 不复制。
- [x] **7. Implement completion:** 家族判断覆盖 limit、max repairs 和 backfill。target hint 不冒充用户显式 target；现有异常路径选择 fallback target 时，在未显式指定时保留该 hint。SearchResult 保存实际 route、原失败脚本及理解 record。
- [x] **8. GREEN:** 同命令通过；断言 ultra 的 elapsed 包含理解阶段（用可控计时，不真 sleep）；CLI help 更新，不增加 enable_ultra 开关或第二套配置。
- [x] **9. Checkpoint:** 检查没有新的 runner 协议或重复执行链，不自动 commit。

### Task 4: 四策略报告、理解详情与全量验收

**Files:** `scripts/evaluation.py`、`evaluation/viewer/{understanding.py,live.py,comparison.py}`、README.md、evaluation/README.md、CHANGELOG.md；测试 `tests/unit/test_evaluation_script.py`、`tests/unit/evaluation/test_unified_viewer_page.py`。

**Interfaces:**
- evaluator 原 routes 循环依次调用四个独立 route；保存 `understanding` 可选字段，不通过 notes 反解析 JSON。
- `evaluation/viewer/understanding.py: understanding_script() -> str`，提供两处 renderer 共用 `appendUnderstanding(parent, record)`；缺字段不展示，存在则折叠展示 status/elapsed/error 与结构化 result，使用 textContent。
- 报告读取适配已保留 route 原始内容，不增加另一套报告格式；复用既有 route_fidelity 与补齐数据结构。

- [x] **1. RED report tests:** `test_evaluate_query_keeps_four_independent_routes` 断言 search 调用顺序为 lexical/planned/codegen/ultra-codegen，四键均存在；ultra 回 codegen 时只改变其 actual_route/fidelity，普通 codegen 条目不覆盖且降级结果仍有 metrics。保存失败 understanding record、脚本和耗时。
- [x] **2. RED family tests:** 只有 ultra 被选中且 SEARCH_LIMIT>20 时也在搜索前拒绝；ultra primary/supplementation/source 与 codegen 结构一致，retrieval_mode 分别使用 ultra-codegen / ultra-codegen_with_lexical_backfill；lexical 追加来源仍为 lexical_backfill。actual_route=codegen 的降级条目仍用 codegen 实际来源。
- [x] **3. RED DOM tests:** 用现有 Node harness 加载四 route snapshot；单模式和对比模式均能展示 ultra 与可选理解详情。缺字段旧报告不报错，失败 record 可见，`<script>` 等内容仅为文本。正常单 query、primary、script 和 runtime 展示不丢失。
- [x] **4. Verify RED:** `conda run -n codesearch pytest tests/unit/test_evaluation_script.py tests/unit/evaluation/test_unified_viewer_page.py -q`；记录缺失第四 route/记录/组件的失败。
- [x] **5. Implement:** 默认 ROUTES 配四条，共用 CODEGEN_ROUTES 做预算/补齐序列化；保存 getattr(result,"understanding",None)。增加一个共享安全详情组件，仍由现有 live/comparison/page 渲染，不写死第四个面板。评分和 trace coverage 公式不变。
- [x] **6. GREEN targeted:** 同命令通过；完整 viewer 包测试使用本机临时端口，必要时合规升级运行权限。
- [x] **7. Docs:** 同步四策略选择、两阶段调用、有限修复、降级身份、目标优先级与耗时边界；功能完成后再记录 CHANGELOG。benchmark 及独立 query_viewer 不改。
- [x] **8. Full verification:** `conda run -n codesearch ruff check .`、`conda run -n codesearch ruff format --check .`、`conda run -n codesearch pytest`、`git diff --check`。不清空 pytest 默认 addopts 以免运行真实 slow 用例。当前已知 CodeGraph `test_timeout_kills_child_and_keeps_partial_output` 失败，执行时重核并如实报告，不为本功能放宽无关超时。
- [x] **9. Final review/checkpoint:** 在执行方式允许时做一次独立只读审查，重点检查上下文修复/target/route fidelity/公共补齐。记录审查及最终证据，未授权不 commit/push，不宣称未实测的召回提升。

## Self-review

- Spec 所有条目已分配：抽取复用 Task 1，prompt/修复 Task 2，分发/target/公共行为 Task 3，四策略与可观察性 Task 4。
- 四元组 runner 不变；helper record、SearchResult.understanding、evaluator 和 DOM 字段一致。
- 普通 codegen 不变、理解异常、空 target、漏补齐和旧报告/转义五类风险均有归属测试。
- 已完成四项任务与一次独立只读审查；未发现 Critical / Important 问题。未运行真实模型或 benchmark，不能据此声明召回提升。
- 验证：Ruff 检查和格式检查通过；默认 pytest 为 1282 passed、45 deselected，仍只有已知的 CodeGraph timeout 测试失败，与实施前基线一致。未修改无关超时逻辑，未 commit/push。
- 非阻塞测试覆盖项留待后续：调用方未指定 target、仅模型返回空 targets 时，单独覆盖成功和脚本失败的路径；本轮已有实现和组合用例通过审查。
