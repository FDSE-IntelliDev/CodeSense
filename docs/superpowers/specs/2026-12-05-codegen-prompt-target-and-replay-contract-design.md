# Codegen / Ultra-Codegen 候选集语义、过度过滤与 Target / 重放契约优化设计

日期：2026-12-05。状态：已吸纳反事实重放与评审意见定稿，待编写实施计划；尚未修改业务代码。

> 本文承接 [2026-12-04 Codegen / Ultra-Codegen 优化设计](2026-12-04-codegen-ql-optimization-design.md)，
> 聚焦 `outputs/taskflow_python/codesense-evaluation-1205.json` 在新版两阶段模糊语义 benchmark
>（`outputs/taskflow_python/codesense-task-query-1204.jsonl`）上暴露的**候选集缺失、过度过滤、
> Target 误判与离线重放契约一致性**四类问题；**排名退化**与 **Benchmark Gold 抽检**明确切分至后续独立阶段，不与本轮混改。

---

## 1. 背景与校准后的诊断证据

### 1.1 1204 vs 1205 指标校准

对比 `outputs/taskflow_python/codesense-evaluation-1204.json`（旧版 16 条 query）与
`outputs/taskflow_python/codesense-evaluation-1205.json`（新版 16 条 query，0 降级，`route_fidelity=1.0`）：

| 路线 | File Recall | File F1 | MRR | Function Recall | Class Recall | Class F1 |
| --- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`lexical`** | 63.02% → **76.04%** | 21.02% → 22.42% | 55.10% → 57.26% | 43.02% → 40.03% | 31.25% → **58.04%** | 28.57% → **41.39%** |
| **`planned`** | 59.90% → **82.81%** | 22.54% → 25.07% | 56.14% → **64.63%** | 15.56% → 25.07% | 43.75% → **6.25%** | 40.10% → **6.25%** |
| **`codegen`**（final） | 55.73% → 71.88% | 24.42% → 25.66% | 53.10% → 58.76% | 46.51% → **25.37%** | 37.50% → 37.50% | 32.29% → **16.22%** |
| **`ultra-codegen`**（final） | 54.69% → 60.42% | 20.69% → 23.50% | 48.44% → 56.89% | 27.78% → **23.44%** | 18.75% → **12.50%** | 13.96% → **11.11%** |

需要校准两项事实：
1. **新旧分数不能直接全部归因于检索代码变化**：两份 benchmark 仅 **10 个 `query_id` 相同**，平均 query 从 24.25 词缩短至 15.88 词，移除了 `prepare_multipart` 等答案级提示，同时函数 gold 从 38 个增至 48 个。在共同 10 条上做交叉评分（`codegen` Function Recall）：
   - 旧 hits × 旧 gold：**46.43%**；
   - 固定旧 hits × 新 gold：**37.26%**（说明 gold 变化解释了部分下降）；
   - 新 hits × 新 gold：**23.10%**（说明检索结果本身确实退化）。
2. **`lexical` 路线并非传统纯词形匹配**：`codesense/search.py::_lexical` 具备索引期向量/缩写扩展表与 `_cohere` 图连贯加权，且不做 `kind`/`file` 硬过滤；同时 `codegen` 的 `Class Recall` 未降（37.50% 持平），主要退化在 `Class F1` 与 `Function Recall`；`ultra-codegen` 的 Function F1 反而由 4.18% 升至 5.24%。

### 1.2 失败模式拆解（区分“候选缺失 / 过度过滤”与“排序失败”）

通过逐案检查 1205 脚本与本地固定脚本反事实重放，失败清晰分为两类：

