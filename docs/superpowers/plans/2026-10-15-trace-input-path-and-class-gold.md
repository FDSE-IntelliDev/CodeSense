# Trace 输入路径回退与 Class Gold Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让无文件路径的搜索输出安全回退到唯一输入文件，并为 trace benchmark 生成、清洗和评测经过严格证据确认的 Java class 答案。

**Architecture:** 搜索调用与结果仍由 `trace_search` 绑定；只在输出没有路径且确有命中时解析该调用的输入文件。扩展现有 `FunctionGrounder` 的同一次 Java AST 扫描以识别 class 声明，按现有 pending-function 生命周期确认 class；`CodeLocation`、清洗、任务合并及评测逐层传递 `classes`，不改变 `Project.search`。

**Tech Stack:** Python 3.11、tree-sitter Java scanner、pytest、ruff；运行前激活 conda `codesearch`。

**Spec:** `docs/superpowers/specs/2026-10-15-trace-input-path-and-class-gold-design.md`

## Global Constraints

- 仅改当前 `evaluation/` 与相关测试、展示；不改 LLM 分片、query prompt、CodeSense 检索算法和每 route 一次搜索的耗时口径。
- 工具输出路径优先；输入回退只接受唯一、具体、生产 `.java` 文件及非空有效命中，不执行 trace 命令、不猜测多个文件或模式字符串。
- `classes` 只包含 Java `class` 声明；精确读取覆盖声明行、同任务更晚独立使用、最新 producer 归属、base-commit AST 验证缺一不可；最终 `finish` 不确认 class。
- `CodeLocation(file, functions)`、旧 JSONL 和原文件/函数指标保持兼容；待确认 class 不写入 JSONL，`candidate_answers` 不进入主 gold。
- 保留 `dev` 当前其他未提交改动；每次提交仅暂存本任务文件。提交前运行 `ruff check .`、`ruff format --check .`、`pytest`。

## Review Focus

- 搜索模式字符串本身含 `.java`，但不是真实文件实参：任务 1 的歧义输入测试应拒绝回退。
- 输出仅有状态文本或工具错误，但输入有唯一文件：任务 1 的无命中测试应返回空候选。
- 一个文件中两个同名嵌套 class：任务 2 的 AST 测试应拒绝该简单类名。
- 类声明只在任务外读取或后续搜索更新了 producer：任务 3 的边界测试应保持文件级答案。
- 旧 JSONL 没有 `classes`/`class_exist`，或命中的是同名 method：任务 4、5 的兼容与类型测试应保持旧评分并拒绝伪 class 命中。

---

### Task 1: 通用搜索输入文件回退

**Files:** Modify `evaluation/trace_search.py` (`parse_episode_candidates` 及相邻解析 helper)；Test `tests/unit/evaluation/test_trace_search.py`。

**Interfaces:** 保持 `parse_episode_candidates(episode: SearchEpisode, repo: str) -> tuple[CandidateLocation, ...]`；新增私有 `_input_java_files(call: ToolCall) -> tuple[str, ...]`，仅返回规范化、去重后的具体生产 Java 文件，供同一次调用回退使用。

- [ ] **Step 1: 写失败测试。** `test_parse_candidates_prefers_output_paths` 断言输出 `src/main/java/Other.java` 时不加入输入 `Dfp.java`；参数化 `test_parse_candidates_falls_back_to_unique_input_file` 覆盖结构化 `path`/`file_path` 和 shell 搜索调用，断言 `105:public class Dfp ...` 得到唯一 `Dfp.java`、`line == 105` 且保留 `raw_result`。
- [ ] **Step 2: 补失败边界测试。** `test_parse_candidates_rejects_ambiguous_or_non_hit_fallback` 覆盖两个文件、目录、glob、测试文件、搜索模式字符串含 `.java`、空输出、`no matches`、工具错误；断言候选为空。现有 tool-call ID 绑定测试保持原样。
- [ ] **Step 3: 运行目标测试，确认因缺少回退而失败。** `pytest tests/unit/evaluation/test_trace_search.py -q`；新增正例应 FAIL。
- [ ] **Step 4: 实现最小回退。** 先走原有输出解析；无可用输出路径时，检查非状态/错误的命中行，再用 `_action_mapping`/`shlex` 只解析输入中的路径实参，复用 `_normalize_java_path`、`_is_production_java`，唯一时将结果行的行号和文本附到该文件；禁止按命令名写单独回退分支。
- [ ] **Step 5: 验证并提交。** `pytest tests/unit/evaluation/test_trace_search.py -q`；PASS 后仅暂存本任务文件，提交 `feat: recover unique trace search input path`。

