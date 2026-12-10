# Codegen / Ultra-Codegen 候选集语义、过度过滤与 Target / 重放契约实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking. 本稿只规划；先审核，再实施；不自动提交或推送。

**Goal:** 落地 Stage A 优化：修正 `codegen` / `ultra-codegen` 脚本的候选集语义（明确 `boost`/`cohere` 不新增节点、多概念采用宽底盘）、消除过度过滤与非法 `file=` glob 写法、按“是否明确限定返回对象类型”收紧 `targets` 规则与保守 `file` 护栏，并将 `effective_targets` / `target_adjustments` 持久化且同步至 `evaluation/script_replay.py` 离线重放契约。

**Architecture:** 仅修改 `codesense/llm/codegen.py`、`codesense/llm/compiler.py`、`codesense/search.py` 与 `evaluation/script_replay.py` 四个文件及对应单测。**零改动 `codesense/ql/` 内核与索引格式**（保持 `tests/contract/test_ql_isolation.py` 全绿与 `FORMAT_VERSION` 不变）；不触碰 1205 benchmark 文件与 gold，保证后续三组消融实验归因干净。

**Tech Stack:** Python >=3.10（conda `codesearch`）、现有 `pydantic`、`pytest`、`ruff`；不引入新第三方依赖。

**Spec:** [Codegen / Ultra-Codegen 候选集语义、过度过滤与 Target / 重放契约优化设计](../specs/2026-12-05-codegen-prompt-target-and-replay-contract-design.md)。

---

## Global Constraints

- 运行命令前先激活 conda 环境 `codesearch`。API Key 仅从 `CODESENSE_API_KEY` 或未跟踪 `config.yml` 读取，不写入源码、测试或文档。
- 不改动 `codesense/ql/` 与 `codesense/indexing/`；所有既有 Prompt 契约测试（如 `test_codegen_prompt_protects_non_empty_anchor_from_empty_intersections`、`test_understanding_is_json_context_in_generate_and_repair`、`test_codegen_prompt_documents_contains_direction_and_container_kinds`）必须继续通过。
- 调用方显式传入的 `target` 始终最高优先级，护栏仅作用于 LLM 推断的 `understood.targets`。
- 严格 TDD：每项任务先写失败单测并确认按预期失败，再做最小实现直至绿灯。
- 完成后三项门禁全绿：`ruff check .`、`ruff format --check .`、`pytest`（含 `tests/contract/test_ql_isolation.py`）。
- 消融验证期间严格冻结 `outputs/taskflow_python/codesense-task-query-1204.jsonl` 与本地索引；分开报告 `primary`、`final` 与降级率，不承诺“宽底盘必然不低于 `lexical`”。
- 未获授权不提交或推送；完整实现并通过验证后再一次性更新 `CHANGELOG.md`。

## Review Focus

1. **候选集语义无歧义**：`OPERATOR_SPEC` 明确 `boost` 与 `cohere` 只调分不新增节点；多概念探索先用加权 `match({...})` 或 `|` 建宽底盘；精确符号若问调用方/实现类仍须经 `project` 投影。
2. **过滤纠偏精准**：不再诱导探索题默认写 `only(kind="callable")`；禁止把组件主题（如 statusbar）转成 `file="*statusbar*"`；明确多路径须传序列，glob 不支持 `|`。
3. **Target 护栏不误杀合法改写**：不以 `_query_target` 窄正则作白名单，也不按 `How/Where` 开头一刀切；护栏仅在模型推断含 `"file"` 且整条 query 连 `file`/`files`/`文件` 均未出现时剥离 `"file"`。
4. **在线与离线重放严格一致**：`understanding` 记录保留原始 `result` 并新增 `effective_targets`（含显式 `[]`）与 `target_adjustments`；`ultra-codegen` 脚本生成器收到校正后的 `targets` 副本；`evaluation/script_replay.py` 优先读 `effective_targets`，旧报告缺字段时回退 `result["targets"]`。

---

## 文件与职责