| 类别 | 典型案例 | 实测证据 | 对应代码根因 |
| --- | --- | --- | --- |
| **A1. 窄锚点 + `boost` 导致候选缺失** | Case 14 (`ultra-codegen`)、Case 2/3 (`ultra-codegen`) | Case 14 主分支 `work/index/indexer` 的 369 个候选中无两个目标函数，而 3 个辅助分支中均有目标；`boost`/`cohere` 均不新增节点，目标始终无法进入结果。 | `codesense/llm/codegen.py` 唯一的 `_EXAMPLE` 为单窄锚点模板，诱导模型把核心领域词放入只加分不召回的 `boost` 分支。 |
| **A2. 对 `cohere` 语义的持续误解** | Case 0/2/3/6/7/12/13/14 脚本注释 | 多条脚本注释写 *"Cohere to expand to the containing module / capture the full extraction logic"*，误以为 `cohere` 会向候选集补充邻域节点。 | `OPERATOR_SPEC` 未明确声明 `cohere` 与 `boost` 一样只调分、不新增候选节点。 |
| **A3. `only(kind="callable")` 过度过滤误杀类** | Case 7 (`codegen`)、Case 12 (`codegen`) | 本地反事实移除 `only(kind="callable")` 后，Case 7 的 Class Recall 直接从 **0 → 1.0**（恢复 `DistributionInfo`）。 | `codegen.py` 第 2 条策略鼓励 *"then apply cheap kind/language filters"*，诱导探索题默认过滤掉类型声明。 |
| **A4. `file=` 误把主题当路径 / glob 写 `\|`** | Case 15 (`codegen`)、Case 9 (`codegen`) | Case 15 写 `only(anchor, file="*statusbar*")` 误删 `configtypes.py` 中的 `List`/`String`；Case 9 写 `file="lib/ansible/plugins/strategy/*\|lib/ansible/executor/*"`，而 `fnmatch` 不支持 `\|`，静默匹配 0 文件。 | `OPERATOR_SPEC` 未禁止把组件主题当作文件路径限制，也未说明多路径须传序列而非 `\|` 拼接字符串。 |
| **A5. `targets` 误判 + 离线重放契约漂移** | Case 0 (`ultra-codegen`)、Case 13 (`planned`/`ultra-codegen`)、Case 3 (`planned`/`ultra-codegen`) | Case 0/13 误判 `targets=["file"]`，`_enforce_target` 与脚本把结果全投影成 `file`，导致 Function/Class Recall 归零；Case 3 误判 `["function", "method"]` 滤掉类。且 `evaluation/script_replay.py:136-143` 直接读原始 `understanding.result.targets`，若只加在线护栏会导致在线与离线重放不一致。 | `compiler.py` Prompt 对返回对象类型限定仍不够清晰；`understanding` 记录缺少 `effective_targets` / `target_adjustments`。 |
| **B. 候选存在但排序跌出 Top 20（排名失败）** | Case 12 (`codegen`) | 本地重放显示最初 264 个候选已含 `Versions` 和 `_find_versions`；移除 `callable` 过滤后指标仍全为 **0**，说明 `_find_versions` 虽在 169 个候选中，但被最终 Top 20 排序淘汰。 | 通用词权重、辅助 `boost` 或 `cohere` 抬高了无关候选。**属于独立排序问题，留待下一阶段单独优化。** |

> **关键边界**：即使采用宽底盘使候选集覆盖 `lexical` 的候选，**也不保证 Top-20 最终指标不低于 `lexical`**（Top-20 排序仍可能更差，且当脚本已返回 20 条错误结果时，`search.py:695` 的 `lexical` backfill 不会触发）。

---

## 2. 目标与非目标

### 本轮目标（Stage A）

1. **修正脚本候选集与算子语义**：明确 `boost` / `cohere` 不新增节点；在多概念探索题中使用宽底盘（加权 `match({...})` 或 `|` 合并后再 `boost`/`cohere`），并修正窄锚点在关系投影场景下的前提。
2. **消除过度过滤与非法 `file=` 写法**：取消探索题默认加 `only(kind="callable")` 的诱导；禁止把组件主题自动当成 `file=` 路径限制；明确多路径传序列、glob 不支持 `|`。
3. **收紧 `targets` 契约并统一在线与离线重放**：以“是否明确限定返回对象类型”为判断准则，不按 `How/Where` 开头一刀切，也不把 `_query_target` 当成所有合法文件问法的完整白名单；将 `effective_targets` 与 `target_adjustments` 持久化到 `understanding` 记录并同步至 `evaluation/script_replay.py`。
4. **支持干净消融归因**：冻结 1205 的 query、gold 与本地索引，可独立验证“仅 Prompt”“仅 Target/重放契约”“两者结合”的真实收益。

### 非目标（明确延后）

- **不改动 `codesense/ql/` 内核与索引格式**：保持 `FORMAT_VERSION` 与 `tests/contract/test_ql_isolation.py` 零变动。
- **不在本轮改造排序公式（Stage B）**：类似 Case 12 的“候选存在但排名靠后”问题，待 Stage A 消融完成后再单独针对词项权重、`boost` 系数与 `cohere` 展开分析。
- **不在本轮修改 1205 Benchmark / Gold**：Case 3 中 `NotInModeError`、`UnavailableError` 等与查询弱相关的 gold 记入后续 benchmark 抽检清单，验证期间严格冻结数据集，避免混淆数据集变动与检索策略收益。

