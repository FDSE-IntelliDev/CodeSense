# Codegen / Ultra-Codegen 算子、词项解析与 Prompt 优化设计

日期：2026-12-04。状态：已按评审意见修订定稿，待编写实施计划；尚未修改业务代码。

## 背景与问题证据

对比 `outputs/taskflow_python/codesense-evaluation.json`（11-30）与
`outputs/taskflow_python/codesense-evaluation-1203.json`（12-03），并复盘
`outputs/open_swe_traces/` 下多轮评测日志后，影响 `codegen` 与 `ultra-codegen`
稳定性与效果的主要瓶颈集中在 **可复现调试工具缺位、脚本构造样板过重、算子表达力缺口、词项解析不对称、Prompt 信息错位**
五个方面：

| 实测现象（4 份评测统计） | 出现情况 | 代码根因 |
| --- | --- | --- |
| `eval_unit() missing a required argument: 'ctx'` / `QueryUnit() got unexpected keyword 'ctx'` | 5+ 次 | 每次调用必须手工透传同一个 `ctx`，且多层嵌套容易放错层级。 |
| `syntax error: '(' was never closed` / `Perhaps you forgot a comma?` / `positional argument follows keyword argument` | 6+ 次 | 检索一个概念需要 4 层嵌套、6 对括号和 2 处单元素元组尾逗号。 |
| `Term() got an unexpected keyword argument 'exact'` | 3 次 | `OPERATOR_SPEC` 未列出 `Term` 参数签名，却在策略中反复强调 `exact`。 |
| `generated script returned an empty Frag` | 7+ 次（最高频执行失败） | 只有硬交集 `&` 与裸并集 `|`，缺乏软加权算子；运行期变空后不触发 repair，直接降级 `lexical`。 |
| Python 脚本写 `only(candidates, kind="function")` 误滤全部 `method` | 实测出现 | `codesense/llm/languages.py` 描述的是 `TARGET_ALIASES` 语义，却直接注入脚本 Prompt，而 `only()` 做精确相等匹配。 |
| `Term("evaluate_conditional")` 漏掉 `_evaluate_conditional`、`Term("PlayIterator")` 漏掉类内方法 | 实测导致单题跌至 0.0 | `postings.py` 中 `container`/`signature`/`doc` 只存切分词片，`name` 保留前导 `_`，而 `TermResolver` 不做复合词切分回退。 |
| `only(..., file=...)` 使用次数为 0 | 80+ 次运行全为 0 | `select.py` 的 `file=` 仅做完整相对路径精确相等匹配；索引侧无 `path` 字段。 |
| 同一批 query 两次运行 14/14 脚本全变、`planned` 未保存 `QueryUnderstanding` | 实测出现 | 托管 LLM 跨日调用具非确定性；`_planned` 丢弃了 `understanding_record`，且缺少独立脚本重放与 IDE 调试工具。 |

### 本轮评审修订说明

- **采纳并修正**：
  1. 将 **脚本重放与 IDE 调试导出 + `planned` 理解结果持久化** 提前为 **Phase 0**，补齐完整搜索契约还原（含降级标识、`understanding.targets`、公共收尾与索引元数据）。
  2. 修正 **P0-3 `TermResolver`** 计分竞争：解决 `(target, symbol_id, field)` 去重键导致精确命中与子词重复叠加的问题，增加子词总分封顶，并将私有名规范化与子词切分拆开验证。
  3. 修正 **P1-1 `boost`** 计分通道冲突（避免被 `Evidence.scores` 的同名 `combined` 覆盖），明确 `factor` 范围、增量封顶与 `boost` vs `|` 的使用边界。
  4. 修正 **P2-2 Python 边清单**：Python adapter（`codesense/lang/python/relations.py`）**已经产出 `overrides` 边**，改为按 adapter 声明能力裁剪，而非凭语言印象维护清单；静态 `kind` 校验按全局类型契约白名单执行。
  5. 补齐三项实现细节：`ScriptError` 结构化 `kind` 字段区分预算耗尽；`match` 自动命名防碰撞；运行期诊断诚实收敛为已执行算子轨迹而非拦截二元 `&`。