| 文件 | 操作与职责 | 对应消融分组 |
| --- | --- | :---: |
| `codesense/llm/codegen.py` | 补齐 `boost`/`cohere` 只调分不新增候选声明；更新宽底盘策略与两组虚构 `_EXAMPLE`；补充 `ultra-codegen` 多 unit 合并提示；改写 `kind=` 克制规则与 `file=` 两条约束。 | Exp A |
| `codesense/llm/compiler.py` | 按“是否明确限定返回对象类型”收紧 `PROMPT` 中 `Targets` 规则。 | Exp B |
| `codesense/search.py` | 新增 `_guard_inferred_target`；在 `planned` 与 `ultra-codegen` 持久化 `effective_targets` 与 `target_adjustments`；向 `ultra-codegen` 传校正后 `targets` 副本并追加 `notes`。 | Exp B |
| `evaluation/script_replay.py` | `finalize_replay` 优先读取 `understanding["effective_targets"]`（含显式 `[]`），旧报告缺字段时回退 `result["targets"]`（同步覆盖 `replay_evaluation` 与 `export_debug_scripts`）。 | Exp B |
| `tests/unit/llm/test_codegen_prompt.py` | 补齐 `cohere`/`boost`、宽底盘、`kind=` 与 `file=` 约束断言，保持既有断言全绿。 | Exp A |
| `tests/unit/llm/test_compiler.py` | 补齐 `PROMPT` 中关于返回对象类型限定、`file` 与 `callable` 约束断言。 | Exp B |
| `tests/unit/test_search.py` | 补齐 `_guard_inferred_target` 拦截/放行、显式 `target` 优先级、`effective_targets` 持久化与 `ultra-codegen` 校正副本传递单测。 | Exp B |
| `tests/unit/evaluation/test_script_replay.py` | 补齐 `finalize_replay` 与 `export_debug_scripts` 优先读 `effective_targets` 及旧报告回退单测。 | Exp B |

依赖顺序：Task 1（可与 Task 2–4 独立验证 Exp A）→ Task 2 → Task 3 → Task 4（共同组成 Exp B，合计组成 Exp C）。

---

## Phase 1：代码实现与单元测试（Stage A）

### Task 1: 修正 `codegen.py` 候选集语义、宽底盘范式与过滤约束（Exp A）

**Files:** Modify `codesense/llm/codegen.py`, `tests/unit/llm/test_codegen_prompt.py`。

**Interfaces / Contracts:**
- 保持 `OPERATOR_SPEC`、`PROMPT`、`REPAIR_PROMPT`、`ScriptGenerator` 公开导出与签名不变。
- 必须保留既有回归测试依赖的文本契约：
  - `"primary anchor"`、`"never intersect a non-empty fragment with an empty fragment"`、`"fall back to the primary anchor"`；
  - `"advisory"` 与 `"original query"`（在 `understanding` 注入段中，且不改变 ` ```json\n...\n``` ` 载荷解析）；
  - `"Return the top 20 candidate code elements"`、`"answer = top(candidates, 20)"`、`"match(terms"` 等。
- 新增 Prompt 契约内容：
  1. `_BASE_OPERATOR_SPEC` 中 `only` 的 `file=` 说明补充：多路径使用序列（如 `file=("pkg/a/*", "pkg/b/*")`），glob 仅支持 `*`/`?`、不支持 `|`；禁止把组件/功能主题自动转成 `file=` 路径过滤；
  2. `_BASE_OPERATOR_SPEC` 中 `cohere` 与 `Key semantics` 明确：`boost` 和 `cohere` 只调整已有候选得分，都不新增缺失节点，缺失候选需靠新的 `match`、`project` 或 `|` 获取；
  3. `Key semantics` 与 `Search strategy` 明确：多概念/机制探索查询先构建宽召回底盘（加权 `match({...})` 或并列核心概念 `|` 合并），再做 `boost`/`cohere`；禁止把最具区分度的领域专词降格到 `boost` 辅助分支；精确符号若问调用方/实现类仍须经 `project` 投影到结果端；
  4. `Search strategy` 第 2 条改写为默认不加 `only(kind=...)`；仅当查询明确限定返回类型时才过滤单类 `kind`；若仅为去除变量/常量噪声且答案可能含类，用 `only(candidates, kind=("callable", "type"))`，禁止默认 `only(candidates, kind="callable")`；
  5. `_EXAMPLE` 替换为设计文档 §3.1 的两组虚构范式（加权宽底盘 + 邻域 `boost`；并列组件 `|` 合并）；
  6. `_generation_prompt` 的 `understanding` 附加段补充：多个并列核心 unit 且无明确 `relations` 时，优先 `|` 合并为底盘，不随意降格核心 unit 到 `boost`。