### Task 2: 答案模型与复用 AST 的类定位

**Files:** Modify `evaluation/models.py`, `evaluation/function_grounding.py`；Test `tests/unit/evaluation/test_models.py`, `tests/unit/evaluation/test_function_grounding.py`。

**Interfaces:** 在 `CodeLocation` 和 `UsageEvidence` 末尾追加 `classes: tuple[str, ...] = ()`，保持所有旧位置参数；`to_dict()` 输出 `classes`。`FunctionGrounder.classes_in_range(file: str, start_line: int, end_line: int) -> tuple[str, ...]` 仅在范围覆盖 class 声明行时返回名字；`existing_classes(file: str, classes: Iterable[str]) -> tuple[str, ...]` 只返回该文件中唯一的 class 简单名。函数和类共用每文件一次扫描缓存。

- [ ] **Step 1: 写失败测试。** 断言旧 `CodeLocation(file, ())`/`UsageEvidence(file, (), index, kind)` 仍可构造且序列化含 `"classes": []`；真实确认值按提供顺序序列化。
- [ ] **Step 2: 写 AST 失败测试。** 对含外层 class、嵌套 class、method、interface/enum/record 的 Java 源码，断言声明行可取 class，方法内部行不取外层 class，非 class 类型不取；同名嵌套 class 不被 `existing_classes` 确认；重复查类和函数只扫描一次。
- [ ] **Step 3: 运行目标测试，确认失败。** `pytest tests/unit/evaluation/test_models.py tests/unit/evaluation/test_function_grounding.py -q`。
- [ ] **Step 4: 扩展模型和 AST 缓存。** 复用 `JavaDeclarationScanner.scan()` 结果缓存 class 与 callable span；不可读/不可解析或仓库外路径返回空，不改变现有函数定位语义。
- [ ] **Step 5: 验证并提交。** 重跑上述测试；PASS 后仅提交本任务文件，提交 `feat: represent and locate Java class answers`。

### Task 3: 严格 class 证据门禁和任务级合并

**Files:** Modify `evaluation/trace_search.py`, `evaluation/task_supervision.py`；Test `tests/unit/evaluation/test_trace_search.py`, `tests/unit/evaluation/test_task_supervision.py`。

**Interfaces:** 在 `trace_search` 内增加 `PendingClass(file, class_name, producer_position, read_event_index)`；`supervise_search_episodes(...)` 仍返回 `SupervisionBatch`，但已确认类进入 `UsageEvidence.classes` 与 `CodeLocation.classes`。`supervise_search_task(...)` 按文件分别去重合并 functions/classes，签名不变。

- [ ] **Step 1: 写失败正例。** 搜索输出 `105:public class Dfp ...`、输入唯一 `Dfp.java`、之后 `view_range [100,115]`、更晚在同任务明确使用该类或文件时，断言 `answer` 为 `CodeLocation(".../Dfp.java", (), ("Dfp",))`；候选与多个搜索 episode 合并后保留类名。
- [ ] **Step 2: 写失败反例。** 只有一次 view、只读方法内部行、仅 tool 输出提类名、`finish` 提类名、跨任务/片段外确认、后续 producer 覆盖、base revision 不含类、无 AST 时，均断言不出现 class gold；原有文件 gold/候选规则不变。
- [ ] **Step 3: 运行目标测试，确认失败。** `pytest tests/unit/evaluation/test_trace_search.py tests/unit/evaluation/test_task_supervision.py -q`。
- [ ] **Step 4: 实现 pending-class 生命周期。** 在已有精确读取和 `_latest_producer` 流程中建候选；更晚同任务、明确提到完整文件路径或唯一归属类名的独立 action 才确认，并用 `existing_classes` 验证；不复用最终回答确认分支。组装 episode/task 答案时分别去重 classes/functions，未确认类不序列化。
- [ ] **Step 5: 验证并提交。** 重跑上述测试；PASS 后仅提交本任务文件，提交 `feat: confirm class gold from independent trace use`。