- **主动收敛 / 暂缓**：
  1. **移除原“按 `tail_ratio` 做满额 `lexical backfill` 救援”设想**：本地复算 11-30 报告中 3 例“满 20 条且文件召回为 0”的 `ultra-codegen` 案例，尾部 5 条均分/最高分分别为 `0.788`、`0.472`、`0.644`，说明满额噪声未必出现分数悬崖；与其引入复杂启发式救援把 `codegen` 变成半个 `lexical` 混合器，不如专注提升脚本自身质量。
  2. **对 `understanding` 误推断 `targets=["class"]` 先做轻量 Prompt 约束与观测**：通过 Phase 0 保存 `planned` 理解结果 + 在 `compiler.py::PROMPT` 补明确边界，暂不在执行层增加复杂的 target 软化状态机。

## 约束与边界

- **分层边界**：严格遵守 `ARCHITECTURE.md`：`codesense/ql/` **仅依赖标准库**，不反向导入
  `codesense.text`、`codesense.indexing` 或 `codesense.llm`；入口脚本放在 `scripts/` 且不写业务逻辑。
- **向后兼容**：保留既有 `eval_unit` / `QueryUnit` / `LexicalSatisfier` / `Term` 及显式传 `ctx`
  的调用兼容，保证历史脚本与 `planned` 路线生成的脚本可继续执行。
- **参数与性能**：新增策略参数走命令行 / 构造函数注入，不进硬编码配置文件；算子与解析逻辑保持线性复杂度，避免不必要的全图扫描。
- **存储格式**：Phase 0、P0、P1-1、P2 均不改动 `Index` 的 `FORMAT_VERSION`；仅 P1-2 中“可选新增
  `IndexField.PATH`”涉及索引重建，作为独立可评估子项拆分。

---

## 优化路线总览

| 优先级 | 优化项 | 主要改动落点 | 预期收益 | 是否需重建索引 |
| --- | --- | --- | --- | --- |
| **Phase 0-1** | `planned` 策略保存 `QueryUnderstanding` 结果 | `codesense/search.py` | 补齐 `planned` 与 `ultra-codegen` 的理解结果可观测性，viewer 原生可见 | 否 |
| **Phase 0-2** | 新建 `evaluation/script_replay.py` + `scripts/replay_script.py`（IDE 单步调试导出 + 完整契约批量重放） | `evaluation/script_replay.py`、`scripts/replay_script.py` | 指定 `query_id` 生成两个可 IDE 直接断点调试的 `.py` 文件；支持零 LLM 消融基准 | 否 |
| **P0-1** | 扁平检索算子 `match` + 默认绑定 `ctx` + 构造器宽松归一化 + 补全签名 | `codesense/ql/operators/unit.py`、`codesense/ql/unit.py`、`codesense/ql/script.py`、`codesense/search.py`、`codesense/llm/codegen.py` | 大幅降低静态语法/参数报错率与 repair 失败率 | 否 |
| **P0-2** | 修正 `languages.py` 误导、按全局契约校验 `kind`、`compiler.py` 补 `targets` 边界 | `codesense/llm/languages.py`、`codesense/llm/codegen.py`、`codesense/llm/compiler.py`、`codesense/ql/operators/select.py`、`codesense/ql/operators/project.py` | 消除 Python 下 `only(kind="function")` 误滤 `method` 与误设 `targets=["class"]` | 否 |
| **P0-3** | `TermResolver` 私有名去下划线规范化 + 复合词纯标准库子词回退（带竞争防重与封顶） | `codesense/ql/term_resolution.py`（可选配合 `codesense/indexing/postings.py`） | 修复 `evaluate_conditional`、`rate_limit`、`PlayIterator` 等复合词漏召回 | 否（仅改查询侧） |
| **P1-1** | 新增软加权算子 `boost`（独立防撞通道 + 增量封顶）与图连贯算子 `cohere` | `codesense/ql/operators/select.py`（或新 `rank.py`）、`codesense/ql/script.py`、`codesense/search.py`、`codesense/llm/codegen.py` | 缓解 `&` 易变空与 `|` 淹没主锚点的两难，提升 Recall 与 MRR | 否 |
| **P1-2** | `only(..., file=...)` 支持 glob / 目录前缀；可选评估低权重 `IndexField.PATH` | `codesense/ql/operators/select.py`；可选：`codesense/ql/fields.py`、`codesense/indexing/postings.py` | 补齐按文件名/目录路径过滤与定位（如 `elf.py`、`meraki/`）的能力 | 改 `only` 无需；加 `PATH` 字段需重建 |
| **P2-1** | `judge=False` 时对运行期 `empty Frag` / `TypeError` 提供带算子轨迹的 1 次轻量 Repair | `codesense/ql/script.py`、`codesense/search.py`、`codesense/llm/codegen.py` | 减少因某步过严直接降级 `lexical` 的损失，结构化排除预算耗尽 | 否 |
| **P2-2** | 按 adapter 能力动态裁剪 `OPERATOR_SPEC`（保留 Python `overrides`）+ 简短正反范式 | `codesense/llm/codegen.py`、`codesense/llm/languages.py` | 消除纯 Python 场景的 Java 噪音，稳定脚本结构 | 否 |

