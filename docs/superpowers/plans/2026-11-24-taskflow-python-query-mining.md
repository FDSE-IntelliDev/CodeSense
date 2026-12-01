# SWE-TaskFlow Python Query Mining Implementation Plan

> 首轮试验归档。当前生成流程见[逐切片 Query 生成设计](../specs/2026-11-26-sequential-trace-query-mining-design.md)。

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 先验证现有 trace mining pipeline 的改进，再用 Python 的 TaskFlow 成功轨迹产出可审核的语义检索样本。

**Architecture:** `mine_task_queries()` 保留分段、答案校验和批量生成三个阶段。命令解析与基线符号校验分开，新增早期生成模式，从共同前缀批量生成候选 query，经人工绑定和验收后输出 `PreparedQuery`。TaskFlow 适配器在第二阶段把源数据转换为同一个 `TraceCase` 契约。

**Tech Stack:** Python 3.10+、标准库 `ast` 和 `shlex`、现有 Java AST、PyArrow evaluation 依赖、pytest、Ruff。

**Spec:** [SWE-TaskFlow Python 语义检索 Benchmark 设计](../specs/2026-11-24-taskflow-python-query-mining-design.md)

## 全局约束

- 在 `codesearch` conda 环境中运行代码。实验参数由入口传入，密钥使用 `CODESENSE_API_KEY`。业务逻辑留在 `evaluation/`。
- 只静态解析获准的 trace 命令。答案的文件与符号以 `repo + base_commit` 为准。保持已有 Java 答案规则、旧 prompt 模式和 JSONL 的兼容性。
- 早期生成只看 issue 和共享前缀。完整轨迹、分段摘要、答案和补丁用于分段、标注和审阅。
- TaskFlow 首轮只接收 `single_prompt`、`terra`、Python、`resolved == true` 且 `reward == 1` 的记录，关联 Pro v1。
- 第一阶段通过后再实现 TaskFlow 适配器。实验数据、源码缓存和产物放在未跟踪目录。暂存与提交需遵守用户授权并保持范围仅含本项目改动。

## 审查重点

| 容易出错的输入 | 验证位置 |
|---|---|
| `grep ... \| head` 与 `head FILE` 意义不同。混合输出也可能冒充精确读取。 | 任务 1 验证动作类型与证据归属。 |
| 同一 Python 文件中的两个类都有 `load()`，一次宽范围阅读不应把两个方法都确认。 | 任务 2 验证限定名称、后续使用与基线 AST。 |
| `trace_answer` 有符号，但切片 `answer` 只有文件。 | 任务 2 验证补标只由切片 `answer` 触发。 |
| 后续事件和分段摘要含有修复专用词，候选 query 顺序与切片顺序也可能不同。 | 任务 3 验证生成请求边界、显式绑定与答案子集。 |
| 搜索调用的输出乱序，最终提交调用没有工具返回，或者数据版本无法对齐。 | 任务 4 验证按 ID 配对、终止事件和输入记录筛选。 |

## 文件分工

| 文件 | 职责 |
|---|---|
| `evaluation/trace_commands.py`（新） | 静态识别白名单 shell 动作和归一化源码路径。 |
| `evaluation/trace_search.py`、`evaluation/task_segmentation.py`、`evaluation/task_supervision.py` | 调用语言规则、匹配搜索与阅读、确定切片及答案证据归属。 |
| `evaluation/function_grounding.py`、`evaluation/answer_cleaning.py` | 在基线验证 Python 和 Java 的声明、名称和范围。 |
| `evaluation/query_mining.py`、`evaluation/query_review.py`（新） | 批量生成候选、整理审阅输入、校验人工绑定、构造正式样本。 |
| `evaluation/trace_adapters/taskflow.py`（第二阶段新建） | 关联 Parquet 记录，挑选成功轨迹并转换为 `TraceCase`。 |
| `scripts/mine_trace_queries.py`、`evaluation/README.md` | 实验参数、数据源调度和复现实验说明。 |

## 第一阶段：先优化现有 pipeline

### 任务 1：语言无关的命令和路径证据

**文件** `evaluation/trace_commands.py`、`evaluation/trace_search.py`、`evaluation/task_segmentation.py`、`tests/unit/evaluation/test_trace_search.py`。

**接口** `parse_source_actions(command: str, *, workspace_root: str, cwd: str) -> tuple[SourceAction, ...]`。`SourceAction` 记录 `kind`（`search`、`enumerate`、`read_range` 或 `read_file`）、可确定的仓库相对路径和可选闭区间。为搜索结果解析与任务监督传入语言和工作目录。旧调用默认使用现有 Java 规则。