### Task 4: base-commit 清洗与 query viewer

**Files:** Modify `evaluation/answer_cleaning.py`, `evaluation/query_viewer.py`；Test `tests/unit/evaluation/test_answer_cleaning.py`, `tests/unit/evaluation/test_query_viewer.py`。

**Interfaces:** `clean_record(record, repo_root)` 对三个答案字段中的现有 `classes` 添加 `class_exist: dict[str, bool]`；缺 `classes` 时按空集合处理，不改变原始答案。query viewer 在每个文件下显示已输出的 `classes`、`functions`。

- [ ] **Step 1: 写失败测试。** 真实/缺失 class、interface 冒名、文件缺失、scanner 失败分别得到正确 `class_exist`；三个答案字段均清洗；旧 JSONL 缺 `classes` 仍可读；viewer 页面生成逻辑显示 class 标签且不显示待确认类。
- [ ] **Step 2: 运行目标测试，确认失败。** `pytest tests/unit/evaluation/test_answer_cleaning.py tests/unit/evaluation/test_query_viewer.py -q`。
- [ ] **Step 3: 实现清洗和展示。** 清洗时与现有函数声明共用一次 scanner 结果，按 `kind == "class"` 检查；viewer 仅使用 JSONL 中已确认的 `classes`，保持 DOM 安全渲染方式。
- [ ] **Step 4: 验证并提交。** 重跑上述测试；PASS 后仅提交本任务文件，提交 `feat: clean and display class-level answers`。

### Task 5: class 评分、实时展示及全量验收

**Files:** Modify `scripts/evaluation.py`, `evaluation/live_results.py`；Test `tests/unit/test_evaluation_script.py`, `tests/unit/evaluation/test_live_results.py`。

**Interfaces:** `_scoreable_locations` 按 `class_exist` 排除不可评分类；`_location_metrics` 新增 `gold_classes`、`matched_classes`（记录形如 `{"file": file, "class": name}`）、`class_precision`、`class_recall`、`class_f1`，class 键为 `(file, name)` 且 hit 必须 `kind == "class"`。`_score`、`_trace_coverage`、`_summarize` 延续现有主答案、trace bonus、route 汇总结构，增量传递 class 指标；无 class gold 时三项比率为 `None`。

- [ ] **Step 1: 写失败评分测试。** class hit 命中 `(file, name)`，同名 method hit 不命中；`class_exist=False` 排除、重复类去重、无 class gold 为 `None`；候选 class 不进主 gold；旧 JSONL 的文件/函数分数与次数不变。
- [ ] **Step 2: 写失败汇总/展示测试。** `query_plus_trace_answer` 与 route 宏平均传递 class precision/recall/F1，trace coverage 传递 class recall；实时 viewer 逐文件展示 class gold、class diff 和指标；每 route 仍仅发生一次 `Project.search`。
- [ ] **Step 3: 运行目标测试，确认失败。** `pytest tests/unit/test_evaluation_script.py tests/unit/evaluation/test_live_results.py -q`。
- [ ] **Step 4: 实现指标和 viewer 增量。** 保持原文件/函数分母和 route fidelity、wall elapsed 不变；仅为存在 class gold 的记录计算 class 精度/召回及 F1，其余保留 `None`。
- [ ] **Step 5: 运行目标测试及全量门禁。** 激活 `codesearch` 后执行 `ruff check .`、`ruff format --check .`、`pytest`；记录各命令结果，若遇到已有未提交改动导致的失败，分清本任务与外部失败。
- [ ] **Step 6: 提交和复核范围。** 只暂存本任务文件，提交 `feat: score and render class gold`；用 `git show --stat` 与 `git status --short` 确认未覆盖其他工作区改动。
