# evaluation/

Claude Code 搜索 baseline 见 [claude/README.md](claude/README.md)，入口为
`scripts/evaluate_claude.py`。使用 `qwen3.7-plus`、独立只读 repo/commit 源码缓存，
每个 query 新会话；报告包含检索指标、累计 token、CLI 与端到端调用时间。
运行前手动编辑入口顶部参数，然后直接执行脚本，与其他 evaluate 入口一致。

研究脚手架：trace 适配、query mining、指标、评测编排和实验归档。

默认数据源为严格满足 `resolved == 1` 的 Open-SWE-Traces Java 记录。
一条轨迹可以产出多条围绕行为、职责、状态变化或失效机制的英文语义 query。
通用流水线也支持 Python `TraceCase`，用基线 AST 核验函数、类和方法限定名。
核心索引已支持 tree-sitter Python adapter；AST 仅用于 gold/离线位置交叉核验，
不作为编辑中源码可检索的前置条件。

Python 总指标和 at_k 共用文件内限定名提取：优先 qualified_name，其次已有限定 name，
再用 container+name；旧报告缺 owner 时不猜测 Class.method。实际 `_hit_dict` 保留这四项
身份/质量元数据，最终与 primary/backfill 均可保存重算；Java 简单名口径保持。
选中 records 后按 repo/base_commit 聚合 answer/trace_answer/candidate_answers 的语言需求，
在第一次打开项目时检查实际语言及 parser_versions，避免 Java-first 批次误复用旧缓存。

Python 挖掘、索引和默认评分统一排除 test_*.py、*_test.py、test.py、conftest.py。
Java 既有各入口规则保持。历史 gold 不改写；离线验收会报告生产文件分类冲突。

### Python adapter 离线验收

编辑 `scripts/validate_python_adapter.py` 顶部 BENCHMARK、PROJECTS_DIR、OUTPUT 后运行。
脚本调用 `evaluation.python_adapter_validation.validate_python_benchmark`，仅读取已有快照；
检查实际 Git HEAD、脏状态、gold 文件/限定名/owner 与 AST 范围，并按 repo/commit/file 去重扫描。
输出记录输入哈希、CodeSense revision/dirty 和 parser 能力版本；不调用模型，不下载/checkout，
不覆盖输入快照、benchmark 或已有报告。显式不存在的 gold 注释保留在 excluded_gold，
不会自动改写输入；未标注为不存在的缺失或归属冲突使验收失败。

2026-11-30 的现有 TaskFlow 开发验收覆盖主 gold 与 candidate：11 个固定提交快照、
62 个文件、53 个唯一符号，未发现缺失或 owner/span 不匹配。扫描到 1,950 个声明，
有 2 条保留的解析诊断；报告是脏工作区的离线覆盖证据，不代表真实模型检索提升。

每条正式 JSONL 记录包含一条 query。顶层 `answer` 保存当前搜索任务已校验的位置。
同一轨迹的记录共享 `trace_answer`，用于保留最终修复涉及的位置。`candidate_answers`
保存当前切片中仍缺少后续使用证据的文件。

## 生成语义 query

在 `scripts/mine_trace_queries.py` 顶部修改参数，直接在 IDE 里运行，或执行下面的命令。
相对路径从仓库根目录解析。优先从环境变量 `CODESENSE_MINING_API_KEY` 读取挖掘密钥，
为空时沿用 `CODESENSE_API_KEY` / 未跟踪 `config.yml` 的既有读取方式。
临时调试可设 `DRY_RUN = True`，并为当前数据源选择一个单独的输出文件保存分段 prompt。

```bash
conda run -n codesearch python scripts/mine_trace_queries.py
```

### 切换数据源

修改 `SOURCE` 即可在已配好的两组参数间切换。两组都直接写出正式 JSONL。

| `SOURCE` | 首次配置 | 对应输出 |
|---|---|---|
| `"open-swe"` | 设置 `OPEN_SWE_INPUT` 和 `OPEN_SWE_LIMIT`。 | 正式样本写入 `OPEN_SWE_OUTPUT`。 |
| `"taskflow"` | 将 `TASKFLOW_INPUT` 指向已关联的轨迹 JSONL，默认使用 `outputs/taskflow_python/trace-cases.jsonl`。 | 正式样本写入 `TASKFLOW_OUTPUT`。 |

`TASKFLOW_MAX_ISSUES` 限制从已关联文件读入的 issue 数。两套数据源的输入、输出和数量参数独立保存。
`OPEN_SWE_LIMIT` 按写出的记录计数，当前轨迹处理完后才检查上限，`0` 表示不限。

### 逐切片生成与验收

1. 用白名单静态识别搜索调用及其子命令，再按调用 ID 匹配工具返回。模型按搜索意图分片，
   程序检查每片是否包含完整配对。
2. 每条 trace 创建一个事件解析字典，以原始 assistant `event_id` 为 key；调用位置、调用 ID、
   配对返回编号分别保留。没有 shell `&&` 的搜索沿用静态结果解析。带 `&&` 的搜索调用
   （包括 `cd <目录> && grep ...`）交给 LLM 单对抽取。引号里的 `&&` 是字面内容。
   抽取输入只有该工具调用和它自己的返回，输出 `search/enumerate/read/edit/reference` 操作，
   包含文件、函数、类、子命令顺序及输入输出证据行。空结果和失败也缓存，单对至多调用一次模型。