- [x] **Step 1: 写失败测试。** 在 `tests/unit/llm/test_codegen_prompt.py` 新增：
  - `test_operator_spec_clarifies_boost_cohere_and_file_filter_contracts`：断言 `OPERATOR_SPEC` 明确 `boost` 与 `cohere` 不新增缺失节点、多路径 `file` 使用序列且不支持 `|`、不得将组件主题转为 `file` 路径过滤；
  - `test_codegen_prompt_teaches_broad_base_and_restrained_kind_filtering`：断言 `PROMPT` 与 `_EXAMPLE` 包含宽底盘加权 `match({...})` / `|` 合并示范，不再引导默认追加 `only(kind="callable")`，并说明去噪优先 `("callable", "type")`；
  - `test_ultra_codegen_prompt_advises_union_for_coequal_units`：传入 `understanding` 后，断言 prompt 提示多并列 unit 无 `relations` 时优先用 `|` 合并底盘，同时不破坏原有 JSON 提取断言。
- [x] **Step 2: 运行失败用例。** 运行 `pytest tests/unit/llm/test_codegen_prompt.py -q`，确认新增 3 条失败、既有断言全绿。
- [x] **Step 3: 最小实现。** 修改 `codesense/llm/codegen.py` 的 `_BASE_OPERATOR_SPEC`、`_EXAMPLE`、`PROMPT` 与 `_generation_prompt`。
- [x] **Step 4: 验证。** 运行 `pytest tests/unit/llm/test_codegen_prompt.py tests/unit/llm/test_python_context.py -q`，确认全部通过。

---

### Task 2: 收紧 `compiler.py` 的 `targets` 规则（Exp B-1）

**Files:** Modify `codesense/llm/compiler.py`, `tests/unit/llm/test_compiler.py`。

**Interfaces / Contracts:**
- 保持 `PROMPT`、`REPAIR_PROMPT`、`QueryUnderstanding` 签名与 schema 不变。
- 更新 `PROMPT` 中 `Targets` 段落，清晰表达三条原则（不按 `How`/`Where` 开头一刀切）：
  1. 仅当查询明确限定返回的代码对象类型时才输出非空 `targets`，否则输出 `[]`；
  2. 不能仅因行为看起来由函数/方法实现就设置 `["function", "method"]`；
  3. 仅当查询明确要求返回文件对象本身时才设置 `["file"]`；询问某机制/定义在何处实现、位于哪个模块或跨哪些组件消费，应保持 `[]`。

- [x] **Step 1: 写失败测试。** 在 `tests/unit/llm/test_compiler.py` 新增 `test_prompt_restricts_file_and_callable_targets_to_explicit_object_requests`：断言 `PROMPT` 明确“仅显式要求返回文件本身时才用 `file`”、“不因行为看似函数实现就设 `function`/`method`”、以及“询问定义位置或模块归属时保持 `[]`”。
- [x] **Step 2: 运行失败用例。** `pytest tests/unit/llm/test_compiler.py -k restricts_file -q`，确认失败。
- [x] **Step 3: 最小实现。** 修改 `codesense/llm/compiler.py::PROMPT` 的 `Targets` 段落（保持其余规则与既有测试断言不变）。
- [x] **Step 4: 验证。** `pytest tests/unit/llm/test_compiler.py -q`，确认全绿。

---

### Task 3: 在 `search.py` 增加保守 `file` Target 护栏并持久化 `effective_targets`（Exp B-2）

**Files:** Modify `codesense/search.py`, `tests/unit/test_search.py`。

**Interfaces:**
- `_FILE_MENTION = re.compile(r"\bfiles?\b|文件", re.IGNORECASE)`
- `_guard_inferred_target(query: str, inferred: tuple[str, ...]) -> tuple[tuple[str, ...], tuple[str, ...]]`：
  - 若 `"file" in inferred` 且 `_FILE_MENTION.search(query) is None`：
    - 返回 `(tuple(k for k in inferred if k != "file"), ("dropped ungrounded file target (query does not mention files)",))`；
  - 否则返回 `(inferred, ())`。