---

## 3. 详细设计

### 3.1 `codesense/llm/codegen.py`：候选集语义、宽底盘范式与过滤约束

修改 `_BASE_OPERATOR_SPEC`、`_EXAMPLE`、`PROMPT` 以及 `_generation_prompt` 的 `ultra-codegen` 提示段：

1. **明确 `boost` 与 `cohere` 仅调分、不新增候选（`_BASE_OPERATOR_SPEC`）**：
   - 在 `cohere` 说明与 `Key semantics` 中显式写出：
     > `boost` and `cohere` only reweight existing candidates in the input fragment; neither adds missing nodes. Obtain missing candidates via additional `match`, `project`, or `|` union before weighting.
2. **修正锚点与宽底盘策略（`Key semantics` & `Search strategy`）**：
   - 区分两类构造策略：
     - **多概念 / 机制探索查询**：不要把多个同等核心的领域概念硬挑一个当窄锚点而把其余放进 `boost`。先构建宽召回底盘——将全部核心领域词放入加权 `match({...})`（高权重给高区分度专词，中低权重给动作/机制词），或对多个并列核心概念分别 `match` 后用 **`|` 合并**，再用辅助上下文或邻域做 `boost` 和 `cohere`。禁止把最核心的领域专词放进辅助分支而拿通用词（如 `work`、`index`、`parse`）当主底盘。
     - **含精确符号/实体的查询**：即使查询给出精确符号，若要求返回该符号的调用方、消费者或实现类，仍须通过 `project` 投影到正确的结果端，不要停留在源符号本身。
3. **替换 `_EXAMPLE` 为两个简短虚构范式**：
   - **范式 A（多概念探索：加权宽底盘 + 邻域 `boost`）**：
     ```python
     base = match(
         {"cache": 1.0, "evict": 0.9, "watermark": 0.9, "buffer": 0.8, "write": 0.6},
         concept="buffer cache eviction and write handling",
     )
     aux = match(["flush", "watermark", "limit"], concept="eviction trigger")
     weighted = boost(base, reach(aux, edge="calls", direction="any", hops=(1, 2)), label="trigger")
     candidates = cohere(weighted)
     answer = top(candidates, 20)
     ```
   - **范式 B（并列组件 / 明确关系投影：先 `|` 合并或 `project` 再 `cohere`）**：
     ```python
     producer = match(["dispatch", "queue", "schedule"], concept="task dispatch")
     consumer = match(["worker", "retry", "backoff"], concept="worker retry handling")
     candidates = cohere(producer | consumer)
     answer = top(candidates, 20)
     ```
4. **补充 `ultra-codegen` 注入提示（`_generation_prompt`）**：
   - 当 `understanding` 非空时补充指导：若 `understanding.units` 包含多个并列核心语义单元且没有明确的 `relations` 将其串联，应优先以 `|` 合并主要单元作为底盘，不要随意仅留一个单元作主锚点而把其他核心单元降格为 `boost`。
5. **改写 `kind=` 与 `file=` 过滤约束（`_BASE_OPERATOR_SPEC` & `Search strategy`）**：
   - **`kind=` 克制规则**：将原 *"then apply cheap kind/language filters"* 改为默认不加 `only(kind=...)`；仅当查询明确限定返回对象类型时使用单类 `kind`（或 `kind="callable"` / `kind="type"`）。若只是为了去掉变量/常量噪声且答案可能同时包含函数与类型声明（如配置/状态/数据模型类），优先使用 `only(candidates, kind=("callable", "type"))`，不要单用 `kind="callable"` 切掉类。
   - **`file=` 两条硬约束**：
     1. 仅当查询明确指定文件路径、文件名或目录范围时使用 `file=`；**禁止**把功能或组件主题（如 statusbar、cache）自动转成 `only(..., file="*statusbar*")`，以免删掉定义在通用配置/工具文件中的相关声明；
     2. 匹配多个路径模式时必须传入序列，例如 `file=("lib/pkg/a/*", "lib/pkg/b/*")`；glob 仅支持 `*` 与 `?`，**不支持**用 `|` 在单个字符串中拼接多个模式。

### 3.2 `codesense/llm/compiler.py`：基于“是否明确限定返回对象类型”的 `targets` 规则