---

## Phase 0：前置基础设施（`planned` 理解持久化与脚本重放/IDE 调试）

在改动任何算子、词项解析或 Prompt 之前，先补齐可观测性与可复现调试工具，确保后续每一轮改动都能在无 LLM 随机干扰的前提下定位问题并量化收益。

### Phase 0-1：`planned` 策略保存 LLM 的 `QueryUnderstanding` 结果

#### 现状与改动点
- 序列化与前端展示链路已就绪：`scripts/evaluation.py`（第 500–502 行）已经对所有路线通用写入
  `route_result["understanding"] = getattr(result, "understanding", None)`，
  `evaluation/viewer/live.py` 与 `evaluation/viewer/comparison.py` 也已自动渲染 `routeResult.understanding`。
- 唯一缺失在 `codesense/search.py`：`_planned(...)` 调用 `understood, _ = _understand_query(...)`
  时丢弃了第二返回值 `understanding_record`，且 `_PlannedFailure` 未携带该记录。

#### 设计方案
1. `_planned(...)` 返回或通过 `_PlannedFailure` 携带 `understanding_record`（结构与 `ultra-codegen` 完全一致：`status`、`elapsed`、`result`、`error`）。
2. `search()` 在 `route == "planned"` 成功返回以及 `_PlannedFailure` 降级到 `lexical` 时，均将 `understanding_record` 写入 `SearchResult.understanding`。
3. 评测落盘后，`codesense-evaluation*.json` 中 `planned` 条目自动包含完整 `understanding`（含 `units`、`relations`、`targets`、`annotations`、`criterion`），便于直接排查 `planned` 的词项选择与 `targets` 推断问题。

---

### Phase 0-2：脚本重放内核与 `scripts/replay_script.py`（支持 IDE 直接断点调试）

遵循 `AGENTS.md`（入口脚本放 `scripts/` 且不写业务逻辑，核心逻辑放包内），拆分为两层：

#### 1. 核心逻辑：`evaluation/script_replay.py`
提供两项复用能力，均**严格禁止调用任何 LLM**：