- `understanding_record` 扩展字段（当 `status == "completed"` 时始终写入，原始 `result` 保持不变）：
  - `"effective_targets": list(effective_targets)`（显式空列表 `[]` 也必须写入，以区别于缺失该字段的旧报告）；
  - `"target_adjustments": list(adjustments)`（未调整时为 `[]`；被调用方显式 `target` 覆盖时记录 `"overridden by caller explicit target"`）。
- `ultra-codegen` 路径（`search()` 第 450–466 行）：
  - 调用方显式传 `target` 时，`effective_targets = requested_target`；否则对 `normalise_target(understood.targets)` 调用 `_guard_inferred_target`；
  - 将 `effective_targets` 与 `target_adjustments` 写入 `understanding_record`，并把 `target_adjustments` 追加进 `preparation_notes`；
  - 若 `effective_targets` 与原始 `normalise_target(understood.targets)` 不同，构造校正副本 `understood_for_codegen = understood.model_copy(update={"targets": [TargetKind(t) for t in effective_targets]})` 传给 `_codegen`，避免脚本跟着生成 `only(kind="file")`，而 `understanding_record["result"]` 仍完整保留原始模型输出。
- `planned` 路径（`_planned()` 第 1306–1308 行）：
  - 同理：调用方显式传 `target` 时保持 `target`，否则对 `normalise_target(understood.targets)` 调用 `_guard_inferred_target`；
  - 将 `effective_targets` 与 `target_adjustments` 写入 `understanding_record`（含 `_PlannedFailure` 降级路径），并把调整说明追加到路线 `notes`。

- [x] **Step 1: 写失败测试。** 在 `tests/unit/test_search.py` 新增 4 个聚焦单测：
  - `test_ultra_codegen_drops_ungrounded_file_target_and_records_effective_targets`：query 为 `"Where are Solr helpers defined for indexing?"`（不含 `file`），模拟 `QueryUnderstanding` 返回 `targets=["file"]`，断言：
    - `result.understanding["result"]["targets"] == ["file"]`（原始保留）；
    - `result.understanding["effective_targets"] == []` 且 `result.understanding["target_adjustments"]` 非空；
    - 传给 `ScriptGenerator.generate` 的 `understanding.targets == []`；
    - 最终命中不为纯 `file` 节点且 `result.notes` 记录校正说明。
  - `test_planned_drops_ungrounded_file_target_and_preserves_audit_fields`：同上场景走 `route="planned"`，断言 `effective_targets == []`、`target_adjustments` 非空、不强行投影成 `file` 节点；在降级路径下仍保留 `effective_targets` 与 `target_adjustments`。
  - `test_guard_keeps_natural_language_file_target_when_query_mentions_file`：query 为 `"Show every Python file that loads settings"`（不命中 `_query_target` 窄正则，但含 `file`），模型返回 `targets=["file"]`，断言护栏放行，`effective_targets == ["file"]`、`target_adjustments == []`。
  - `test_explicit_caller_target_overrides_model_and_guard`：query 不含 `file`，但调用方显式传 `target=("file",)`，断言仍返回 `file` 节点且 `effective_targets == ["file"]`。
- [x] **Step 2: 运行失败用例。** `pytest tests/unit/test_search.py -k "ungrounded_file_target or natural_language_file_target or explicit_caller_target" -q`，确认失败。
- [x] **Step 3: 最小实现。** 修改 `codesense/search.py` 实现 `_guard_inferred_target`，并在 `ultra-codegen` 与 `planned` 两条路线接入审计字段与校正副本传递。
- [x] **Step 4: 验证。** `pytest tests/unit/test_search.py tests/unit/test_evaluation_script.py -q`，确认全绿。

---

### Task 4: 同步 `evaluation/script_replay.py` 离线重放契约与全量门禁（Exp B-3）

**Files:** Modify `evaluation/script_replay.py`, `tests/unit/evaluation/test_script_replay.py`。