- [ ] 增加 `test_whitelisted_shell_actions_preserve_evidence_kind`。验证 `cd /app && nl -ba pkg/config.py | sed -n '10,30p'` 产生 `pkg/config.py` 的 10–30 行读取。`grep ... | head -n 20` 产生搜索动作。`find`、`rg --files`、`ls` 只产生文件候选。空结果、无法划分的混合输出、越出仓库的路径和 `find -exec` 不能产出确认的源码位置。
- [ ] 在 `codesearch` 运行 `pytest tests/unit/evaluation/test_trace_search.py -k whitelisted_shell_actions`，确认新用例因缺少相应支持而失败。
- [ ] 实现静态解析，并在 `parse_episode_candidates()`、读范围提取和分段输入处接入。精确使用 [spec 的白名单](../specs/2026-11-24-taskflow-python-query-mining-design.md#阶段一分割搜索任务)。对缺少文件名的输出仅在唯一显式目标可确定时关联，处理工具错误、空匹配和截断。已有结构化工具仍按原来方式识别。
- [ ] 运行 `pytest tests/unit/evaluation/test_trace_search.py tests/unit/evaluation/test_task_segmentation.py tests/unit/evaluation/test_task_supervision.py`，验证扩展命令和原有 Java 证据规则均通过。

### 任务 2：Python 的基线符号校验与现有补标流程

**文件** `evaluation/function_grounding.py`、`evaluation/answer_cleaning.py`、`evaluation/trace_search.py`、`evaluation/task_supervision.py`、`evaluation/query_mining.py`、对应的 `tests/unit/evaluation/test_*.py`。

**接口** 扩展为 `FunctionGrounder(repo_root: Path, scanner: JavaDeclarationScanner | None = None, *, language: str = "java")`，保留 `functions_in_range()`、`classes_in_range()`、`existing_functions()`、`existing_classes()` 的返回契约。`clean_record(record, repo_root, *, language="java")` 使用同一套声明和符号匹配规则。分段后继续调用 `supervise_search_task()`。

- [ ] 增加 `test_python_grounder_resolves_qualified_methods`。用含 `Loader.load`、`Fallback.load`、`async def refresh` 和后续新增函数的基线 fixture。断言两个 `load` 通过限定名区分，歧义的短名无法确认，新增函数无法通过基线校验。类声明的阅读范围与方法范围分别验证。
- [ ] 增加 `test_python_slice_fallback_uses_only_confirmed_files`。用直接构造的 `TraceCase` 覆盖三个切片。仅被枚举的文件使切片得到 `no_task_gold`。已有文件级 gold 的切片即使 `trace_answer` 有函数，仍触发补标。模型提议位于候选文件或基线上不存在的符号时得到 `no_symbol_gold`。另加成功补标分支，断言保留原 `task_index`。
- [ ] 运行 `pytest tests/unit/evaluation/test_function_grounding.py tests/unit/evaluation/test_query_mining.py -k 'python_grounder or python_slice_fallback'`，确认用例反映当前 Python 支持的缺口。
- [ ] 使用 `ast.parse()` 和节点的 `lineno`、`end_lineno` 提取 Python 模块函数、同步与异步方法、类和限定名称，缓存每个基线文件的结果。将同一声明数据用于直接证据、批量补标和输出清理。切片证据继续按完整轨迹的最近搜索归属。只在编辑后行号有可靠基线对应时利用其范围。让 Python `trace_answer` 按已确认的最终表述、参考补丁文件和基线声明提取，并保留证据不足时的空结果。
- [ ] 运行 `pytest tests/unit/evaluation/test_function_grounding.py tests/unit/evaluation/test_answer_cleaning.py tests/unit/evaluation/test_task_supervision.py tests/unit/evaluation/test_trace_search.py tests/unit/evaluation/test_query_mining.py`，确认 Java 默认兼容和 Python 补标规则。

### 任务 3：在现有入口验证早期批量生成和审阅

**文件** `evaluation/query_mining.py`、`evaluation/query_review.py`、`scripts/mine_trace_queries.py`、`tests/unit/evaluation/test_query_mining.py`、`tests/unit/evaluation/test_semantic_trace_pipeline.py`、`tests/unit/test_mine_trace_queries_script.py`。

**接口** `mine_task_queries(..., query_mode="retrospective") -> MiningBatch` 增加显式 `early` 模式。默认保持旧调用兼容。`MiningBatch.review: EarlyQueryReview | None` 按 trace 保存共同前缀位置、编号独立的候选 query 和原 `task_index` 的已校验切片。`evaluation/query_review.py` 提供 `finalize_review(review: EarlyQueryReview, decisions: Sequence[ReviewDecision]) -> tuple[PreparedQuery, ...]`。审批记录包含 `trajectory_id`、`candidate_id`、`task_index` 和保留的 `answer`。

- [ ] 增加 `test_early_batch_prompt_is_bounded_by_shared_cutoff`。构造两条切片并在分段摘要、生成截止后的工具结果和最终补丁填入不同的哨兵文本。捕获生成调用，断言一条 trace 只有一次 query 生成请求，含 issue、允许的前缀和 `Requirements`，且所有标注哨兵均未出现。第一条源码读取早于首次搜索时也应截断。不能可靠判定的工具动作之后不继续放入前缀。
- [ ] 增加 `test_review_binds_by_ids_and_only_retains_verified_symbols`。让候选顺序与切片顺序相反，通过显式 ID 绑定。断言错误 ID、目标重复、答案超出已验证集合和收窄后无符号的决定会被拒绝。审核通过的样本保留切片原 `task_index`、基线和对应证据；其余记录只存在于审阅产物。
- [ ] 运行 `pytest tests/unit/evaluation/test_query_mining.py tests/unit/evaluation/test_semantic_trace_pipeline.py -k 'early_batch or review_binds'`，确认新行为尚未覆盖。
- [ ] 保持原有分段和监督调用。新增只接收实际 issue、早期事件前缀及实验配置的生成 prompt。候选 `query`、`reason`、`anchor_terms`、`semantic_constraints` 继续经过现有结构与语义校验，路径检查纳入 Python 路径。生成与绑定分别使用自己的编号。
- [ ] 在现有脚本增加 `--query-mode early` 和 `--review-output PATH` 导出审阅记录，以及读取 `--review-input PATH --decisions PATH --output PATH` 产出正式 JSONL 的调用方式。审阅仅需填写小规模的 JSONL 决定文件，正式结果继续用现有 viewer。验证实际的输出路径、生成前缀和跳过原因记录。
- [ ] 运行 `pytest tests/unit/evaluation tests/unit/test_mine_trace_queries_script.py`。用现有 Open-SWE Java fixture 跑原模式和新模式，再用直接构造的 Python `TraceCase` 完成一次分段、校验、生成、审阅导出的端到端检查。**此阶段验收通过后开始 TaskFlow 适配。**

### 第一阶段审核

第一阶段的命令与路径解析、Python 基线符号校验、早期生成和本地审阅导出已实现。
Open-SWE Java fixture 覆盖旧入口和早期 CLI。构造的 Python `TraceCase` 覆盖切片证据、
补标失败、共享截止时点和人工收窄。另用构造的轨迹完成了一条包含两个生产文件和
两个函数的审阅导出。模型调用由 fixture 提供响应。

`ruff check .` 和 `ruff format --check .` 通过。定向回归 158 项通过。
全仓 pytest 1297 项通过，45 项按配置排除，1 项 CodeGraph 进程超时测试失败。
从当前 HEAD 导出的基线也复现了同一失败。

阶段二以用户审核通过为启动条件。

## 第二阶段：接入 TaskFlow 并跑 Python 小样本

### 任务 4：TaskFlow 适配器和 Python 实验入口

**文件** `evaluation/trace_adapters/taskflow.py`、`scripts/mine_trace_queries.py`、`tests/unit/evaluation/test_taskflow_adapter.py`、`tests/unit/test_mine_trace_queries_script.py`、`evaluation/README.md`。

**接口** `iter_taskflow_cases(trace_paths: Sequence[Path], *, pro_v1_path: Path, prompts_path: Path, source_revisions: Mapping[str, str], skip_reasons: Counter[str]) -> Iterator[TraceCase]`。入口追加 `--source taskflow`、可重复的 `--trace PATH`、`--pro-v1 PATH`、`--prompts PATH` 和源版本参数。`--max-issues` 按成功 join 且去重后的 issue 限制首轮规模。输出进入任务 3 的早期模式。

- [x] 增加 `test_taskflow_accepts_only_joined_successful_python_runs`。fixture 包含重复成功运行，失败、非 Python、冲突 ID、缺失基线、提示哈希不匹配和 `status="successful"` 但 `reward=0` 的记录。断言只选择最早具备有效早期搜索的成功运行，并保留原 ID、源版本和实际用户输入。无法关联的记录给出明确跳过原因。
- [x] 增加 `test_taskflow_binds_parallel_calls_and_keeps_search_before_submit`。JSON 消息包含两个搜索调用和反序返回，断言按 `call_id` 正确关联，优先读取 `extra.raw_output`。末尾是无对应返回的提交调用和 `role="exit"`；此前搜索仍有效。仅有补丁或退出记录时，`trace_answer` 可为空。
- [x] 运行 `pytest tests/unit/evaluation/test_taskflow_adapter.py tests/unit/test_mine_trace_queries_script.py`，确认新入口和适配用例失败原因明确。
- [x] 使用已安装的 evaluation PyArrow 按批读取。按 `instance_id` 建立提示表与 Pro v1 索引，再从可用的运行中确定性选取。转换 Responses `output` 中的可见文本与 `function_call`，并把 `function_call_output` 归到对应调用。通过适配器保留提交 diff 和退出原因。只有可识别的真实最终表述参与 `trace_answer`，提交标记和 diff 不能充当最终回复。将参考补丁涉及的基线生产文件作为 issue 级标注的文件范围。
- [x] 运行 `pytest tests/unit/evaluation/test_taskflow_adapter.py tests/unit/test_mine_trace_queries_script.py tests/unit/evaluation/test_semantic_trace_pipeline.py`。验收适配后的 `TraceCase` 与阶段一使用的契约一致，TaskFlow 的导入或运行不影响 Open-SWE 路径。

真实分片补充覆盖了同一助手轮次的并行定向读取。监督层按 `call_id` 独立核对每次读取，
分段 prompt 明确要求选入对应返回。运行选择的编辑检测区分引用中的搜索模式与实际 shell 写入。
旧版源码缓存继续服务 Open-SWE，TaskFlow 使用独立的精确提交缓存并核对 HEAD 与工作区。

### 任务 5：运行首轮试验并保存审核证据

**文件** `evaluation/README.md`。实验使用未跟踪的 `outputs/taskflow_python/`，入口参数允许指定位置。

- [x] 固定已核查的数据版本。轨迹 `a5ec6ad8428715a689ee62cf7cef82334773c958`，提示 `5d13d3f8b2bb6d44e123c4ba4962104d7d10de66`，Pro v1 `2d52cb3df914a3fcf80c7f66738b3a88ae37fc50`。从 `single_prompt × terra` 的三个分片取 10–20 个不同的 Python issue，覆盖多个仓库与命令形式。
- [x] 用现有入口生成一批审阅记录。核对实际 prompt 仅使用共同前缀，记录有效输入、切片、补标与跳过数量，保留具体跳过原因。API 或仓库访问受阻时，先完成本地数据转换和 fixture 验证，并记录真实试验仍缺的输入。
- [x] 按 spec 人工审阅并绑定。用 `--review-input` 和 `--decisions` 写出正式 JSONL，打开现有 viewer 看样本。记录可复核的例子，至少包含一条 query 能通过多个已验证函数共同回答的 Python 样本。对于匹配不佳的 query，记录原因并保留在审阅产物。
- [x] 在 `codesearch` 执行 `ruff check .`、`ruff format --check .`、`pytest`，记录实际结果。如需验收真实运行，另外核查该批 JSONL 的数据版本、基线、证据归属及审核决定。


### 第二阶段验收

真实试验使用 `qwen3.7-plus`，从 47 个符合筛选条件的 Python issue 中按仓库轮转取 12 个。
3 个仓库各 4 条，全部通过源码基线核验。12 个通过结构校验的切片中，
4 个通过符号补标，生成 16 条有效候选。收窄并显式绑定后导出 2 个多函数样本。
逐条复算了审阅记录的共享前缀及实际生成 prompt，核对了源版本和符号基线。
现有 viewer 读取并返回两条正式样本。

产物位于 `outputs/taskflow_python/`，包括 `review.jsonl`、`decisions.jsonl`、
`queries.jsonl`、`review-notes.md`、`audit-summary.json`、`progress.jsonl` 和 `inputs.json`。

`ruff check .` 与 `ruff format --check .` 通过。全仓 pytest 1305 项通过、45 项按配置排除，
1 项 CodeGraph 进程超时测试失败，与第一阶段 HEAD 基线的已知失败一致。


### 调试入口调整

后续按用户要求集中使用 `scripts/mine_trace_queries.py` 顶部参数。
`SOURCE` 在两套独立的 Open-SWE 和 TaskFlow 参数间切换。
`RUN_MODE` 切换挖掘与审阅导出。上文的命令行参数记录首轮实现，
现行操作见 [evaluation 使用指南](../../../evaluation/README.md#生成语义-query)。


TaskFlow 原始 Parquet 关联现由 `scripts/prepare_taskflow_traces.py` 单独完成。
挖掘入口的 `TASKFLOW_INPUT` 指向关联后的 JSONL，记录保留仓库、基线提交和数据来源。