- **能力 A：按 `query_id` 生成两个独立可调试的 Python 文件（面向 IDE 单步调试）**
  - 输入：`eval_json` 路径、`query_id`、输出目录（默认 `outputs/replay/<sanitized_short_id>/`，受 `.gitignore` 保护不进仓库）、索引目录（默认 `evaluation/projects/.indexes`）。
  - 从 `eval_json` 读取对应 case 的 `repo`、`base_commit`、`query`、`answer` 以及 `codegen` 和 `ultra-codegen` 两条路线的 `script`、`understanding`、`actual_route`、`route_fidelity`、`metrics`、`notes`。
  - 生成两个**完全独立、可直接用 PyCharm / VS Code Run 或 Debug 打断点**的 `.py` 文件：
    - `<out_dir>/codegen_replay.py`
    - `<out_dir>/ultra_codegen_replay.py`
  - 每个生成的 `.py` 文件采用清晰的 3 段结构（**绝不使用 `exec(string)` 包裹脚本**，保证 IDE 断点、单步步进与 Variables 面板直接可用）：
    1. **顶部准备区**：
       - 文件头注释清晰标出 `query_id`、`repo`、`base_commit`、`query`、标准答案 `answer`、原报告指标、索引元数据（`format_version`、`parser_versions`、`source_scope.policy_version`），以及原报告的 `actual_route`（若原路线已降级为 `lexical`，在头部显著标注该 `script` 为历史失败脚本，原报告 `hits` 来自 `lexical` 回退）。
       - 调用 `evaluation.script_replay.load_replay_context(...)` 加载本地对应 commit 缓存索引，构造 `ctx` 并以显式局部变量形式绑定所有 QL 算子与构造器（`eval_unit`、`only`、`top`、`project`、`reach`、`hop`、`degree`、`score_of`、`intent`、`QueryUnit`、`Term`、`LexicalSatisfier`、`AnnotationSatisfier`、`ModifierSatisfier` 等，以及后续新增的 `match`/`boost`/`cohere`）。
    2. **中间可断点正文区**：
       - **原样嵌入模型生成的检索脚本源码**（经 `normalize_script_contracts` 或保持原样并在注释中标明），开发者可在任意一行 `eval_unit` / `only` / `project` / `candidates = ...` / `answer = top(...)` 上直接打断点检查中间 `Frag` 的 `nodes`、`evidence` 与分数。
    3. **底部完整契约收尾区**：
       - 调用 `evaluation.script_replay.finalize_replay(...)` 走完与真实 `search()` 完全一致的公共收尾链路：
         - 应用 `effective_target` 硬过滤（`ultra-codegen` 自动从保存的 `understanding["result"]["targets"]` 恢复 `route_target_hint`，与真实运行一致）；
         - 执行 `_enforce_target` → `_rank(frag, limit)` → `_backfill_codegen`；
         - 分别打印 **`primary` 命中与指标**、**最终（含 backfill）命中与指标**，以及与原评测 JSON 中对应条目的差值对照。

- **能力 B：批量固定脚本重放（面向零 LLM 消融评测）**
  - 复用同一套完整搜索契约执行逻辑，支持对整份 `eval_json` 的 `codegen` / `ultra-codegen` 路线批量重放，不调用 LLM。
  - 明确边界：
    - 仅重放 `codegen` / `ultra-codegen` 的受限脚本产物；**不将含 `import` 的 `planned` 导出脚本送入受限执行器**（`planned` 后续若需固定理解重跑，可作为独立的“固定 `understanding` 重跑 planner/codegen”模式，明确标注是否调用模型）。
    - 原报告中已降级为 `lexical` 的失败脚本在重放时如实保留降级身份与失败诊断，不把失败脚本和成功脚本混算。
    - 重放输出记录关键指纹元数据：`commit`、`format_version`、`parser_versions`、`source_scope.policy_version`、评分配置，并**始终分开报告 `primary` 指标、最终（含 backfill）指标与降级率**。

#### 2. 入口脚本：`scripts/replay_script.py`
- 不含业务逻辑，仅做参数解析并调用 `evaluation/script_replay.py`。
- 使用方式兼顾 **IDE 一键运行** 与 **命令行传参**：
  - 命令行：`python scripts/replay_script.py --eval-json outputs/taskflow_python/codesense-evaluation-1203.json --query-id <query_id> [--out-dir outputs/replay/...]`；
  - 同时允许用户在脚本顶部指定默认 `EVAL_JSON` / `QUERY_ID`（留空时要求命令行提供），方便在 PyCharm 中改好 `query_id` 后直接点 Run，终端打印生成的 `codegen_replay.py` 与 `ultra_codegen_replay.py` 路径，点开即可打断点调试。

---

## P0：消除 LLM 静态报错、语言误过滤与复合标识符漏召回

### P0-1：扁平检索入口 `match`、默认绑定 `ctx` 与补全构造器签名

