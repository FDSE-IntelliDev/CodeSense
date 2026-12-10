# Codegen / Ultra-Codegen 算子、词项解析与 Prompt 优化实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. 本稿只规划；先审核，再实施；不自动提交或推送。

**Goal:** 先补齐 `planned` 理解结果持久化与零 LLM 脚本重放 / IDE 断点调试工具（Phase 0），再分阶段落地高收益的 QL 算子简化、语言/kind 契约修正、复合词解析、软加权/图连贯算子与运行期轻量修复，稳定提升现有 Java/Python benchmark 上 `codegen` 与 `ultra-codegen` 的成功率、召回与 MRR。

**Architecture:** 严格保持单向分层：`codesense/ql/` 仅依赖标准库（`tests/contract/test_ql_isolation.py` 强制），业务逻辑进 `codesense/`，评测与重放内核进 `evaluation/`，薄入口放 `scripts/`。不改变 `Index FORMAT_VERSION`（可选 `IndexField.PATH` 独立消融，未验证前不默认启用）。多语言扩展与单仓混编兼容留档在 [TODO.md](../../TODO.md#L48-L58)，本计划专注当前 benchmark 收益。

**Tech Stack:** Python >=3.10（conda `codesearch`）、标准库 QL、现有 `pytest` / `ruff`、`evaluation` 评测与打分组件；不引入新第三方依赖。

**Spec:** [Codegen / Ultra-Codegen 算子、词项解析与 Prompt 优化设计](../specs/2026-12-04-codegen-ql-optimization-design.md)。

## Global Constraints

- 运行命令前先激活 conda 环境 `codesearch`。API Key 仅从环境变量 `CODESENSE_API_KEY` 或未跟踪的 `config.yml` 读取，不写入源码、测试、文档或日志。
- `codesense/ql/` 禁止导入 `codesense.text`、`codesense.indexing`、`codesense.llm` 或第三方库，每次涉及 `ql/` 改动必须通过 `pytest tests/contract/test_ql_isolation.py`。
- 参数遵循命令行 → 构造函数注入；新阈值（如子词封顶、归一化开关、boost 上限）通过 `EvalContext` / 函数参数显式传入，不写死进配置文件。
- 保持向后兼容：既有 `eval_unit` / `QueryUnit` / `LexicalSatisfier` / `Term`、显式传 `ctx`、以及 `planned` 路线生成的脚本必须继续正常运行。
- 严格 TDD：每项任务先写失败测试并观察预期失败，再最小实现至绿灯。
- 每个阶段结束运行门禁：`ruff check .`、`ruff format --check .`、`pytest`。
- 评测验收始终分开报告 **`primary` 指标、最终（含 backfill）指标、降级率、静态/运行期报错率与耗时**，不得把 `lexical backfill` 的救援收益算作脚本优化收益。
- 未获授权不提交或推送；只在完整实现阶段功能后一次性更新 `CHANGELOG.md`。

## Review Focus

1. **Phase 0 完整契约重放**：生成的 `codegen_replay.py` / `ultra_codegen_replay.py` 不使用 `exec(string)`、可直接 IDE 打断点、零 LLM 调用，且完整还原 `understanding.targets`、`_enforce_target`、`_rank`、`_backfill_codegen` 与降级标识；`planned` 成功与降级均保存 `understanding`。
2. **P0-1 / P0-2 防回归**：`_namespace` 默认绑定 `ctx` 同时兼容显式位置/关键字 `ctx`；`match` 自动命名防碰撞；`only(kind="function")` 保持精确匹配不破坏旧契约，同时提供 `callable`/`type` 别名并按全局契约白名单校验字面量 `kind`。
3. **P0-3 `TermResolver` 防重复计分**：同原始 `Term` 下 `exact`/`normalized`/`expansion` 命中过的 `(symbol_id, field)` 不再叠加 `subtoken`，多子词合并贡献有封顶且受 `icf_floor` 约束；机制 A 与 B 可独立开关消融并回归全路线。
4. **P1-1 `boost` 计分通道隔离**：写入 `boost:<label>` / `boost:#k` 独立通道，避免被 `Evidence.scores` 的同名 `combined` 覆盖；增量归一化且封顶；`cohere` 与原 `_cohere` 数值严格等价。
5. **P2-1 / P2-2 诚实边界**：`ScriptError.kind == "budget"` 准确排除死循环；运行期诊断只承诺已执行的算子轨迹，不侵入 `Frag.__and__`；Python 能力清单保留 `overrides` 边。

---

## 文件与职责

| 文件 | 操作与职责 |
| --- | --- |
| `codesense/search.py` | 透传 `planned` 的 `understanding_record`；`_namespace` 默认绑定 `ctx` 与新算子；复用公开 `cohere`；运行期算子轨迹采集与 `judge=False` 轻量 Repair。 |
| `evaluation/script_replay.py` | 新增重放内核：`load_replay_context`、`finalize_replay`、`export_debug_scripts`、`replay_evaluation`（零 LLM、完整搜索契约与索引指纹）。 |
| `scripts/replay_script.py` | 新增薄入口脚本：指定 `eval_json` 与 `query_id` 生成 `codegen_replay.py` / `ultra_codegen_replay.py` 或触发批量重放；不含业务逻辑。 |
| `codesense/ql/unit.py`、`codesense/ql/satisfiers/lexical.py` | 构造器 `__post_init__` 兼容单元素与 `list`/`tuple` 归一化。 |
| `codesense/ql/operators/unit.py` | 新增扁平语法糖算子 `match`（底层复用 `eval_unit` 与 `only`，自动生成防碰撞 `unit` 名）。 |
| `codesense/ql/operators/select.py` | 新增 `boost`、`cohere`；`only`/`project` 支持 `callable`/`type` 语义别名；增强 `only(file=...)` 支持 glob / 目录前缀 / 路径片段。 |
| `codesense/ql/operators/project.py`、`codesense/ql/operators/__init__.py` | 同步 `kind` 别名与公开算子导出。 |
| `codesense/ql/script.py` | 注册新算子到 `OPERATOR_NAMES`；`ScriptError` 增加 `kind`；`validate_script` 增加字面量 `kind` 全局契约白名单校验。 |
| `codesense/ql/term_resolution.py`、`codesense/ql/context.py`、`codesense/ql/satisfiers/base.py` | 纯标准库复合词切分与下划线规范化（带独立开关、同源去重与子词封顶）。 |
| `codesense/llm/languages.py`、`codesense/llm/codegen.py`、`codesense/llm/compiler.py` | 拆分 `language_context(mode=...)`；补齐构造器签名；按能力裁剪 `OPERATOR_SPEC`（保留 Python `overrides`）；补充 `boost` vs `|` 范式与 `targets` 保守边界。 |
| `tests/unit/evaluation/test_script_replay.py` 等对应单测 | 覆盖全部新增接口、契约与回归；`tests/contract/test_ql_isolation.py` 锁定标准库边界。 |

依赖顺序：Task 1 → Task 2（完成 Phase 0 基准与调试工具）→ Task 3 → Task 4（完成 Phase 1 可靠性修正）→ Task 5 → Task 6 → Task 7（完成 Phase 2 召回与排序提升）→ Task 8（完成 Phase 3 运行期修复与 Prompt 精简）。

---

## Phase 0：前置基础设施（可观测性与零 LLM 重放/调试）

### Task 1: `planned` 路线持久化 `QueryUnderstanding` 结果

**Files:** Modify `codesense/search.py`, `tests/unit/test_search.py`, `tests/unit/test_evaluation_script.py`。

**Interfaces:**
- `_PlannedFailure(target: tuple[str, ...] | None, cause: Exception, understanding: dict[str, object] | None = None)`。
- `_planned(...)` 返回 `(frag, script, notes, route_target, understanding_record)` 或通过统一字段把 `understanding_record` 交回 `search()`，最终挂在 `SearchResult.understanding` 上（结构与 `ultra-codegen` 完全一致：`status`、`elapsed`、`result`、`error`）。

- [x] **Step 1: 写失败测试。** 在 `tests/unit/test_search.py` 增加 `test_planned_persists_understanding_on_success_and_degradation`：
  - 成功路径：`search(..., route="planned")` 返回的 `SearchResult.understanding` 非空，含 `status="completed"`、`result["units"]`、`result["targets"]`；
  - 理解后编译/执行失败降级路径：`_planned` 抛出异常回退 `lexical` 后，`SearchResult.route == "lexical"` 但 `SearchResult.understanding` 仍保留理解阶段记录；
  - 理解本身失败路径：`understanding["status"] == "failed"` 且 `error` 非空。
  - 在 `tests/unit/test_evaluation_script.py` 补断言：评估 `planned` 路线时，`route_result["understanding"]` 自动写入评测结果字典（复用现有 `scripts/evaluation.py:500-502`）。
- [x] **Step 2: 运行失败用例。** `pytest tests/unit/test_search.py tests/unit/test_evaluation_script.py -k understanding -q`，确认新增用例因 `result.understanding is None` 失败。
- [x] **Step 3: 最小实现。** 修改 `codesense/search.py`：
  - 在 `_planned` 中保留 `understood, understanding_record = _understand_query(...)`（不再丢弃到 `_`），在理解失败与后续异常处通过 `_PlannedFailure(..., understanding=understanding_record)` 带出；
  - 在 `search()` 中将 `planned` 的 `understanding_record` 写入 `SearchResult(..., understanding=understanding_record)`，不影响 `ultra-codegen` / `codegen` / `lexical` 原有行为。
- [x] **Step 4: 验证。** 重跑 `pytest tests/unit/test_search.py tests/unit/test_evaluation_script.py -q`，确认全部通过。

---

### Task 2: 重放内核 `evaluation/script_replay.py` 与 IDE 调试入口 `scripts/replay_script.py`

**Files:** Create `evaluation/script_replay.py`, `scripts/replay_script.py`, `tests/unit/evaluation/test_script_replay.py`。

**Interfaces:**
- `ReplayTarget`（frozen dataclass）：`query_id, repo, base_commit, query, route, actual_route, route_fidelity, script, understanding, answer, trace_answers, candidate_answers, original_metrics, notes`。
- `load_replay_context(repo: str, base_commit: str, *, indexes_dir: Path, projects_dir: Path | None = None) -> tuple[Project, EvalContext, dict[str, object]]`：只从本地缓存加载索引并提取指纹元数据（`commit`、`format_version`、`parser_versions`、`source_scope.policy_version`），不联网、不触发 LLM。
- `finalize_replay(answer: Frag, ctx: EvalContext, *, query: str, route: str, understanding: Mapping[str, object] | None, limit: int, answer_gold: Sequence[Mapping[str, object]], trace_answers: Sequence[Mapping[str, object]] = (), candidate_answers: Sequence[Mapping[str, object]] = (), cutoffs: Sequence[int] = (1, 5, 10, 20), include_test_files: bool = False) -> dict[str, object]`：复用 `codesense.search` 的 `_enforce_target`、`normalise_target`、`_rank`、`_backfill_codegen` 与 `evaluation.retrieval_metrics._score`，分开返回 `primary` 与 `final` 命中及指标。
- `export_debug_scripts(eval_json: Path, query_id: str, *, out_dir: Path, indexes_dir: Path) -> dict[str, Path]`：为指定 `query_id` 生成 `<out_dir>/codegen_replay.py` 与 `<out_dir>/ultra_codegen_replay.py`。
- `replay_evaluation(eval_json: Path, *, indexes_dir: Path, routes: Sequence[str] = ("codegen", "ultra-codegen")) -> dict[str, object]`：批量重放 `codegen` / `ultra-codegen` 脚本（拒绝 `planned` 等非受限脚本；对原报告中已降级或执行失败的脚本如实保留降级身份与诊断；汇总 `primary`、最终指标、降级率及索引元数据）。

- [x] **Step 1: 写失败测试。** 在 `tests/unit/evaluation/test_script_replay.py` 中构造本地微型索引 + 临时评测 JSON（覆盖正常 `codegen`、带 `understanding.targets` 硬过滤的 `ultra-codegen`、原报告已降级 `lexical` 的失败 `script`），添加用例：
  - `test_export_debug_scripts_generates_two_standalone_runnable_files`：断言生成 `codegen_replay.py` 与 `ultra_codegen_replay.py`；断言源码直接包含原始脚本语句而非 `exec(`；用 `subprocess.run([sys.executable, ...])` 在断网/无 API Key 下直接执行生成的两个文件均返回 `0` 并输出 `primary` 与 `final` 指标；
  - `test_export_marks_degraded_script_explicitly`：原报告 `actual_route == "lexical"` 时，导出文件头部显式标注该脚本为历史失败产物；
  - `test_replay_evaluation_preserves_full_search_contract_without_llm`：monkeypatch 禁止所有 LLM 请求，验证批量重放还原 `understanding.targets`、`_enforce_target`、`_backfill_codegen`、`primary` vs `final` 分开统计以及索引指纹元数据，且拒绝重放 `planned`。
- [x] **Step 2: 运行失败测试。** `pytest tests/unit/evaluation/test_script_replay.py -q`，确认因模块不存在失败。
- [x] **Step 3: 实现 `evaluation/script_replay.py` 与 `scripts/replay_script.py`。**
  - `export_debug_scripts` 生成的 `.py` 文件严格分为 3 段：顶部准备区（头注释元信息 + `load_replay_context` + 算子局部变量绑定）、中间正文区（原样嵌入脚本代码，支持 IDE 逐行打断点）、底部收尾区（调用 `finalize_replay` 打印 `primary`/`final` 命中、指标与原报告对比）；
  - `scripts/replay_script.py` 不写业务逻辑：顶部提供便捷的默认参数位（`DEFAULT_EVAL_JSON`、`DEFAULT_QUERY_ID`、`DEFAULT_OUT_DIR`）同时支持 `--eval-json`、`--query-id`、`--out-dir`、`--indexes-dir`、`--batch` CLI 参数（命令行优先）；默认输出目录放在 `outputs/replay/<sanitized_short_id>/`。
- [x] **Step 4: 验证（Phase 0 出口）。** 运行 `pytest tests/unit/evaluation/test_script_replay.py tests/unit/test_search.py tests/unit/test_evaluation_script.py -q` 与 `ruff check .`、`ruff format --check .`。如有本地 12-03 报告，抽样执行一次 `scripts/replay_script.py` 确认生成文件可直接运行。

---

## Phase 1：P0-1 与 P0-2（脚本可靠性、语法糖与语言/kind 契约）

### Task 3: 扁平检索算子 `match`、`_namespace` 默认绑定 `ctx` 与构造器归一化

**Files:** Modify `codesense/ql/unit.py`, `codesense/ql/satisfiers/lexical.py`, `codesense/ql/operators/unit.py`, `codesense/ql/operators/__init__.py`, `codesense/ql/script.py`, `codesense/search.py`, `codesense/llm/codegen.py`, `tests/unit/ql/test_unit_eval.py`, `tests/unit/ql/test_script.py`, `tests/unit/llm/test_codegen_prompt.py`, `tests/unit/test_search.py`。

**Interfaces:**
- `match(terms, ctx, *, name="", concept="", weight=0.5, kind=None, language=None, file=None) -> Frag`（导出于 `codesense.ql.operators` 并加入 `script.py::OPERATOR_NAMES`）。
- `_namespace(ctx, judge=False, progress=None)` 为 `eval_unit`、`match`、`project`、`reach`、`hop`、`degree`、`intent` 默认绑定 `ctx`，保留显式位置参数与 `ctx=ctx` 兼容，且兼容 `validate_script` 的 `inspect.signature` 静态绑定校验。
- `QueryUnit` / `LexicalSatisfier` / `AnnotationSatisfier` / `ModifierSatisfier` 在 `__post_init__` 中将单个实例或 `list` 归一化为 `tuple`。

- [x] **Step 1: 写失败测试。**
  - `tests/unit/ql/test_unit_eval.py`：`test_match_normalizes_str_list_tuple_and_dict_terms`（验证保留完整 `Evidence` 与 `kind`/`file`/`language` 收窄）；`test_match_auto_names_do_not_collide_for_different_term_sets`（验证两次省略 `name` 调用不会因共享首词而在 `Evidence.scores` 中互相覆盖）；`test_constructors_accept_singleton_and_list_inputs`（验证 `QueryUnit(satisfiers=LexicalSatisfier(terms=Term("a")))` 与 `list` 均合法）。
  - `tests/unit/ql/test_script.py` & `tests/unit/test_search.py`：`test_namespace_allows_omitting_or_passing_ctx`（验证省略 `ctx`、位置传 `ctx`、关键字 `ctx=ctx` 三种写法全部通过 `validate_script` 与 `run_script`）。
  - `tests/unit/llm/test_codegen_prompt.py`：`test_operator_spec_documents_match_and_exact_constructor_signatures`（确认 `match`、`Term(value, source="literal", weight=1.0)`、无 `exact` 参数及 `AnnotationSatisfier`/`ModifierSatisfier` 签名进入 `OPERATOR_SPEC`）。
- [x] **Step 2: 运行失败测试。** `pytest tests/unit/ql/test_unit_eval.py tests/unit/ql/test_script.py tests/unit/llm/test_codegen_prompt.py tests/unit/test_search.py -q`。
- [x] **Step 3: 实现。**
  - 在 `codesense/ql/unit.py` 与 `codesense/ql/satisfiers/lexical.py` 的 `__post_init__` 中使用 `object.__setattr__` 做单元素/`Sequence` → `tuple` 归一化（仍拒绝错误类型和空 `Term.value`）；
  - 在 `codesense/ql/operators/unit.py` 实现 `match(...)`（自动命名按规范化词序列派生 `"match:" + "+".join(...)`，空 terms 抛 `ValueError`）；并在 `_namespace` 包装层对同一脚本内重复的自动 `match` 名附加序号消歧；
  - 在 `codesense/search.py::_namespace` 中用保留签名的薄包装器使 `ctx` 成为可选默认参数（兼容 `_traced_operator` 和 `validate_script`）；
  - 在 `codesense/ql/script.py` 将 `"match"` 加入 `OPERATOR_NAMES`；
  - 更新 `codesense/llm/codegen.py::OPERATOR_SPEC`（补全 `match` 与构造器精确签名，明确无 `exact=` 参数，保持 `languages=()` 下 `test_plain_codegen_prompt_is_unchanged_with_optional_context` 契约一致）。
- [x] **Step 4: 验证。** 重跑 Step 2 并跑 `pytest tests/contract/test_ql_isolation.py -q`。

---

### Task 4: 修正 `languages.py` 误导、聚合别名 + 全局契约 `kind` 校验与 `targets` 边界

**Files:** Modify `codesense/ql/operators/select.py`, `codesense/ql/operators/project.py`, `codesense/ql/script.py`, `codesense/llm/languages.py`, `codesense/llm/codegen.py`, `codesense/llm/compiler.py`, `tests/unit/ql/test_select.py`, `tests/unit/ql/test_project_operator.py`, `tests/unit/ql/test_script.py`, `tests/unit/llm/test_python_context.py`, `tests/unit/llm/test_compiler.py`。

**Interfaces:**
- 共享契约常量（置于 `codesense/ql/operators/select.py` 或 `codesense/ql/frag.py`）：
  - `ELEMENT_KIND_ALIASES = {"callable": ("function", "method", "constructor"), "type": ("class", "interface", "enum", "record", "annotation_type")}`；
  - `KNOWN_ELEMENT_KINDS`：全系统合法 `Element.kind` 集合（`file`, `class`, `interface`, `enum`, `record`, `annotation_type`, `function`, `method`, `constructor`, `field`, `variable`）∪ `ELEMENT_KIND_ALIASES`。
- `language_context(languages: Sequence[str], *, mode: Literal["understanding", "codegen"] = "understanding") -> str`。
- `validate_script` 静态检查 `only(..., kind=...)`、`project(..., kind=...)`、`match(..., kind=...)` 的字面量字符串/元组/列表 `kind`，非法值（如 `"module"`、`"func"`）直接报 `ScriptError`。

- [x] **Step 1: 写失败测试。**
  - `tests/unit/ql/test_select.py` & `test_project_operator.py`：`test_only_and_project_keep_exact_function_and_support_callable_type_aliases`（确认 `kind="function"` 仍只匹配 `function`，不破坏旧语义；`kind="callable"` 同时匹配 `function`/`method`/`constructor`；`kind="type"` 同时匹配 `class`/`interface`/`enum`/`record`/`annotation_type`）。
  - `tests/unit/ql/test_script.py`：`test_validate_script_rejects_unknown_literal_kind_and_allows_contract_kinds`（确认 `only(x, kind="module")` 报静态错，而 `only(x, kind="enum")` 即使在纯 Python 索引上也通过校验）。
  - `tests/unit/llm/test_python_context.py`：`test_codegen_python_context_distinguishes_function_and_method`（确认 `codegen` 模式不再出现 `Function targets include ... methods` 误导句，并显式列出 Python 合法 kind 与 `callable` 别名，提示 `module` 不是合法 kind；`understanding` 模式保留原行为）。
  - `tests/unit/llm/test_compiler.py`：`test_compiler_prompt_constrains_targets_for_logic_queries`（确认 Prompt 包含仅明确请求对象类型才设 `targets`、逻辑/流程查询保持 `[]` 的约束）。
- [x] **Step 2: 运行失败测试。** `pytest tests/unit/ql/test_select.py tests/unit/ql/test_project_operator.py tests/unit/ql/test_script.py tests/unit/llm/test_python_context.py tests/unit/llm/test_compiler.py -q`。
- [x] **Step 3: 实现。**
  - 在 `select.py` 与 `project.py` 中通过共享辅助函数展开 `ELEMENT_KIND_ALIASES`（保持 `function`/`class` 精确匹配不变）；
  - 在 `script.py::validate_script` 中对 `only`/`project`/`match` 的字面量 `kind` 做 `KNOWN_ELEMENT_KINDS` 校验（变量或动态表达式不误杀）；
  - 拆分 `codesense/llm/languages.py::language_context(..., mode=...)`，在 `codegen.py` 传 `mode="codegen"`，在 `compiler.py` 传 `mode="understanding"` 并补充 `Targets` 保守边界说明。
- [x] **Step 4: 验证（Phase 1 出口）。** 运行 `pytest tests/unit/ql tests/unit/llm tests/unit/test_search.py tests/contract/test_ql_isolation.py -q` 与 `ruff check .`、`ruff format --check .`。

---

## Phase 2：P0-3、P1-1 与 P1-2（词项解析、软加权/连贯算子与路径过滤）

### Task 5: `TermResolver` 私有名下划线规范化（机制 A）与复合词纯标准库切分回退（机制 B）

**Files:** Modify `codesense/ql/context.py`, `codesense/ql/term_resolution.py`, `codesense/ql/satisfiers/base.py`, `tests/unit/ql/test_term_resolution.py`, `tests/unit/ql/test_unit_eval.py`。

**Interfaces:**
- `EvalContext` 新增两个带默认值的可注入控制参数（便于独立消融，不写死开关）：
  - `normalize_identifier_affixes: bool = True`（机制 A：前导/尾随 `_` 规范化，得分系数 `0.9`、`reason="normalized"`）
  - `subtoken_fallback: bool = True`（机制 B：复合词纯标准库子词切分回退，单子词衰减系数 `0.5`、单 `Term` 合并封顶 `subtoken_cap: float = 0.65`、`reason="subtoken"`）
- 纯标准库切词函数 `_split_identifier_stdlib(term: str) -> tuple[str, ...]` 置于 `codesense/ql/term_resolution.py`（仅用 `re`，不导入 `codesense.text`），支持下划线/连字符/点号与驼峰/连续大写缩写（如 `PlayIterator`、`QtWebEngine`、`evaluate_conditional`、`rate_limit`）。

- [x] **Step 1: 写机制 A 失败测试。** 在 `tests/unit/ql/test_term_resolution.py` 增加：
  - `test_private_underscore_normalization_matches_without_double_counting`：索引有 `_evaluate_conditional` 时，查 `evaluate_conditional` 可命中（`reason="normalized"`）；索引同时有 `foo` 与 `_foo` 时，同一 `(symbol_id, field)` 已有 `exact` 命中后不再叠加 `normalized`；关闭 `normalize_identifier_affixes=False` 时行为与旧版完全一致。
- [x] **Step 2: 写机制 B 失败测试。** 在 `tests/unit/ql/test_term_resolution.py` 与 `tests/unit/ql/test_unit_eval.py` 增加：
  - `test_subtoken_fallback_reaches_split_container_and_private_methods`：`PlayIterator` 可通过 `container` 里的 `play`/`iterator` 命中类内方法；`rate_limit` 可命中 `get_rate_limit`；
  - `test_exact_hit_suppresses_subtoken_on_same_symbol_and_field`：验证对已被 `exact`/`normalized`/`expansion` 命中的 `(symbol_id, field)` 绝不再产生同源 `subtoken` 命中，彻底消除 `(target, symbol_id, field)` 重复叠加；
  - `test_subtoken_combined_score_is_capped_below_exact`：构造含 4 个高 ICF 子词的复合词，确认多子词累积总分严格封顶在 `subtoken_cap` 下，绝不反超单次精确匹配；低 ICF 泛词片受 `icf_floor` 拦截；关闭 `subtoken_fallback=False` 时退回仅机制 A。
- [x] **Step 3: 运行失败测试。** `pytest tests/unit/ql/test_term_resolution.py tests/unit/ql/test_unit_eval.py -q`。
- [x] **Step 4: 分步实现机制 A 与机制 B。**
  - 在 `TermResolver.resolved_postings` 中分两阶段求值：
    1. 第一阶段：`exact` +（启用机制 A 时的）`normalized` + `expansion`，按 `(symbol_id, field)` 记录 `primary_matched` 集合并去重同源 `exact`/`normalized`；
    2. 第二阶段（启用机制 B 且可切出 ≥2 个长度 ≥2 的有效子词）：仅对不在 `primary_matched` 中的 `(symbol_id, field)` 产出 `subtoken` 命中；
  - 在 `codesense/ql/satisfiers/base.py::collect_term_hits` 中，对同一 `Term` 产出的 `subtoken` 命中在 `(symbol_id, field)` 维度合并并按 `ctx.subtoken_cap * weight * term.weight * field_weight`（或对应上界）封顶后再并入 `found[symbol_id]`，同时保留 `_too_generic` 对 `subtoken` 的 `icf_floor` 过滤。
- [x] **Step 5: 全路线回归验证。** 运行 `pytest tests/unit/ql tests/unit/test_search.py tests/contract/test_ql_isolation.py -q`，确认 `lexical`、`planned`、`codegen`、`ultra-codegen` 单测全部绿灯。

---

### Task 6: 新增软加权算子 `boost` 与公开图连贯算子 `cohere`

**Files:** Modify `codesense/ql/operators/select.py`, `codesense/ql/operators/__init__.py`, `codesense/ql/script.py`, `codesense/search.py`, `codesense/llm/codegen.py`, `tests/unit/ql/test_select.py`, `tests/unit/test_search.py`。

**Interfaces:**
- `boost(base: Frag, signal: Frag, *, factor: float = 0.5, label: str = "", max_boost_ratio: float = 1.0) -> Frag`：
  - 校验 `factor` 与 `max_boost_ratio` 为有限正数；
  - 节点集严格等于 `base.nodes`；
  - 写入不与 `eval_unit` 撞名的独立通道 `unit = f"boost:{label}"`（`label` 为空时按 `base` 已有 `boost:` 通道自动编号 `boost:#1`、`boost:#2`），`signal="boost"`；
  - 归一化并封顶增量：`signal` 有分时按 `sig_score / sig_max` 归一化再乘 `base_score * factor`，无分结构集（如 `reach`）直接按 `base_score * factor`，均以 `base_score * max_boost_ratio` 封顶。
- `cohere(frag: Frag, ctx: EvalContext, *, seeds: int = 20, boost: float = 0.6, edge: str | Sequence[str] = ("calls", "contains"), hops: tuple[int, int] = (1, 2)) -> Frag`：从 `search._cohere` 抽离，复用同一实现。

- [x] **Step 1: 写失败测试。**
  - `tests/unit/ql/test_select.py`：
    - `test_boost_preserves_base_nodes_and_caps_normalized_increment`（验证不引入 `signal` 独有节点、空 `signal` 不丢 `base`、高分 `signal` 被归一化且受 `max_boost_ratio` 封顶、非法 `factor <= 0`/`nan`/`inf` 抛 `ValueError`）；
    - `test_boost_channel_never_collides_with_combined_unit_named_boost`（构造 `base` 中含 `unit="boost"` 的 `COMBINED` 证据，再调用 `boost(base, signal)` 及二次 `boost(...)`，确认每次加分均真实生效且在 `Evidence.scores` 中可见）；
    - `test_boost_works_with_unscored_reach_signal`（验证纯结构 `reach` 结果按 `base_score * factor` 加分）；
    - `test_cohere_operator_matches_legacy_lexical_coherence`（验证节点、分数与 `coherence` 证据与原 `_cohere` 严格等价）。
  - `tests/unit/test_search.py`：验证脚本中可直接调用 `boost(...)` 与 `cohere(...)`（省略 `ctx` 和显式传 `ctx` 均可用）。
- [x] **Step 2: 运行失败测试。** `pytest tests/unit/ql/test_select.py tests/unit/test_search.py -k "boost or cohere" -q`。
- [x] **Step 3: 实现。**
  - 在 `codesense/ql/operators/select.py` 实现 `boost` 与 `cohere` 并从 `codesense/ql/operators/__init__.py` 导出；
  - 在 `codesense/ql/script.py` 将 `"boost"`、`"cohere"` 加入 `OPERATOR_NAMES`；
  - 在 `codesense/search.py` 让 `_lexical` 直接调用 `cohere`（保留 trace 事件），并将 `boost`、`cohere` 注册到 `_namespace`；
  - 更新 `OPERATOR_SPEC` 说明 `boost`、`cohere` 及 `boost`（同一目标附加信号）vs `|`（多个独立目标）的使用边界。
- [x] **Step 4: 验证。** 重跑 `pytest tests/unit/ql tests/unit/test_search.py tests/contract/test_ql_isolation.py -q`。

---

### Task 7: 增强 `only(..., file=...)` 路径匹配（与可选 `IndexField.PATH` 消融门禁）

**Files:** Modify `codesense/ql/operators/select.py`, `codesense/llm/codegen.py`, `tests/unit/ql/test_select.py`。

**Interfaces:**
- `only(frag, *, kind=None, file=None, language=None, where=None)` 的 `file` 匹配规则（统一归一化为 POSIX `/`）：
  - 含 `*` 或 `?`：使用 `fnmatch.fnmatchcase` 做 glob 匹配；
  - 以 `/` 结尾：按目录前缀匹配（支持相对根前缀或内部目录段前缀）；
  - 其余：精确相等优先，或按路径片段/后缀匹配（例如 `file="elf.py"` 可匹配 `qutebrowser/misc/elf.py`）。

- [x] **Step 1: 写失败测试。** 在 `tests/unit/ql/test_select.py` 增加 `test_only_file_supports_exact_glob_prefix_and_path_segment`（覆盖精确全路径、`"qutebrowser/misc/*.py"`、`"*meraki*"`、`"openlibrary/catalog/marc/"`、`"elf.py"` 以及不误匹配 `"self.py"` 的段边界断言）。
- [x] **Step 2: 运行失败测试。** `pytest tests/unit/ql/test_select.py -k file -q`。
- [x] **Step 3: 实现。** 更新 `codesense/ql/operators/select.py`（使用标准库 `fnmatch`）并在 `OPERATOR_SPEC` 明确标注 `only(..., file=...)` 是对已有 `Frag` 的路径收窄过滤并支持 glob/目录前缀。
- [x] **Step 4: 验证（Phase 2 出口）。** 运行 `pytest tests/unit/ql tests/unit/test_search.py tests/contract/test_ql_isolation.py -q` 与 `ruff check .`、`ruff format --check .`。
- [ ] **Step 5: （可选，单独门禁）评估 `IndexField.PATH`。** 若本阶段固定脚本重放与 benchmark 显示纯文件名定位（如 `elf.py`）仍是主要瓶颈，再在独立实验分支评估 `IndexField.PATH`（权重 `0.25–0.35`，仅去扩展名切词交由 ICF 降权），必须对照确认 `file_recall`/`MRR` 净增益且不显著拉低 `function_precision` 后才合入默认构建。

---

## Phase 3：P2-1 与 P2-2（运行期轻量 Repair、按能力裁剪 Prompt 与最终门禁）

### Task 8: `ScriptError.kind`、运行期轻量 Repair 与按能力裁剪 `OPERATOR_SPEC`

**Files:** Modify `codesense/ql/script.py`, `codesense/search.py`, `codesense/llm/codegen.py`, `codesense/llm/languages.py`, `tests/unit/ql/test_script.py`, `tests/unit/test_search.py`, `tests/unit/llm/test_codegen_prompt.py`, `tests/unit/llm/test_python_context.py`, `CHANGELOG.md`。

**Interfaces:**
- `ScriptError(message: str, *, kind: str = "runtime")`（`kind` 取值 `"syntax"`、`"validation"`、`"budget"`、`"runtime"`；`check` 语法错标 `"syntax"`、白名单/签名/kind 校验错标 `"validation"`、`_BudgetExceeded` 标 `"budget"`、执行期异常标 `"runtime"`）。
- `_codegen` 运行期轻量 Repair：
  - 记录最多前 20 条已执行的算子调用轨迹（算子名、输入节点数、输出节点数；不侵入 `Frag.__and__`）；
  - 仅当 `judge=False`、异常满足 `exc.kind != "budget"`（或返回空 `Frag`）、且 `attempts <= max_codegen_repairs` 时，将运行期诊断 + 算子轨迹交给 `generator.repair(...)` 并重新走静态校验与执行；
  - `REPAIR_PROMPT` 文案适配静态校验失败与运行期失败两类场景。
- `_generation_prompt` 按 `languages` 对应的 adapter 实际能力组装语言段落：
  - Python 明确包含 `calls`、`contains`、`references`、`imports`、`in_file`、`extends`、**`overrides`**（不注入 Java 专属 `implements` / `interface` / `record` / `enum` / `PageRequest`）；
  - Java（或 `languages=()` 兼容模式）保留完整 Java 能力说明；
  - 补充 1 段精炼范例（演示 `match` + `boost` / `project` + `cohere` + `top`）。

- [x] **Step 1: 写失败测试。**
  - `tests/unit/ql/test_script.py`：`test_script_error_carries_structured_kind`（覆盖 `syntax`、`validation`、`budget`、`runtime` 四类 `exc.kind`）。
  - `tests/unit/test_search.py`：
    - `test_codegen_repairs_empty_frag_with_operator_trace_when_judge_disabled`（首版脚本返回空 `Frag`，断言 `repair` 收到已执行算子轨迹，修复版返回有效候选，不降级 `lexical`）；
    - `test_codegen_does_not_runtime_repair_on_budget_exceeded_or_when_judge_enabled`（预算耗尽 `kind="budget"` 或 `judge=True` 时绝不触发运行期 repair）；
    - `test_codegen_shares_max_repairs_budget_across_static_and_runtime`（总 repair 次数严格受 `max_codegen_repairs` 上限约束）。
  - `tests/unit/llm/test_python_context.py` & `test_codegen_prompt.py`：
    - `test_python_codegen_prompt_keeps_overrides_and_omits_java_only_noise`（纯 Python 仓库 Prompt 含 `overrides`，不含 `PageRequest` 与 `These lightweight Java relations`）；
    - `test_java_and_legacy_empty_language_prompt_retain_java_hierarchy_edges`（Java 与 `languages=()` 保留完整层次边说明）。
- [x] **Step 2: 运行失败测试。** `pytest tests/unit/ql/test_script.py tests/unit/test_search.py tests/unit/llm/test_codegen_prompt.py tests/unit/llm/test_python_context.py -q`。
- [x] **Step 3: 实现。**
  - 更新 `codesense/ql/script.py` 的 `ScriptError.kind`；
  - 更新 `codesense/search.py::_codegen`：增加有界算子轨迹列表（上限 20 条）并在 `judge=False` 且剩余 `max_codegen_repairs` 时对空 `Frag` / 非 `budget` `ScriptError` 执行 1 次运行期 repair；
  - 更新 `codesense/llm/codegen.py` 与 `codesense/llm/languages.py`：拆出基础 `OPERATOR_SPEC` 与按语言能力拼装的边/示例段落，更新 `REPAIR_PROMPT` 支持静态与运行期诊断。
- [x] **Step 4: 更新文档与最终门禁。**
  - 完整实现后一次性在 `CHANGELOG.md` 记录本次用户可见改动（不逐条写零碎过程）。
  - 在 `codesearch` 环境依次执行完整门禁：
    1. `ruff check .`
    2. `ruff format --check .`
    3. `pytest tests/contract/test_ql_isolation.py`
    4. `pytest`
- [ ] **Step 5: 消融与真实 benchmark 验收（独立于单测门禁）。**
  - 先恢复 `evaluation/projects/internetarchive__openlibrary__115079a6a07b6341bb487f954e50384273b56a98` 本地缓存补齐 16/16 样本；
  - 用 Task 2 的 `replay_evaluation` 对既有 12-03 固定脚本做零 LLM 重放，验证 `TermResolver`（机制 A、机制 B 分别开关）的独立净收益；
  - 在完整 `taskflow_python`（16 题）与 `open_swe_traces`（12 题）上运行实时评测，分开对比并汇报 `primary` 指标、最终（含 backfill）指标、降级率、静态/运行期报错率与耗时。

---

## 文档自查与交接

- 设计映射：Phase 0-1 → Task 1；Phase 0-2 → Task 2；P0-1 → Task 3；P0-2 → Task 4；P0-3 → Task 5；P1-1 → Task 6；P1-2 → Task 7；P2-1 & P2-2 → Task 8。
- 已执行的代码与离线验证步骤已勾选；可选 PATH 与付费在线验收保留未勾选。多语言长期规划仍保留在 TODO.md。
- 审核确认本计划后，建议按 Phase 0 → Phase 1 → Phase 2 → Phase 3 顺序在 `codesearch` 环境下逐任务 TDD 执行。

## 2026-12-04 执行记录

- Task 1–8 的代码实现、离线契约测试与一次独立总审修正已完成；工作区修改保留，未提交或推送。
- Ruff check、format check、QL 隔离检查通过；最终默认 pytest 为 1702 passed、1 failed、118 deselected。唯一失败是改动前同样存在的 CodeGraph CLI 0.3 秒超时部分 stdout 用例，本轮未修改该基线实现。
- 离线 slow/golden 为 114 passed；排除会付费的真实 LLM judge 测试。原生导出文件经过实际执行验证。
- 对 12-03 TaskFlow 报告的 16 个 case 做四组 A/B 固定脚本开发态重放：每条路线有 14 份可重放脚本，另两项原评估基础设施异常不生成质量指标。codegen 的共同 primary 样本 12 项，file recall 从 0.493056 到 0.520833；ultra 的 14 项保持 0.452381。结果只验证既有脚本和索引，不证明新 prompt 或真实模型质量。
- 重放保留原路线/异常身份、当前执行路线、primary 与最终指标、错误分类及索引指纹；按 repo/commit 分组加载后释放上下文。
- 尚未执行付费模型的新 prompt/repair benchmark；未启用可选 PATH 索引。完整在线收益仍待独立验收。

### 审核意见后续修复

- 子词贡献上限乘以该组有效子词的最大 ICF，聚合时同步累计得分和最大值；name/container 及不同词频均有回归。
- cohere 与 reach 共用整数/区间跳数规则；加权系数拒绝 bool、负数和非有限数，保留 cohere(boost=0)；boost 的系数仍须为正数。
- prompt 策略正文优先 match，并明确 boost/cohere 与独立分支的边界；语言名先统一大小写和空白。
- 原生调试导出按 query 实际路线选择文件，补齐统计字段与在线评估一致；集合字面量 kind 同样进行静态校验。
- 修复后门禁：Ruff、格式及 QL 隔离检查通过；默认 pytest 为 1731 passed、1 个既有 CodeGraph 超时失败、118 deselected；离线 slow 为 114 passed。未调用真实模型。
- 四组固定脚本重放已重跑，结果在 outputs/replay/review-fixes/；共同 faithful primary 指标与上轮一致，不能据此推断新 prompt 的真实模型收益。