**Interfaces:**
- `evaluation/script_replay.py::finalize_replay`（第 135–143 行）：
  - 对 `route == "ultra-codegen"` 且 `isinstance(understanding, Mapping)`：
    - 若 `isinstance(understanding.get("effective_targets"), list)`：使用 `normalise_target(understanding["effective_targets"])`（显式 `[]` 得到 `()`，与在线完全等价）；
    - 否则回退读取 `understanding["result"]["targets"]`（兼容 1204/1205 等历史旧报告）。
  - 对 `replay_evaluation` 与 `export_debug_scripts` 均自动生效（两者共用 `finalize_replay`）。

- [x] **Step 1: 写失败测试。** 在 `tests/unit/evaluation/test_script_replay.py` 新增：
  - `test_finalize_replay_prefers_effective_targets_over_raw_result_targets`：构造 `understanding={"status": "completed", "result": {"targets": ["file"]}, "effective_targets": [], "target_adjustments": ["dropped ungrounded file target"]}`，断言 `finalize_replay(..., route="ultra-codegen")` 返回非 `file` 声明节点而非投影成 `file`；并验证 `export_debug_scripts` 生成的 `ultra_codegen_replay.py` 独立执行时同样遵守 `effective_targets=[]`；
  - `test_finalize_replay_falls_back_to_raw_targets_for_legacy_reports`：构造不含 `effective_targets`、仅含 `result={"targets": ["file"]}` 的旧报告结构，断言仍按 `("file",)` 投影，保持历史向后兼容。
- [x] **Step 2: 运行失败用例。** `pytest tests/unit/evaluation/test_script_replay.py -k "effective_targets or legacy_reports" -q`，确认第一条失败。
- [ ] **Step 3: 最小实现。** 修改 `evaluation/script_replay.py::finalize_replay` 的 `hint` 提取逻辑。
- [ ] **Step 4: 全量门禁验证。** 激活 `codesearch` 后依次执行：
  - `pytest tests/contract/test_ql_isolation.py`
  - `ruff check .`
  - `ruff format --check .`
  - `pytest`
  确认全部通过、零新增回归。

---

## Phase 2：冻结数据集消融验收（手工触发，不进入自动化单测）

完成 Task 1–4 且全量门禁通过后，**严格冻结** `outputs/taskflow_python/codesense-task-query-1204.jsonl` 与当前本地索引，按以下三组运行 `scripts/evaluation.py`（每组写入独立 JSON，不覆盖 `codesense-evaluation-1205.json`）：

1. **Exp A（仅 Prompt — Task 1）**：
   - 重点核查 Case 2 / 3 / 14 候选缺失是否改善，Case 7 是否恢复 `DistributionInfo`（Class Recall），Case 9 是否不再写 `file="a/*|b/*"`，Case 15 是否不再写 `only(file="*statusbar*")`；
   - 记录 `codegen` 与 `ultra-codegen` 的 `primary`、`final` 与降级率。
2. **Exp B（仅 Target + 重放契约 — Task 2–4）**：
   - 重点核查 Case 0 / 13 的 `planned` 与 `ultra-codegen` 是否消除误判 `targets=["file"]`、Case 3 是否消除误判 `callable`；
   - 运行 `python scripts/replay_script.py --eval-json <Exp B JSON> --batch`，验证离线重放与在线报告各项指标零偏差。
3. **Exp C（两者结合 — Task 1–4 全开）**：
   - 与 `codesense-evaluation-1205.json` 横向对比四路线 `primary`、`final`、降级率与耗时；
   - 基于 Exp C 报告使用 `evaluation/script_replay.py` 筛选剩余“目标已在候选池中但跌出 Top 20”的案例（如 Case 12），作为 **Stage B（排序优化）** 的输入基线。

## 本轮实施状态（2026-12-05）

- Task 1–4 业务实现与相关 298 个测试通过，ruff/format/QL isolation 通过；CHANGELOG 已记录。
- 最后一项全量门禁未勾选：1826 passed、3 failed、118 deselected。3 项均在本轮修改前源码副本复现，涉及 viewer、CodeGraph 入口与 query mining 手动路径默认值；保留现有运行参数。CodeGraph 超时测试在初次/基线失败、最终复查通过。
- 审查修正规则：英文 file/files 用 ASCII 单词边界，兼容中英混写；校正副本将 annotation_type 映回 schema 的 annotation。
- Phase 2 消融按计划留待手工触发，未调用真实模型、未改 benchmark/索引、未提交或推送。