更新 `PROMPT` 的 `Targets` 段落，严格遵循三条原则（不按 `How`/`Where` 开头一刀切）：
1. 仅当查询**明确限定了要返回的代码对象类型**时才设置非空 `targets`；否则返回 `[]`。
2. 不能仅凭“所描述的行为看起来由函数/方法实现”就设置 `["function", "method"]`；许多行为、配置、状态或格式查询同样涉及类或数据结构定义，未明确要求函数/方法时返回 `[]`。
3. 仅当查询明确要求返回**文件本身**（如询问哪些文件、列出/查找符合条件的文件）时才设置 `["file"]`；询问某职责或定义在何处实现、涉及哪个模块或跨哪些组件消费，指向的是代码声明而非文件对象，应返回 `[]`。

### 3.3 `codesense/search.py`：保守 Target 护栏与 `understanding` 审计契约

1. **优先级契约**：
   - 调用方显式传入的 `target`（`target_was_explicit == True`）始终最高优先级，护栏永不覆盖显式调用参数。
2. **保守的必要条件护栏 `_guard_inferred_target`**：
   - **不把 `_query_target(query)` 当作所有合法文件表达的完整白名单**，避免误杀合法的自然语言文件改写（如 *"Show every Python file that..."*、*"What source files touch..."*）。
   - 新增确定性函数：
     ```python
     _FILE_MENTION = re.compile(r"\bfiles?\b|文件", re.IGNORECASE)

     def _guard_inferred_target(
         query: str, inferred: tuple[str, ...]
     ) -> tuple[tuple[str, ...], tuple[str, ...]]:
     ```
     - 规则：仅当 `"file"` 出现在模型推断的 `inferred` 中，**且** `query` 原文完全不包含 `_FILE_MENTION`（连 `file`/`files`/`文件` 字样都未出现，如 Case 0、Case 13）时，从 `inferred` 中剥离 `"file"`，并产出校正原因 `"dropped ungrounded file target (query does not mention files)"`。
     - 其他所有情况原样放行 `inferred`（包括模型合理识别的自然语言文件请求，以及模型显式返回的 `()`）。
3. **持久化 `effective_targets` 与 `target_adjustments`**：
   - 在 `planned` 与 `ultra-codegen` 完成 `_understand_query` 后，将校正结果统一写入 `understanding_record`（无论是否发生校正，只要 `status == "completed"` 均写入，确保字段存在即可权威判定）：
     ```json
     {
       "status": "completed",
       "elapsed": 1.23,
       "result": { "...原始模型 JSON，完整保留用于审计..." },
       "effective_targets": [],
       "target_adjustments": ["dropped ungrounded file target (query does not mention files)"]
     }
     ```
   - 当 `target_was_explicit == True` 时，`effective_targets` 记录最终生效的调用方 `target`（并记录 `"overridden by caller explicit target"`，或记录路线实际采用的 target 列表）。
   - 对于 `ultra-codegen`：传给 `ScriptGenerator` 的 `understanding` 使用校正后的 `targets` 副本（`understood.model_copy(update={"targets": list(effective_targets)})`），防止脚本生成器看到原始错误的 `["file"]` 而继续写出 `project(..., edge="in_file") + only(..., kind="file")`；同时 `understanding_record["result"]` 仍完整保留原始模型输出。
   - 若发生校正，向路线 `notes` 追加对应 `target_adjustments` 条目，方便日志与 viewer 直接定位。

### 3.4 `evaluation/script_replay.py`：同步离线重放契约

修改 `finalize_replay`（第 135–143 行，同时被 `replay_evaluation` 与 `export_debug_scripts` 复用）：

```python
if route == "ultra-codegen" and isinstance(understanding, Mapping):
    if isinstance(understanding.get("effective_targets"), list):
        hint = normalise_target(understanding["effective_targets"])
    elif isinstance(understood := understanding.get("result"), Mapping) and "targets" in understood:
        hint = normalise_target(understood["targets"])
    else:
        hint = None
```

- **向后兼容**：
  - 新报告始终优先读取 `understanding["effective_targets"]`（包括显式 `[]`，语义与在线完全一致）；
  - 历史旧报告（如 1204、1205）缺 `effective_targets` 时自动回退到 `understanding["result"]["targets"]`，不破坏历史重放行为。
- 导出调试脚本（`export_debug_scripts`）通过 `ReplayTarget.understanding` 透传完整记录，无需额外更改脚本模板即可保持与在线一致。

---

## 4. 改动文件清单