#### 设计方案
1. **新增高频语法糖算子 `match`（底层复用 `eval_unit`）**：
   - 位于 `codesense/ql/operators/unit.py`，导出并加入 `script.py::OPERATOR_NAMES`：
     ```python
     def match(
         terms: str | Term | Sequence[str | Term | tuple[str, float]] | Mapping[str, float],
         ctx: EvalContext,
         *,
         name: str = "",
         concept: str = "",
         weight: float = 0.5,
         kind: str | Sequence[str] | None = None,
         language: str | None = None,
         file: str | Sequence[str] | None = None,
     ) -> Frag: ...
     ```
   - 自动将 `str` / `(term, weight)` / `{term: weight}` 归一化为 `tuple[Term, ...]`，构造标准 `QueryUnit` + `LexicalSatisfier` 调用 `eval_unit`，若传入 `kind`/`language`/`file` 则接 `only` 收窄，完整保留 `Evidence` 因果链。
   - **默认 `unit` 名防碰撞**：当 `name` 省略时，不能仅取首个词（否则 `match(["rate", "limit"])` 与 `match(["rate", "config"])` 同名导致 `Evidence.scores` 中 `max` 合并冲突），改为按规范化词序列派生（如 `"match:" + "+".join(term_values)`，并在 `_namespace` 包装层对重复自动名附序号消歧）；显式传入相同 `name` 则按既有 `QueryUnit` 语义合并。
2. **在 `_namespace(ctx)` 中默认绑定当前 `ctx`**：
   - 覆盖 `eval_unit`、`match`、`project`、`reach`、`hop`、`degree`、`intent`、`cohere`。
   - 保持完整向后兼容：允许省略 `ctx`（`project(cls, edge="contains")`），同时兼容位置参数和关键字显式传 `ctx`（`project(cls, ctx, edge="contains")` / `ctx=ctx`），并确保 `validate_script` 的 `inspect.signature` 校验准确通过。
3. **构造器级单元素与列表兼容**：
   - `QueryUnit(satisfiers=...)`、`LexicalSatisfier(terms=...)`、`AnnotationSatisfier(units=..., names=...)`、`ModifierSatisfier(modifiers=...)` 在 `__post_init__` 中自动接受单个对象或 `list`/`tuple` 并规范化为 `tuple`。
4. **在 `OPERATOR_SPEC` 中补齐精确签名**：
   - 明确列出 `Term(value, source="literal", weight=1.0)`、`AnnotationSatisfier(units=(), names=())`、`ModifierSatisfier(modifiers=())`，明确提示 `Term` **没有 `exact` 参数**。

---

### P0-2：修复 `languages.py` 误导、按契约校验 `kind` 与收紧 `targets` 提示

#### 设计方案
1. **拆分 `language_context` 的用途提示**：
   - `language_context(languages, *, mode="understanding" | "codegen")`：
     - `understanding` 模式保持现有 target 语义说明不变；
     - `codegen` 模式明确列出该语言在索引中真实存在的 `Element.kind` 集合（如 Python：`file`, `class`, `function`, `method`, `variable`, `field`），显式说明 **`module` 不是合法 kind（模块文件请用 `file`）**，且 **`function` 与 `method` 在 `only`/`project` 中独立区分**。
2. **`only` / `project` 的精确语义与显式聚合别名**：
   - 保持 `only(kind="function")` 与 `only(kind="class")` 的精确匹配不变，避免破坏既有测试和调用方。
   - 新增明确文档化的聚合别名：`"callable"` → `("function", "method", "constructor")`，`"type"` → `("class", "interface", "enum", "record", "annotation_type")`。
   - 在 `validate_script` 静态检查阶段校验字面量 `kind`：白名单依据 **全局系统类型契约表**（所有受支持的 `Element.kind` + 上述聚合别名），**不依赖当前索引里是否恰好出现某种 kind**（例如索引里没有 `enum` 时，`kind="enum"` 仍是合法过滤条件，不误报错误；但 `kind="module"`、`kind="func"` 会直接产出静态诊断触发 repair）。
3. **`QueryUnderstanding` Prompt 补齐 `targets` 保守边界**：
   - 在 `codesense/llm/compiler.py::PROMPT` 的 `Targets` 说明中补充明确约束：仅当 query 明确要求返回具体对象类型（如“which files”“which class defines...”）时填入 `targets`；当 query 询问“实现逻辑、处理流程、机制”时保持 `targets=[]`，避免将逻辑查询误收窄为 `["class"]` 而排掉方法。

---