3. 搜索阶段只取 `search/enumerate` 作为候选。取证从各候选搜索返回之后扫描至 trace 末尾，
   后续片的操作可以确认本片答案，读取同一字典；普通使用先静态解析，不完整时单对 LLM 兜底。
   并行兄弟调用不互相确认，全仓搜索偶然重复命中不算定向使用；同文件的不同符号分别匹配。
   同一调用内搜索后读取或编辑，需要已核验的命令顺序和不重叠的顺序输出证据。
   Java/Python 读取均核对基线文本，编辑后的行号不直接映射到旧符号。
   已确认使用但缺少函数或类的文件批量补标，并提供已匹配的片外使用配对。
   正式样本需要至少一个在基线验证过的函数或类。
4. 按首个搜索事件顺序执行两阶段生成。Stage 1 看到完整 issue 与本片搜索观察，产出带事件依据的
   `actions/findings/open_questions` 和抽象调查意图 `goal_focus`。没有答案的前序片仅生成摘要；
   非探索片不进入 Stage 2，但合法摘要仍可供后续片使用。
5. Stage 2 仅收到去掉规格章节的问题描述、时间合规的前序摘要、初始探索、搜索前说明与已脱敏的
   `goal_focus`，看不到本片搜索命令、返回、后续总结和切片摘要。意图泄漏时先重写一次，仍有
   路径/符号则确定性遮蔽。Query 质检检查符号/路径、修改方案语态、单焦点、26 词上限和引用；
   首次违规最多反馈重写一次，二次仍违规才跳过。
6. 整批运行结束后原子发布正式 JSONL。TaskFlow 默认写入 `codesense-task-query-v3.jsonl`，
   保留旧版对照文件。异常退出时保留已有输出文件，入口不包含人工 review/decisions 环节。