| 文件 | 改动摘要 |
| --- | --- |
| `codesense/llm/codegen.py` | 补齐 `boost`/`cohere` 只调分不新增候选说明；更新宽底盘策略与两组虚构 `_EXAMPLE`；增加 `ultra-codegen` 多 unit 合并提示；改写 `kind=` 克制规则与 `file=` 两条约束。 |
| `codesense/llm/compiler.py` | 按“是否明确限定返回对象类型”收紧 `targets` 规则（禁止无根据 `file` 与默认 `callable`）。 |
| `codesense/search.py` | 新增 `_guard_inferred_target`；在 `planned` 与 `ultra-codegen` 写入 `understanding["effective_targets"]` 和 `understanding["target_adjustments"]`；`ultra-codegen` 向脚本生成器传递校正后的 `targets` 副本。 |
| `evaluation/script_replay.py` | `finalize_replay` 优先读取 `understanding["effective_targets"]`，旧报告缺字段时回退 `result["targets"]`。 |
| `tests/unit/test_codegen.py`、`tests/unit/test_compiler.py`、`tests/unit/test_search.py`、`tests/unit/evaluation/test_script_replay.py` | 补齐 Prompt 契约、护栏、审计字段与离线重放优先级单测。 |

---

## 5. 验证与消融方案

### 5.1 自动化测试与门禁

1. **`tests/unit/test_search.py`**：
   - `ultra-codegen` 与 `planned` 在 query 不含 `file/files/文件` 且模型误返 `targets=["file"]` 时，`effective_targets == []`、`target_adjustments` 非空、原始 `result["targets"] == ["file"]` 保留，且 `ScriptGenerator` 收到的 `understanding.targets == []`；
   - query 包含自然语言文件问法（如 `"Show every Python file that loads settings"`）且模型返 `["file"]` 时，护栏放行，`effective_targets == ["file"]`、`target_adjustments == []`；
   - 调用方显式传 `target=("file",)` 时，即使 query 不含 `file` 也严格保留调用方目标。
2. **`tests/unit/evaluation/test_script_replay.py`**：
   - `finalize_replay` 与 `export_debug_scripts` 在 `understanding` 同时含 `result.targets=["file"]` 与 `effective_targets=[]` 时，严格按 `effective_targets=[]` 执行，不投影成 `file` 节点；
   - 历史报告不含 `effective_targets` 时，继续回退读取 `result["targets"]`。
3. **`tests/unit/test_codegen.py` / `tests/unit/test_compiler.py`**：
   - 校验 Prompt 包含关键契约句（`cohere`/`boost` 不新增候选、多路径传序列且不支持 `|`、不默认 `only(kind="callable")`、按显式返回对象类型设 `targets`）。
4. 全量门禁：`ruff check .`、`ruff format --check .`、`pytest`（含 `tests/contract/test_ql_isolation.py`）。

### 5.2 冻结数据集消融实验（手工实跑）

**严格冻结** `outputs/taskflow_python/codesense-task-query-1204.jsonl`（16 条 query、gold 不变）与当前本地索引，分三组对照运行 `scripts/evaluation.py`（分别保存独立报告文件，不覆盖 1205）：

| 对照组 | 变量 | 重点观测点 |
| --- | --- | --- |
| **Baseline** | 现有 `codesense-evaluation-1205.json` | 原始基线 |
| **Exp A（仅 Prompt）** | 仅启用 §3.1（`codegen.py`） | Case 2/3/14 候选缺失是否改善；Case 7/9/15 过度过滤与 `file=` 错误是否消除；`codegen` primary 与 final 指标变化 |
| **Exp B（仅 Target + 重放契约）** | 仅启用 §3.2–§3.4（`compiler.py` + `search.py` + `script_replay.py`） | Case 0/3/13 的 `planned`、`ultra-codegen` 是否恢复 Function/Class 召回；离线 `replay_evaluation` 与在线报告数值严格一致 |
| **Exp C（两者结合）** | §3.1–§3.4 全开 | 四路线 `primary`、`final`、降级率及耗时全量对比；确认剩余失败是否收敛到 Case 12 类“候选存在但排名靠后”问题，为 Stage B 排序优化提供干净输入 |

---

## 6. 后续阶段预留（不在本轮实现）

1. **Stage B：排名退化专项诊断与优化**
   基于 Exp C 的报告，使用 `evaluation/script_replay.py` 批量排查“目标已在候选池中但被挤出 Top 20”的案例（如 Case 12），评估词项权重分布、辅助 `boost` 强度与 `cohere` 种子噪声放大效应。
2. **Benchmark Gold 抽检（独立任务）**
   针对新 benchmark 中如 Case 3 的 `NotInModeError` / `UnavailableError` 等“同文件读到但与 query 职责弱相关”的 gold，单独复核答案监督归属规则，不与检索优化消融混改。