### P0-3：`TermResolver` 私有名规范化与复合标识符切分回退（防重复计分与封顶）

#### 问题与修订要点
- 原方案假设 `exact` 可自动覆盖同 `(symbol_id, field)` 的子词结果，但 `codesense/ql/term_resolution.py`（第 70–85 行）中 `winners` 的去重键是 `(target, symbol_id, field)`，因此 `PlayIterator`、`play`、`iterator` 三个不同 `target` 会同时保留并叠加进 `noisy_or` 计分。
- 同时，`TermResolver` 由 `lexical`、`planned`、`codegen`、`ultra-codegen` 共享，改动必须避免引入泛词噪声并覆盖全路线回归。

#### 设计方案（拆为两项可独立开关/消融的机制）
1. **机制 A：私有前缀下划线规范化（低风险，优先验证）**
   - 在 `TermResolver` 中，当原始 `term` 为标识符形式时，除 `term.casefold()` 和 `term` 外，补充去/加前导下划线的规范别名匹配（如查 `evaluate_conditional` 时可匹配索引中的 `_evaluate_conditional`，查 `_evaluate_conditional` 时也可匹配 `evaluate_conditional`），给予略低于 `exact=1.0` 的权重（如 `0.9`、`reason="normalized"`）。
   - **同源竞争去重**：对同一原始 `term` 解析出的 `exact` 与 `normalized` 路径，在 `(symbol_id, field)` 维度只保留优先级最高的一条，绝不重复计分。
   - 可选配合：下次重建索引时在 `codesense/indexing/postings.py::declaration_terms` 中对带前导/尾随下划线的 `name` 同步索引一份 `strip("_").casefold()`。
2. **机制 B：复合标识符纯标准库子词切分回退（单独消融）**
   - 在 `codesense/ql/term_resolution.py` 内置纯标准库正则切词器（遵守 `ql/` 仅用标准库的边界，不导入 `codesense.text`），按下划线、连字符、点号和驼峰边界切分（`PlayIterator` → `["play", "iterator"]`，`QtWebEngine` → `["qt", "web", "engine"]`）。
   - **严格防叠加与总分封顶**：
     - 仅当原始 `term` 可切分为 ≥2 个有效子词（长度 ≥2）时启用；每个子词仍受 `_too_generic` 的 `icf_floor` 过滤，防止 `get`/`set`/`base` 等泛词片混入。
     - **不覆盖/不叠加已有精确命中**：若该原始 `term` 的 `exact` / `normalized` / `expansion` 路径已经命中某个 `(symbol_id, field)`，则对该 `(symbol_id, field)` **不再产出该 `term` 的 `subtoken` 命中**。
     - **多子词整体贡献封顶**：当同一原始 `term` 通过多个子词命中同一个 `(symbol_id, field)`（例如 `container` 字段同时命中 `play` 和 `iterator`）时，在单 `term` 级别合并其子词得分并强制施加封顶（例如封顶系数 `SUBTOKEN_CAP = 0.65`，严格低于单次 `exact=1.0`），避免多子词累积反超精确命中。

---

## P1：扩充高价值算子与增强路径过滤

### P1-1：新增软加权算子 `boost` 与公开图连贯算子 `cohere`