`MAX_PRIOR_CONTEXT_CHARS` 控制前序摘要的总字符预算。`MAX_TASK_CONTEXT_CHARS` 控制新增的组内、
搜索后 assistant 文本预算，默认合计 12000 字符；`FOLLOWUP_ASSISTANT_MESSAGES` 默认最多两条
独立 assistant 总结，遇到下一次工具动作提前停止。两个新增区块只含 agent 文本，保留事件 ID、
去重并排除额外工具参数、工具返回和 user/system 消息。
Stage 1 的七区块来源沿用[上下文设计](../docs/superpowers/specs/2026-11-27-trace-event-evidence-cache-design.md#query-抽取-prompt-构造)，
Stage 2 的可见性矩阵见[两阶段设计](../docs/superpowers/specs/2026-12-04-two-stage-exploratory-query-mining-design.md#3-整体架构两阶段信息隔离)。
Open-SWE 的同消息搜索前纯文本可单独进入 before 区块；TaskFlow 已将真正的前置说明拆成独立事件，
其调用事件中的内联文字按适配器顺序仍留在搜索后。原生工具以 `text` 回退表示命令时，也不作为思考。
摘要的所有证据必须在当前搜索之前，
才能成为当前 query 可引用的背景。每个样本的 `provenance` 保留截止事件、实际注入的摘要和
query 引用。逐轨迹日志包含切片级可见事件、丢弃条目数、模型调用数和跳过原因。
`model_calls.compound_result_extraction` 记录复合搜索单对抽取调用数，
`compound_result_successes` 记录至少恢复一个经基线验证的候选文件的调用数。
`model_calls.usage_extraction` 记录其余单对兜底调用数，两者互不重叠。
`evidence_stats` 汇总首次解析阶段、缓存命中、静态配对、空响应及失败。
`episode_diagnostics` 和 `task_diagnostics` 分别记录每次搜索的候选、分片归属、解析状态，
以及每片的使用事件、补标和最终生成状态；`no_task_gold` 细分无候选与无后续使用。
`usage_evidence` 同时保存搜索与使用的调用 ID、调用位置和返回事件，`parsed_evidence` 仅保留相关配对。
只有 Stage 1 接收本片搜索与后续观察来写摘要；Stage 2 的输入单独构造。
query 是否遵循当时的语义边界，可用 `provenance` 里的两阶段 prompt、引用和理由抽查。

顺序模式的 `CONTEXT_PROMPT_VERSION` 为 `trace-task-context-v1`，
`SEQUENTIAL_QUERY_PROMPT_VERSION` 为 `trace-task-query-sequential-v3`。`provenance` 分别保存
Stage 1 的 `context_prompt/context_output`、最终 `goal_focus`、脱敏重写输入输出、
Stage 2 的 `prompt/query_output` 及首次输出、`issue_stripped_spec` 和 query 重写原因。
顶层 `issue_statement` 仍为完整原文，`answer`、`trace_answer` 和清洗契约保持不变。

符号禁止表仅保留含 `.` 的限定名、含 `_` 的标识符和多词 `CamelCase`，并保留领域词白名单。
普通的 `request/parse/match/application/list/string` 不因来自 gold 而被禁止，避免词形变化误报。
裸写 `configtypes/eventfilter` 等模块名单词也放行；带扩展名的文件名与路径仍独立拦截。

`model_calls.query_and_context` 是 Stage 1、Stage 2 与两种重写的总调用数；
`stage1_context/stage2_query/goal_focus_rewrite/query_rewrite` 是它的四个分项，不能再与总值相加。
这些是逻辑模型调用数，不包含内部 HTTP 重试次数。`MAX_RETRIES`、`RETRY_BACKOFF` 控制瞬时请求
失败的指数退避；429/500/502/503/504 与 `requests.RequestException` 最多重试三次，
400/401/403/404 等立即失败。
原始异常内容不打印，以免请求或凭证信息进入日志。`MIN_ISSUE_PROBLEM_CHARS` 注入裁剪辅助函数，
即使短问题触发其原文回退，Stage 2 入口仍移除剩余规格章节。

Open-SWE 的逐片模式在 `OPEN_SWE_BASELINE_DIR` 下缓存干净的基线。TaskFlow 使用
`evaluation/projects/taskflow/`。两者都用轨迹中的 `base_commit` 校验源码。

### 准备 TaskFlow 输入

更换原始数据时，在 `scripts/prepare_taskflow_traces.py` 顶部填写 `TRACE_PATHS`、
`PROMPTS`、`PRO_V1` 和对应版本，再运行一次预处理。默认版本与首轮试验一致。

```bash
conda run -n codesearch python scripts/prepare_taskflow_traces.py
```

预处理关联 `single_prompt × terra` 轨迹、`single_prompt` 提示表和 Pro v1，
核对提示哈希，按 issue 选择第一条具备可归属早期搜索的成功 Python 运行。
输出按仓库轮转排序，每条记录包含 `repo`、`base_commit`、原始 issue、轨迹和来源元数据。
Parquet 筛选数量记在预处理汇总的 `input_skipped`，后续挖掘只读取准备好的 JSONL。
预处理可保留修改前有可见返回的复合搜索，候选文件留到挖掘阶段确认。现有准备文件可以直接使用。

轨迹只有提交 diff 或退出记录时，`trace_answer` 为空，切片答案仍可按后续使用证据校验。
将 `evaluation/query_viewer.py` 的 `INPUT` 指向 `TASKFLOW_OUTPUT` 即可查看结果。


每条输出记录的核心结构如下：

```json
{
  "query_id": "trace-1",
  "repo": "owner/repo",
  "issue_statement": "...",
  "query": "Find the logic that can leave navigation state inconsistent ...",
  "answer": [
    {"file": "src/main/java/Navigation.java", "functions": ["afterCursor"]}
  ],
  "trace_answer": [
    {"file": "src/main/java/Navigation.java", "functions": ["afterCursor", "page"]}
  ],
  "source_event_indices": [7, 8, 9],
  "strategy": "semantic-generated",
  "source_events": [],
  "provenance": {"prompt_version": "semantic-query-v1", "query_reason": "..."}
}
```

查看生成的 query、patch gold 和原始 trace 时，修改 `evaluation/query_viewer.py` 顶部的
`INPUT`，然后启动动态 JSONL viewer：

```bash
conda run -n codesearch python evaluation/query_viewer.py
```

页面默认监听 `127.0.0.1:8766`，浏览器每两秒重新读取一次 JSONL，因此 query 文件变化后
不需要重新生成静态 HTML。

## 批量搜索评测

`scripts/evaluation.py` 对 query JSONL 中每条记录的顶层 `query` 执行一次评测，并按照
`ROUTES` 默认并列运行 `lexical`、`planned`、`codegen`、`ultra-codegen` 四条独立搜索路径，也可选取子集。每条路径保留 Top 20
结果并计算文件级 Precision/Recall/F1；存在函数或类 gold 时还会计算对应的
Precision/Recall/F1，没有对应 gold 时该组指标保持 `None`。
每条 query 同时保留两组分数：根级指标只对 query 自身的 `answer` 评分，
`query_plus_trace_answer` 则对 `answer ∪ trace_answer` 评分；`trace_answer` 子项单独列出本次
搜索命中的最终答案。route 汇总中的 F1 是各有效 query F1 的宏平均。报告还按 trace 合并
所有 query 的搜索结果，在顶层 `trace_coverage`
记录各 route 对最终答案的覆盖率；该值仅作为下游任务能力的旁证，不替代 query 自身指标。
如果 requested route 降级为其他 route，返回的结果仍参与质量指标，并通过 actual route、
route_fidelity 与 degraded 计数明确标识；抛异常的调用保留错误与耗时，不产生质量指标。

`ultra-codegen` 采用独立的 Stage C 两阶段合成流水线（与 `planned` 的 `QueryUnderstandingResult` 解耦）：先由 `RetrievalBriefExtractor` 抽取结构化检索简报（`schema="retrieval_brief:1"`，区分 `intent_kind`、`core`/`context` 概念与显式 `targets`，支持多条 `result` 相关关系），再在本地索引上执行纯确定性 `GroundedProbe`（汇报词项 `raw_df`/`eligible_df`/区分度、遗漏查询原词、`base_preview` 与 1 跳图关系证据），最后将原始 query、简报与探针证据输入 `codegen` 生成/修复/执行链。普通 `codegen` prompt 不变。Brief 失败时回退普通 `codegen`（`actual_route="codegen"`、`route_fidelity=false`）；Probe 异常时保留 Brief 继续 Brief-only；脚本执行失败时回退 `lexical`。可选 `understanding` 记录保存 `schema`、`status`、`elapsed`、`brief_attempts`、`result`、`error` 以及独立的 `probe_status`/`probe_elapsed`/`probe_truncated`/`probe_error`/`probe` 字段，单结果与对比 viewer 均可折叠展示，兼容缺失探针字段的旧报告。`codesense.search.search` 支持 `enable_probe`、`probe_config`、`precomputed_brief` 以复用完全相同的 `RetrievalBrief` 运行 `Brief-only` vs `Brief + Probe` 配对消融。总 `elapsed` 包含理解、探针及所有失败/修复阶段。

### 分阶段 Thinking 与分层 Snippet Rerank

CLI 可分别设置 `--brief-thinking`、`--codegen-thinking`、`--compiler-thinking`、
`--judge-thinking`、`--rerank-thinking`，取值为 `auto/on/off`。默认 `auto` 不发送
`enable_thinking` 字段；显式 `on/off` 用于支持该字段的端点。各阶段修复请求沿用所属模块设置。
评估脚本通过顶部五个 `*_ENABLE_THINKING` 参数注入，默认全为 `None`，报告 config 与 Viewer
meta 保留 `thinking` 字典供实验追溯。直接构造客户端时，省略参数继承 `LlmConfig`，
显式 `enable_thinking=None` 则覆盖配置并恢复服务端默认；字符串和整数不作布尔转换。

开启 `--rerank` 后，模型按 high/medium/low 分层保留候选；缺失或截断片段不作为删除依据。
客户端先解析全部合法条目、去重，再稳定按层级排序，最后截断 Top-K；同层保留模型顺序。
`--rerank-min-keep` / 脚本 `RERANK_MIN_KEEP` 默认 `10`，支持 `0` 关闭数量保底，
实际底线受请求 limit 和静态候选数限制。它保证数量，不保证文件覆盖。
静态补入项保留原始解释，不伪造 LLM relevance。

`route_result.rerank` 保留 `tier_counts`、`llm_selected_count`、`topped_up_count`、
有效 `min_keep` 及 `input_file_count` / `output_file_count` / `kept_files` / `dropped_files`；
失败时回退静态列表并保留相同审计字段。`pre_rerank` 仍用于同次运行的质量对照。
真实质量与延迟收益需先冻结完整候选池，拆分 prompt/排序、thinking 和数量底线做消融；
代码与离线单测通过不代表实验目标已达到。lexical 仍跳过扩展与 rerank，独立的 judge 开关不变。

### 固定脚本离线重放与 IDE 调试

planned 与 ultra-codegen 的 `understanding` 都会保存；planned 后续失败降级时仍保留理解记录。
codegen 与 ultra-codegen 支持零 LLM 重放（不重放 planned 的非受限计划脚本）：

```bash
conda run -n codesearch python scripts/replay_script.py \
  --eval-json outputs/taskflow_python/codesense-evaluation-1203.json \
  --query-id '<报告中的 query_id>'
```

默认输出到 `outputs/replay/<短 ID>/`，按该 query 实际存在的路线生成 `codegen_replay.py`
和/或 `ultra_codegen_replay.py`；没有脚本型路线时明确报错，不加载索引。
也可设置入口的 `DEFAULT_EVAL_JSON`、`DEFAULT_QUERY_ID`、`DEFAULT_OUT_DIR`；命令行优先，
`--indexes-dir` 指定本地索引缓存，`--out-dir` 指定输出目录。生成文件包含准备区、可直接打断点的
脚本正文和统一评分收尾，不使用 `exec(string)`；可在 IDE 或 conda 环境直接运行。
这些原生调试文件只用于可信报告，经过导出时静态预检，但不安装会干扰 IDE 的步数追踪；
手工编辑或运行死循环时需要自行停止。批量模式仍使用受限执行器和执行预算：

```bash
conda run -n codesearch python scripts/replay_script.py \
  --eval-json outputs/taskflow_python/codesense-evaluation-1203.json --batch
```

重放只读本地索引，不 clone、重建或调用模型，`intent` 禁用。它复用在线 target、Top 20、排序、
lexical backfill 与评测评分，分别记录 `primary` 和最终命中、原报告指标和差值、索引指纹。
`original_actual_route` / `original_route_fidelity` 表示原报告身份，当前 `actual_route` 表示重放结果，
历史失败脚本会明确标注；缺失脚本、索引或版本不匹配也会保留诊断，不冒充成功 primary。
重放 elapsed 仅包含本地执行与收尾，不等同原在线耗时，也不能验证新 prompt 或修复模型的效果。

消融可通过 `evaluation.script_replay.replay_evaluation(..., context_overrides=...)` 注入
`normalize_identifier_affixes`、`subtoken_fallback`、`subtoken_cap`、`normalized_identifier_weight`
及 `subtoken_weight`，不允许替换 judge 或存储依赖。前两项默认开启；比较时需要保持同一报告、
同一索引指纹、同一组 query，并分开比较 primary、最终指标和降级率。

Stage B 另外支持 `cohere_boost`、`dedup_cross_unit_terms`、`low_priority_kind_weight`，
最终默认分别为 `0.20`、`True`、`0.5`。`export_debug_scripts(..., context_overrides=...)`
接受同一组参数，并在独立脚本中恢复覆盖值。复现旧排序可用
`{"cohere_boost": 0.6, "dedup_cross_unit_terms": False, "low_priority_kind_weight": 1.0}`。
`planned` 执行器及其最终排序不应用本轮策略。明确请求 variable/field 时不降权，
`by=` 单通道读取保持原始分数。

反向依赖投影支持 `project_backward_decay=0.85`、`project_hub_fanout_pivot=5.0`。
仅反向 `calls/references/imports` 传播分数衰减；每种边独立按满足置信度条件的去重调用方数统计 Hub，
超过 pivot 后再乘 `1/sqrt(fanout/pivot)`，不受输出 `kind` 过滤影响。源节点自身、正向投影、归属与继承边保持原权重。
结构证据按 `(unit, signal, detail, field)` 签名取最强路径分；不同签名仍累加，不为最终节点总分设置硬封顶。
该签名不含源节点 ID：不同成员或独立分支具有同一签名、汇合到同一宿主时也取最大值；
需要独立累加时应使用不同的通道/label，本期不引入全局来源标识。
两参数通过 `EvalContext` 注入；replay/export 的 `context_overrides` 同样支持，且分别要求有限非 bool 数值
`0 < decay <= 1`、`pivot >= 0`（`pivot=0` 禁用 Hub 阻尼）。回退投影计分可使用
`{"project_backward_decay": 1.0, "project_hub_fanout_pivot": 0.0}`；结构见证去重契约仍保留。
四份报告 × 四路由的固定产物离线验收、九项指标及 MRR 权衡归档在
`outputs/replay/project-damping-2026-12-07/`。planned 使用保存的 understanding 回放，不代表新模型生成效果或在线时延。
两组配置共 57 项必过检查通过（16 项旧参数指标、37 项默认组指标、4 项输入完整性检查）。旧参数组的 gold 指标全部零漂移；
223/224 组命中顺序和分数严格一致，Java qwen4 codegen 首题因同源结构见证去重而改变部分排序，
gold 指标不变，因此 `1.0 / 0.0` 不表示关闭结构见证修复。

`cohere_mutual_seeds` 仅存在于 2026-12-06 消融阶段，因回撤未通过验收而移除；当前 API
拒绝该参数。历史实验和独立脚本请按 `outputs/replay/stage-b-2026-12-06/provenance.json`
恢复清理前源码归档；该记录来自 dirty HEAD，仅 checkout 所记 commit 不足以复现。

### QL 脚本可靠性与检索辅助

推荐 `match("Identifier")` 或 `match({"cache": 2.0, "buffer": 1.0})` 扁平召回；仍可使用原有
`QueryUnit` / satisfier 构造器。已知单元素和 list 自动转为 tuple，脚本内上下文算子可省略 ctx，
显式位置参数和 `ctx=ctx` 保持兼容。`only` / `project` 的 function/class 仍为精确 kind，
`callable` 聚合 function/method/constructor，`type` 聚合所有类型声明。

`boost(base, signal)` 只为 base 的已有候选增加有界辅助分，不召回 signal 独有节点；多个独立答案
应使用 `|`。`cohere` 复用 lexical 的局部图加权逻辑。`only(file=...)` 支持 glob、目录前缀和
完整路径段，且始终只过滤已有候选。私有下划线与复合词回退在查询时生效，无需重建索引；
subtoken 受 ICF、同源去重和单 Term/字段贡献封顶约束：上限包含该组有效子词的最大 ICF，
以相同字段、权重和 ICF 基准的 exact 原始贡献为参照，不承诺跨字段或多单元最终排序。
`cohere(hops=2)` 表示恰好两跳，`boost=0` 关闭连贯性加权；布尔值不是合法加权系数。
PATH 索引尚未启用。

默认 `max_codegen_repairs=1` 为静态与运行期共用预算。仅在 `judge=False` 且预算未耗尽时，
允许对非预算异常或空 Frag 进行最多一次运行期修复，携带前 20 条已执行算子轨迹；
`judge=True` 或步数耗尽不执行运行期重试。每版脚本均重新静态校验，最终失败仍保留脚本和诊断并降级。

### 返回预算与多 K 指标

所有搜索入口默认上限为20。codegen / ultra-codegen 的生成和修复prompt固定要求最多20个候选，运行期也限制为20；
调用方可用`limit=1..20`截取最终结果，`limit=0`保持空返回，两种脚本型 route 均不接受大于20的请求。
lexical/planned的显式较大预算不受这一脚本型 route 上限限制。

成功codegen / ultra-codegen不足K时，保留原始顺序，使用一次lexical检索去重追加；分数不跨来源混排。
补齐沿用同一hard target，不保证原脚本关系成立。开启`judge=True`时仅判断新增批次一次，
过滤后不足K直接返回，不继续补齐或重新执行脚本。搜索耗时包含补齐和这次可选判断。

两套评测入口默认`SEARCH_LIMIT=20`、`METRIC_CUTOFFS=(1,5,10,20)`；修改预算时也要调整cutoffs，
不能超过SEARCH_LIMIT。`()`禁用多K指标。每个query/route只调用一次公开search，`metrics.at_k`
和`query_plus_trace_answer.at_k`从最终列表前缀计算文件/函数/类 Recall 和各自的 MRR。
K按原始代码元素位置计数，不是K个独立文件；同文件的多个命中仍占多个位置，不改变gold分母。

`file_mrr`、`function_mrr`、`class_mrr` 分别取首个正确文件、函数、类在原始结果列表中的
位置 `r`，单 query 得分为 `1/r`，有该类型 gold 但未命中计 `0`。函数按文件路径和函数身份匹配，
类还要求返回元素的 `kind="class"`，与现有 Recall 口径一致；Python 保留限定名称。
没有函数/类 gold 时，对应 MRR 为 `null`，不计入该类型的宏平均。汇总仅统计有 metrics 的 query，
跳过或失败且没有 metrics 的 query 不参与平均。final、primary、query + trace answer 和各 K 前缀均独立评分。
旧 `mrr` 保留为 `file_mrr` 的兼容别名；viewer 的 File / Func / Cls MRR 三列适用于实时、离线和对比模式。
离线 viewer 加载时保留已有分数（包括 `null`），缺失的 MRR 从保存的 hits 和有效 gold 补算，
覆盖 final、primary、query + trace answer、多 K 和整体汇总。优先沿用 `gold_files/functions/classes`；
缺失时才按报告的测试文件选项及存在标记清洗原始答案。旧 `mrr` 可直接兼容为 File MRR。
补算只发生在内存，不调用模型、不读取源码索引、不重新搜索、不改写 JSON；缺少 hits 或 gold 的部分仍显示 `—`。

报告的`retrieval_stats`记录请求数、原始数、补齐数、最终数、不同文件数和预算使用率；
underfilled仅表示未达到数量上限，不等同运行失败。两个脚本型 route 额外保存`primary.hits/metrics`，
`retrieval_mode`为实际 route 或其`_with_lexical_backfill`形式；最终hit的`source`为实际脚本型 route 或`lexical_backfill`。
`supplementation`记录是否尝试、接受数量及错误；整路降级仍用既有actual_route/route_fidelity标识，
不冒充成功codegen的primary。汇总分别保留最终与primary分数，新字段缺失的旧报告不补零。
viewer 顶部“本次评估整体效果”表将 codegen、ultra-codegen 各拆为 final / primary 两行，
分别展示已记录的有效 query 数、文件/函数/类 P、Recall、F1 与三种 MRR。primary 的样本数可能小于
final，不将两者视为相同样本集合；旧报告缺失 primary 时标为“未记录”，指标显示 `—`。
实时页面、已保存报告及多报告对比中的原报告汇总共用此表；离线仅补算缺失 MRR，不补零或覆盖已存指标；未知 route 仍动态展示。
数量、多 K 简表和可折叠的 primary 详情保留，补齐来源不会覆盖 gold/trace 的颜色语义。
各K是一次最大预算结果的前缀，不等同分别请求不同K的独立搜索实验。

运行前直接编辑脚本顶部的 `BENCHMARK`、`PROJECT_PATHS`、`ROUTES` 和模型参数，然后执行：

```bash
conda run -n codesearch python scripts/evaluation.py
```

默认会在 `127.0.0.1:8765` 启动只读的实时结果页，并只在终端打印访问地址，不会自动
打开浏览器。手动打开该地址后，每完成一条 query 就会追加一张结果卡：绿色表示命中的
query answer，紫色表示只命中 trace answer，红色表示未命中的答案，灰色表示额外搜索结果；
页面同时显示每个 route 的 query 指标与 `query + trace answer` 指标。所有卡片都保留在同一
页中，评测结束时展示 route 汇总及逐 trace 的最终答案覆盖情况。
这个轻量页面只在评测进程运行期间提供；如不需要，可将脚本顶部的 `VIEWER_ENABLED` 改为
`False`，端口可通过 `VIEWER_PORT` 调整。viewer 启动、推送或浏览器断连不会中止评测，
也不会影响最终 JSON 报告写出。

评测进程退出后，使用统一离线 viewer 浏览或对比已保存的报告：

```bash
conda run -n codesearch python evaluation/evaluation_viewer.py
```

默认监听 `127.0.0.1:8767`，终端打印地址后由你手动打开，不自动启动浏览器。
入口顶部的 `ROOTS` / `PORT` 可修改扫描目录和端口，默认递归扫描：

- `evaluation/claude/outputs`
- `evaluation/codegraph/outputs`
- `outputs`

页面顶部提供可搜索的分组下拉框，显示文件来源、相对路径、更新时间、query 数与 routes；
单选文件后点击“加载所选结果”。点击“刷新目录”可发现新增或更新的报告，无需重启。
只索引有效评估 JSON，跳过 JSONL、raw/隐藏目录、符号链接及非报告 JSON。
缺失目录视为空；选择后重新读取完整报告，损坏、删除、写入中或渲染失败会提示错误，保留上一次成功展示。

单模式继续展示指标、gold、搜索结果、红绿 diff、摘要及逐 trace coverage，另可折叠查看 script、
primary 与原始 runtime。兼容当前单 query 结构及旧版一个 case 包含多条 `searches` 的结构。
策略列表保留 `config.routes` 的顺序，并自动补入 query 结果中实际出现的 route（包括 `ultra-codegen`）；
目录、单结果、实时与对比视图均不依赖固定的三策略名单，旧报告没有对应结果时不伪造数据。
按 Ctrl+C 退出服务。所有离线行为只读取报告，不执行搜索、评分、LLM 或修改结果文件。

### 多报告按 query 对比

在同一页面开启“对比模式”，选择至少两份结果文件，再点击加载。
切回单模式保留第一项选择，目录刷新保留仍存在的选择。旧 `evaluation_compare_viewer.py` 启动包装已删除，
所有评估结果统一通过 `evaluation/evaluation_viewer.py` 进入。

页面按query_id并集对齐，保留首份报告顺序，每个报告内的各route分别成行；一条query下即可比较
文件/函数/类P/R/F1、MRR、多K前缀指标、耗时和返回数量。query自身与query+trace分组展示，
搜索结果、gold diff、补齐前primary、来源和脚本均可折叠查看。根级codegen指标可能包含lexical补齐，
纯codegen表现请查看primary，而不是把混合指标当成原始codegen分数。

缺少结果标记未评测；跳过、运行失败和成功零命中分开；None或未记录字段显示“—”，不补零。
同一query的repo/base_commit、文字、gold、测试文件口径或预算不一致时显示警告并关闭优劣高亮；
计时范围不同只展示原值，不标记谁更快。重复或缺少query_id的报告会明确拒绝，避免按位置或模糊文字错配。
无法对齐 query_id 的旧报告仍可单独查看。各报告原汇总及 trace coverage 独立折叠展示，不在不同样本集之间排名。

Claude 等含 runtime 的结果会在 query 下直接展示模型、input/output/total tokens、API/运行/检索/准备耗时、
轮次和 CLI 费用估计 USD，并保留原始 runtime 折叠。原始列只显示报告记录值，不补算 total tokens 或价格；
失败 query 的已记录成本仍展示，缺失项为“—”，运行成本不作为搜索质量分数或跨口径快慢排名。

统一消耗记录采用 `runtime.token_usage`（`schema_version="token-usage:1"`），包含未缓存输入、
缓存写入、缓存读取、输出四个互斥桶。OpenAI 的输入已包含缓存，Anthropic 的 `input_tokens`
不包含缓存，两者先按协议归一化再汇总；reasoning 属于输出，不重复累加。
CodeSense 按 query 隔离采集 brief、understanding、codegen、repair 和 judge 的全部实际请求，
降级前已发出的请求也计入轮次；未上报 usage 时保留已知轮次、将该 query 的总 token 标为未知。
Claude 优先按 session 消息的去重 `message.id` 计数，无法确定时沿用 `num_turns`。
确定未调用模型的 lexical（未启用 judge）及 CodeGraph 记录真实零消耗；旧报告缺失 runtime 不补零。

单 query 以及顶部 final 汇总新增可展开的“折算 Token”：
`uncached + 1.25 × cache_write + 0.10 × cache_read + output`。
这是展示用处理量，非货币费用；权重不写入结果文件。展开可查看原始桶、累计总量、轮次、阶段和上报覆盖数。
汇总 token 均值/中位数/P95 仅使用有效且完整上报的 query，轮次使用已知轮次的有效 query；
`all_executed_sum` 包含失败 query 的已知消耗，覆盖不足时只是已知部分，不代表完整账单。
旧 Claude 报告在缺少新字段时从原始 usage 仅在内存中补算，不覆盖已有统计或改写磁盘文件。
记录收集为线性扫描，精确中位数/P95 复用排序实现，复杂度为 `O(N log N)`。

总表的 `Tokens / Gold Hit` 分别给出每命中一个正确文件/函数的折算成本，
分母仅统计与 token 累计相同的已完整上报 query；零命中或缺失命中数组显示 `—`。
对比页同时展示 `Recall / 10K 唯一输入`（召回率百分点 / 万输入 token），仅在质量与成本覆盖
同一批全部有效 query 时计算；零 LLM 显示 `N/A (0 LLM)`，不显示除零无穷大。
历史 normalized summary 缺少命中计数时，校验原子桶累计值及 query 数一致后才在内存中补齐。
`quality_evidence` 保留质量指标的实际数值样本数与均值，`latency_evidence` 保留计时样本数与
逐结果范围；这些字段不包含折算权重。轮次轴按已知轮次样本数核验覆盖，质量轴按所选指标
自身的数值样本数核验；延迟轴区分 wall/search 来源及逐结果范围，悬停显示实际秒值。
只有 token 和轮次都完整上报且均为零，才确认路线为零 LLM。

对比页及有至少两条路线、已上报成本的单报告总表下方新增原生 SVG Pareto 图。
可切换 File/Fn/Cls@20、File/Fn MRR、File F1，以及折算 Token、新输入、LLM 轮次、平均延迟；
默认使用 `log10(1+x)` 刻度兼容零成本，也可切换线性。虚线按成本连接同家族，
实线标出当前坐标下的非支配前沿；悬停或键盘聚焦显示成本细分及命中成本。
缺失所选坐标的路线不画点、不补零；query/gold/版本/预算、有效样本数或计时范围不一致时提示
“仅供跨实验趋势参考”。家族轨迹不代表配对实验或随预算单调提升的因果证据。
`start_evaluation_viewer(path, port=...)`、`start_comparison_viewer(reports, port=...)` 编程接口迁至
`evaluation.viewer`，仍可预载指定文件；实时评估 SSE 保留在该包中。
benchmark JSONL 查看入口位于 `evaluation/query_viewer.py`，不纳入综合评估 viewer 包。

Viewer 实现集中在 `evaluation/viewer/`：`reports.py` 适配报告，`comparison.py` 对齐与对比，
`catalog.py` 发现报告，`server.py` / `app.py` 管理离线服务，`page.py` / `runtime.py` 共享页面组件，
`live.py` 提供实时 SSE。综合评估入口仅设置 `ROOTS` / `PORT` 并启动服务；JSONL 查看器独立运行。

项目路径优先使用 `PROJECT_PATHS`；未映射的仓库会在 `evaluation/projects/` 中按
repo/base_commit 查找。提供 commit 时克隆并 checkout 指定版本，未提供时才浅克隆默认分支。
CodeSense 索引保存在
`evaluation/projects/.indexes/`，项目源码、索引和评测输出都不提交到版本库。

## CodeGraph search baseline

使用固定版本的已发布 CodeGraph CLI，逐 query 直接执行一次 `codegraph query`，
结果项名为 `codegraph-search`；不依赖 Agent/MCP，首期不包含 explore，也不要求源码构建。
CLI 安装与 Agent 配置分开，评测不需要运行 codegraph install --yes。
scripts/evaluate_codegraph.py 与现有 evaluation.py 一样使用顶部硬编码参数，
方便直接运行和 IDE 调试；参数由 main() 注入业务对象，不要求命令行参数或另建配置文件。

CodeGraph 与 CodeSense 共用 `evaluation/projects/` 中按 repo/base_commit 命名的源码缓存，
已有目录校验 HEAD 和源码状态后复用，缺失才 clone；不切换已有目录的 HEAD。
原生 init 索引独立放在该项目的 `.codegraph/`，不改写 CodeSense `.codesense/` 或 `.indexes/`。
准备记录放 `evaluation/codegraph/.metadata/`，报告和 raw 放 `evaluation/codegraph/outputs/`；
共享源码缓存与上述运行产物均已忽略。

search_elapsed 只记录启动命令到退出并完整接收输出的时间，停止计时后才解码、解析 JSON、
转换结果、评分和展示；安装、clone、checkout、init 不计入该时间。CodeGraph 报告中的
elapsed/wall_elapsed 只是 search_elapsed 的兼容副本，latency_scope=cli_command。
CodeSense 现有计时字段保持原义，比较时不能忽略两种边界的差异。

评分与汇总已提取到 evaluation/retrieval_metrics.py 和 retrieval_report.py，双方共用文件/函数/类指标和 MRR。
Top K 按原生符号数计算；File / Func / Cls MRR 分别按首个对应 gold 命中的原始 hit 排名计算，旧 `mrr` 仍为文件口径。
include_test_files 沿用现役 gold 范围语义，不额外删除返回的测试 hit。
报告兼容已有离线 viewer，不新增实时服务。

详见 [入口说明](codegraph/README.md)、
[spec](../docs/superpowers/specs/2026-11-01-codegraph-search-baseline-design.md) 和
[plan](../docs/superpowers/plans/2026-11-01-codegraph-search-baseline.md)。
修改入口顶部参数后运行 `conda run -n codesearch python scripts/evaluate_codegraph.py`。
已用用户安装的 1.6.2 验证真实 CLI 小样本与索引复用，尚未执行完整 benchmark。
该版本使用用户确认的 `init ROOT --yes`；init 产物留在共享项目的独立 .codegraph/ 中。

## 为什么和 `codesense/` 分开

```
codesense/     核心功能实现  →  研究要做的那件事本身：给一个查询，返回代码元素
evaluation/    研究脚手架    →  为了验证它而搭的架子：算分、跑批、归档
```

依赖方向必须单向：

```
evaluation  ──依赖──>  codesense          ✅
codesense   ──依赖──>  evaluation         ❌
```

`pyproject.toml` 里 `include = ["codesense*"]`，所以 `pip install` 出来的只有核心，
不含本目录。等哪天核心要单独发出去给别人用，别人要的是检索能力，
不是检索能力外加半套评测设施。

反向依赖是悄悄长出来的：某天你在 `codesense/filters/` 里想用一下这里的某个小工具，
import 一下很方便，当时也确实能跑，等半年后要拆才发现核心拖着整个评测层。
**现在拦住比那时候拆便宜得多。**

## 建议放什么

| 文件 | 内容 |
|---|---|
| `models.py` | 评测领域的数据（`EvalReport` 之类），**不要**塞进 `codesense/` |
| `metrics.py` | 指标。代码检索一般用 MRR / MAP / nDCG@k / Recall@k |
| `harness.py` | 读 `data/` 里的标注，对着检索结果算分 |
| `experiment.py` | 跑一次实验并把配置/环境/结果/评分归档到 `runs/` |

指标别写成一排散函数——它们是典型的「有多种做法」，
按 ARCHITECTURE.md 的规则先定一个 ABC 再写实现，之后加指标不用改调用方。

## 归档要有哪四样

跑实验不要在终端里手敲一串参数跑完就完事，三个月后你不会记得当时改过什么。
每次运行往 `runs/<时间戳>-<名字>/` 至少写这四样：

| 文件 | 内容 |
|---|---|
| `config.yaml` | 配置**快照**，不是「用了 default.yaml」——那个文件下周就会被改 |
| `environment.json` | git commit、**有没有未提交的改动**、Python 版本、机器名、时间 |
| `result.json` / `report.txt` | 结果，机器读的和人读的各一份 |
| `metrics.json` | 分数及分子分母 |

`runs/` 已在 `.gitignore` 里，产物不进版本库；`experiments/` 里的配置和结论要进。