#### 设计方案
1. **新增 `boost(base, signal, *, factor=0.5, label="") -> Frag`**：
   - **节点集契约**：返回 `Frag` 的节点集合严格等于 `base.nodes`（绝不引入 `signal` 独有节点，也绝不因交集为空而丢失 `base`）。
   - **参数校验**：`factor` 必须为有限正数（`math.isfinite(factor) and factor > 0`，否则抛 `ValueError`）。
   - **防撞计分通道**：由于 `Evidence.scores` 中同名 `unit` 的 `COMBINED` 会覆盖普通 `UnitHit`，`boost` 写入专属隔离通道（如 `unit = f"boost:{label}"`；`label` 为空时基于 `base` 已有 `boost:` 通道数自动生成不冲突名 `boost:#1`、`boost:#2`，确保不与任何 `eval_unit` 的 `unit` 撞名，且多次 `boost` 调用清晰累加而不互相覆盖）。
   - **得分归一化与封顶**：
     - 对同时出现在 `base.nodes` 与 `signal.nodes` 的每个 `sid`，设 `base_score = score_of(base, sid)`，`sig_score = score_of(signal, sid)`；
     - 若 `signal` 带有效分（如 `match`/`eval_unit` 结果），取 `sig_max = max(score_of(signal, s) for s in signal.nodes)`，归一化为 `ratio = sig_score / sig_max`（∈ `(0, 1]`），追加增量 `delta = min(base_score * factor * ratio, base_score * MAX_BOOST_RATIO)`；
     - 若 `signal` 为纯结构无分集合（如 `reach` 结果，`sig_score == 0`），按 `base_score` 比例追加 `delta = min(base_score * factor, base_score * MAX_BOOST_RATIO)`（建议默认 `MAX_BOOST_RATIO = 1.0`，保证提权有界，不因外部高分冲垮主锚点排序）。
   - **Prompt 中的使用边界**：明确告知模型——**同一目标的辅助约束或图邻近信号用 `boost`**；**需要分别返回答案的多个独立目标仍用 `|`**（因为 `boost` 不会把 `base` 中缺失的 `signal` 节点召回进来）。
2. **公开 `cohere(frag, ctx, *, seeds=20, boost=0.6, edge=("calls", "contains"), hops=(1, 2)) -> Frag`**：
   - 将 `codesense/search.py::_cohere` 抽离为公开 QL 算子放入 `codesense/ql/operators/`，`_lexical` 直接复用，同时加入 `script.py::OPERATOR_NAMES` 与 `_namespace`（默认绑定 `ctx`）。
   - 保持与旧 `_cohere` 数值等价（同样使用独立 `"coherence"` 通道），在 `OPERATOR_SPEC` 中说明适合在宽召回后、`top()` 前提升局部图聚簇节点。

---

### P1-2：增强 `only(..., file=...)` 与可选低权重 `IndexField.PATH`

#### 设计方案
1. **增强 `only(..., file=...)`（零索引重建成本）**：
   - 明确前提：`only(file=...)` 是**收窄过滤器**，只过滤已在 `Frag` 中的候选，不能召回原本未进入 `Frag` 的目标。
   - 简洁清晰的匹配规则（统一归一化为 POSIX `/`）：
     - 模式包含 `*` 或 `?`：使用 `fnmatch.fnmatchcase` 做 glob 匹配（如 `file="*meraki*"`、`file="qutebrowser/misc/*.py"`）；
     - 模式以 `/` 结尾：按目录前缀匹配（如 `file="openlibrary/catalog/marc/"`）；
     - 其余情况：精确相对路径匹配，或匹配路径中的完整路径段/子串（优先完整相等，不强求模型背出全部顶层目录前缀）。
2. **可选子项（单独消融后决定是否启用）：索引侧低权重 `IndexField.PATH`**：
   - 在 `codesense/ql/fields.py` 增加 `IndexField.PATH = "path"`，默认权重设低值（如 `0.25–0.35`，低于 `container=0.5`）。
   - 在 `postings.py::declaration_terms` 中对 `declaration.file` 去扩展名后切分路径段并过滤高频通用目录词（`lib`、`src`、`pkg`、`__init__`），写入 `path` 字段。
   - 仅当在 `taskflow_python` 与 `open_swe_traces` 上验证 `file_recall` / `MRR` 净增益且不明显拉低 `function_precision` 时才默认开启。

---

## P2：运行期修复与按能力裁剪 Prompt

### P2-1：运行期 `empty Frag` / `TypeError` 的 1 次轻量 Repair

#### 设计方案
1. **`ScriptError` 结构化分类**：
   - 为 `codesense/ql/script.py::ScriptError` 增加 `kind: str = "runtime"` 属性（取值 `"syntax"`、`"validation"`、`"budget"`、`"runtime"`），`_BudgetExceeded` 转换时显式标为 `kind="budget"`，让上层无需解析错误字符串即可准确排除死循环/预算耗尽。
2. **诚实的算子执行轨迹采集**：
   - 在 `_codegen` 中利用 `_traced_operator` 包装记录本次执行的前 20 条**算子调用**（算子名、输入节点数、输出节点数，如 `1. match('elf') -> 12 nodes`、`2. only(kind='function') -> 0 nodes`）。
   - 不在 `Frag.__and__` 等底层二元运算符中侵入式埋状态；仅汇报已观测到的算子调用轨迹 + 最终为空/运行期异常信息。
3. **限定触发条件**：
   - **仅当 `judge=False`**（绝不重复触发付费 `intent`）、异常不是 `kind="budget"`、且剩余 `max_codegen_repairs` 预算未耗尽时，将运行期诊断 + 算子轨迹发给 `generator.repair(...)` 进行最多 1 次修复；修复后仍走同一静态校验与执行流程。

---

### P2-2：按 adapter 能力动态裁剪 `OPERATOR_SPEC` 与补齐正反范式

#### 设计方案
1. **按 adapter 实际能力组装语言段落**（修正 Python 边清单）：
   - 依据已索引语言对应的 adapter 能力声明（而非手工猜测）输出可用边与类型说明：
     - **Python**：可用边包含 `calls`、`contains`、`references`、`imports`、`in_file`、`extends`、**`overrides`**（`codesense/lang/python/relations.py` 已产出直接覆写边）；不注入 Java 专属的 `implements`、`interface`/`record`/`enum`、`PageRequest` 示例。
     - **Java**（或未指定语言时）：保留 `implements`、`interface`/`record`/`enum`、`PageRequest` 说明。
2. **补充 1 段对应语言的极简范例与反模式**：
   - 展示 `match` + `boost` / `project` + `cohere` + `top` 的标准 8–12 行写法；
   - 明确区分场景：同一目标的补充约束用 `boost`（不丢召回、不淹没主锚点），多个需分别返回的独立概念用 `|` 并为高辨识度主概念赋更高权重。

---

## 分阶段实施与验收口径

按以下 4 个阶段小步推进，**每阶段验收均须分开报告 `primary` 指标、最终（含 backfill）指标、降级率与耗时/调用次数**，避免将 `lexical backfill` 的救援收益误算为脚本优化收益：

1. **阶段 0（Phase 0：可复现基准与调试工具）**
   - 落地 `planned` 持久化 `QueryUnderstanding` + `evaluation/script_replay.py` + `scripts/replay_script.py`。
   - 验收：单测覆盖 `planned` 成功/降级均保存 `understanding`、导出两个 `.py` 文件可直接执行且零 LLM 调用、批量重放与原报告指标一致（含降级条目与 `ultra-codegen` 的 `understanding.targets`）。
   - 用既有 12-03 报告建立固定脚本重放基线（先补齐 `openlibrary-115079a6` 本地 clone 以恢复完整 16/16 样本）。
2. **阶段 1（P0-1 + P0-2：脚本可靠性与语言契约修正）**
   - 落地 `match`（防撞自动命名）、`_namespace` 默认 `ctx`、构造器归一化、完整签名、`languages.py` 拆分、全局契约 `kind` 静态校验、`compiler.py` `targets` 边界。
   - 验收：全套单测 + `ruff check .` / `ruff format --check .` / `pytest`；在 `taskflow_python`（16 题）与 `open_swe_traces`（12 题）上重点观测 **静态报错率、repair 次数、Python method 误滤消除**。
3. **阶段 2（P0-3 + P1-1 + P1-2 的 `only(file=...)`：召回与排序提升）**
   - 分步验证：先独立验证 P0-3 机制 A（私有名去下划线规范化），再独立验证 P0-3 机制 B（复合词子词回退与封顶），覆盖 `lexical` / `planned` / `codegen` / `ultra-codegen` 全路线回归；随后接入 `boost`、`cohere` 与 `only(file=...)`。
   - 验收：先用阶段 0 的固定脚本重放验证 `TermResolver` 净增益，再跑实时生成验证 `boost` / `cohere` 对 `primary` 与最终 Recall/MRR 的提升。
4. **阶段 3（P2-1 + P2-2 + 可选 `IndexField.PATH`）**
   - 落地 `ScriptError.kind`、运行期轻量 Repair 与按能力裁剪的 `OPERATOR_SPEC`。
   - 对 `IndexField.PATH` 单独做开关消融，确认净增益后再决定是否默认启用。
