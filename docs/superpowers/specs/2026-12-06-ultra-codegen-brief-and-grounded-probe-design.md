# Stage C：`ultra-codegen` 两阶段解耦与确定性索引探测（Retrieval Brief + Grounded Probe）设计

日期：2026-12-06。状态：已吸纳 6 项评审意见定稿，配套实施计划见 [2026-12-06-ultra-codegen-brief-and-grounded-probe.md](../plans/2026-12-06-ultra-codegen-brief-and-grounded-probe.md)；Phase 1 代码与离线验证已完成，审查发现已修复；Phase 2 真实模型在线验收待手工触发。

> 本文承接 [Stage B 排序校准设计](2026-12-06-stage-b-ranking-and-cross-language-cohere-design.md) 与
> [Stage B 收尾设计](2026-12-06-within-unit-dedup-and-planned-alignment-design.md)，基于在线报告
> `outputs/taskflow_python/codesense-evaluation-1206-2.json` 的逐题诊断提出 `ultra-codegen` 架构升级方案。
> 底层打分内核（Stage B + 单 satisfier 去重 + 四路统一）已收口定型，**本轮不再微调任何排序权重**，转而通过**解耦 Step 1 语义简报 + 引入零 LLM 确定性索引/图探测反馈**，在合理 Prompt 长度下向 Step 2 提供高信息密度的项目证据，让 `ultra-codegen` 的两步 LLM 真正相辅相成。

---

## 1. 背景与 `1206-2` 诊断证据

在冻结 16 条探索 benchmark（`outputs/taskflow_python/codesense-task-query-1204.jsonl`）与固定模型 `qwen3.7-plus` 上，`1206-2` 四路整体表现如下：

| 路线（`1206-2`） | File@20 | MRR | Fn@5 | Fn@10 | Fn@20 | Fn F1 | Cls@20 | Cls F1 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **`lexical`** | 78.12% | 66.15% | 25.37% | **41.37%** | **47.62%** | **10.11%** | **53.57%** | 32.88% |
| **`planned`** | 62.50% | 58.16% | 13.39% | 22.10% | 29.61% | 8.23% | 20.54% | 20.62% |
| **`codegen`** | 81.77% | 60.41% | 15.62% | 33.85% | 45.16% | 9.13% | 43.75% | 32.08% |
| **`ultra-codegen`** | **82.29%** | **76.15%** | **25.37%** | 33.56% | 39.81% | 9.47% | 51.79% | **35.52%** |

`ultra-codegen` 已在 `File@20`（+4.17 pp）、`MRR`（+10.00 pp）、`ClsF1`（+2.64 pp）反超新版 `lexical`，`Fn@5` 持平，`Cls@20` 仅差 1.78 pp。但当前 `ultra-codegen` 仍直接复用为 `planned` 设计的 `QueryUnderstanding` 并把原始 JSON 盲塞进脚本生成 Prompt，暴露出 **4 类架构级瓶颈**：

| 编号 | 瓶颈 | `1206-2` 真实证据 | 根因 |
| --- | --- | --- | --- |
| **G1** | **Step 1 输出非原子短语词，绕过前缀扩展** | **Case 1**（`ultra-codegen Fn@20=0%` vs `lexical`/`codegen 100%`，单题拖累整体 `-6.25 pp`）：Step 1 抽出 `"personal-name"`、`"alternate-script"`、`"subfield 6"`，Step 2 原样写进 `match()`，跌入 `subtoken_fallback` 跳过 `personal → person` 扩展，直接丢掉 `read_author_person`。 | `QueryUnderstanding` 未禁止连字符/空格短语词项，也没有索引命中反馈提示该词已退化。 |
| **G2** | **盲写词表存在项目命名鸿沟，无法看到索引中的图关系证据** | **Case 15**（`ultra-codegen Fn@20=0%` vs `lexical 50%`，拖累 `-3.13 pp`）：query 写 `"rendered"`，Step 1 只给 `["render"]` 命中大量 `jinja/webview`，而项目真实方法是 `StatusBar._draw_widgets`；**Case 12**（四路 `Fn/Cls=0%`）：**已观测索引事实**显示 `qutebrowser/utils/version.py::from_elf` 在索引中存在指向 `qutebrowser/misc/elf.py::Versions` 的 `references` 边（但无直接 `calls → _find_versions` 边），盲写词表无法利用该图关系。 | CodeSense 运行时已在内存中持有完整 `EvalContext`（符号、倒排、扩展、图边），却在 Step 1 与 Step 2 之间**完全没有探测索引**。 |
| **G3** | **无“返回主体（core）”与“背景限定（context）”角色区分** | **Case 8**（`ultra-codegen MRR=25%` vs `codegen 100%`）：Step 1 把外围消费组件 `utility/init/crash/reporting` 与核心实现同级拆出，Step 2 写成第 3 个平级 `|` unit，把 `report`/`_gather_crash_info` 抬到 `#1–#3` 压低 `distribution`；而 `codegen` 把消费背景放进 `boost` 即拿到 `MRR=100%`。 | `SemanticUnit` 没有相对于“返回答案主体”的 `core` / `context` 角色区分，也没向 Step 2 暴露 `init`/`utils` 的极高有效覆盖率。 |
| **G4** | **偶发遗漏 query 原词或截断臆造词根** | 此前 **Case 5** `prioritized → priority / priorit` 丢 `PrioritizedISBN`，**Case 9** 丢 `states` 错失 `HostState`，**Case 10** 丢 `record` 错失 `expand_record`。 | Step 1 与 Step 2 均无确定性校验机制提示“哪些 query 原词在索引里有高区分度有效命中却被漏掉了”。 |

---

## 2. 目标与非目标

### 本轮目标（Stage C）
1. **将 `ultra-codegen` 的 Step 1 从 `planned` 的 `QueryUnderstanding` 解耦**，引入面向脚本合成的精简结构化契约 **`RetrievalBrief`**（显式区分 `intent_kind`、相对于返回主体的 `core` vs `context` 角色，并强制原子词项规范化）。
2. **引入纯标准库确定性中间层 `GroundedProbe`（`codesense/ql/probe.py`）**：在 Step 1 与 Step 2 之间探测真实索引与 1-hop 图关系证据，**严格按与 `match()` 一致的过滤口径计算统计量**（`raw_df`、`eligible_df`、`eligible_icf`），在合理的 Prompt 长度与防爆上限内向 Step 2 提供高信息密度证据。
3. **升级 Step 2 的 Grounded Script Synthesis 提示（仅作用于 `ultra-codegen`）**：指导模型基于 Probe 事实剔除 `miss`/低区分度泛词、按返回主体（`core`）与背景限定（`context`）分层组合，并结合索引中的图关系证据编写 `project(...)`。
4. **明确健壮回退与可观测审计**：
   - 保持 `planned` 与普通 `codegen` 不变；
   - 明确 `Brief` 失败、Probe 异常、Probe 正常但零命中、Probe 截断四类独立状态与回退路径；
   - 持久化 `brief` + `probe` + 独立状态字段至 `understanding` 记录，保持 `evaluation/script_replay.py` 与 HTML viewer 100% 兼容。

### 非目标
- **不修改 Stage B 已定型的打分参数与去重内核**（`cohere_boost=0.20`、`dedup_cross_unit_terms=True`、`dedup_within_unit_terms=True`、`low_priority_kind_weight=0.5` 全部不动）。
- **不改索引格式（`FORMAT_VERSION`）**，不重建本地索引。
- **不引入语言分支特判或词表黑名单**（Probe 对 Python、Java、Go、C/C++、TypeScript、Rust 通用）。
- **不新增额外常规生成阶段**：正常路径包含 **2 个生成阶段（Step 1 Brief + Step 2 Synthesis）**；自动修复（`max_repairs`）与可选 `judge` 调用单独计数，完整保留既有自动修复能力。首次验收固定 `qwen3.7-plus` 控制变量，通过后再做强模型扩展对比。

---

## 3. 总体数据流与分层架构

```text
User Query + EvalContext (symbols / postings / expansion / edges)
   │
   ▼ [Stage 1 · codesense/llm/brief.py] RetrievalBriefExtractor (生成阶段 1，可选 ≤1 次 schema repair)
   │   输入：query + project + languages + top-K 项目高频词表（同既有预算）
   │   输出：RetrievalBrief（Strict JSON Schema，与 planned 解耦）
   │     · intent_kind: explore | locate_definition | trace_flow | find_callers_or_consumers | find_implementations
   │     · concepts: [{name, concept, role: core|context, terms: [{value, source, weight}]}]
   │     · relations: [{source, target, edges}]
   │     · targets: [TargetKind...]（经 _resolve_understanding_target 保守护栏校正）
   │     · criterion: str
   │   失败回退：降级普通 codegen（understanding.status="failed"）
   │
   ▼ [Stage 1.5 · codesense/ql/probe.py] probe_brief(probe_input, ctx, config) (零 LLM，纯标准库)
   │   1. Term Grounding 表（与 match() 同口径过滤）：raw_df / eligible_df / eligible_icf /
   │      各落地词 (target, reason, df, icf_ratio) / 高区分度代表符号（含完整相对路径）
   │      + 自动提示被 Brief 遗漏的高信号 query 原词（unlisted_query_terms）
   │   2. Concept 覆盖度 & Mini-Base 预览：按 concept 统计有效命中与 kind 分布；
   │      单 core 宽底盘 + cohere + Stage B rank_score 展示 Top-10 预览与 Top-20 kind 分布
   │   3. 1-Hop 索引图关系证据摘要：从 Mini-Base 选最多 5 个多样化锚点，有界扫描
   │      contains(父与子) / calls / references / extends / implements / overrides，
   │      保留 source、edge、direction、target（完整相对路径）、confidence
   │   异常回退：降级 Brief-only（保留已成功 Brief，probe_status="failed"，不污染 status）
   │   零命中：正常作为事实证据传给 Step 2（probe_status="completed", zero_hits=True）
   │
   ▼ [Stage 2 · codesense/llm/codegen.py] ScriptGenerator (生成阶段 2，保留既有静态/运行期 repair)
   │   仅 ultra-codegen 注入 Brief + Probe；普通 codegen 保持原样不变
   │
   ▼ [执行与排序 · codesense/search.py]
       validate_script → run_script → top(20) → _enforce_target → _rank → optional backfill
```

**分层合规性（`ARCHITECTURE.md`）**：
- `codesense/ql/probe.py` **仅依赖 Python 标准库与 `codesense/ql/` 内部模块**（接收纯标准库入参 `ProbeInput` / `ProbeConcept` / `ProbeTerm`，绝不导入 `pydantic` 或 `codesense.llm`），100% 通过 `tests/contract/test_ql_isolation.py`；
- `codesense/llm/brief.py` 与 `codesense/llm/schema.py` 负责 Pydantic Strict Schema、Prompt 与 LLM 调用；
- `codesense/search.py` 负责编排 `Brief → Target Guard → Probe → ScriptGenerator`，并记录 `understanding_record` 与进度事件。

---

## 4. 详细设计

### 4.1 Step 1：`RetrievalBrief` Schema 与原子词项规范（`codesense/llm/schema.py` & `codesense/llm/brief.py`）

#### 4.1.1 Schema 定义（Strict Structured Outputs）
复用 `codesense/llm/schema.py` 既有 `_StrictModel`、`TermSource`、`TargetKind`、`RelationKind`、`EndpointKind`、`RelationEndpoint`、`QueryRelation`，新增：

```python
class IntentKind(str, Enum):
    EXPLORE = "explore"
    LOCATE_DEFINITION = "locate_definition"
    TRACE_FLOW = "trace_flow"
    FIND_CALLERS_OR_CONSUMERS = "find_callers_or_consumers"
    FIND_IMPLEMENTATIONS = "find_implementations"


class ConceptRole(str, Enum):
    CORE = "core"
    CONTEXT = "context"


class BriefTerm(_StrictModel):
    value: str = Field(min_length=1)
    source: TermSource
    weight: float = Field(ge=0.0, le=1.0)


class BriefConcept(_StrictModel):
    name: str = Field(min_length=1)
    concept: str = Field(min_length=1)
    role: ConceptRole
    terms: list[BriefTerm] = Field(min_length=1)


class RetrievalBrief(_StrictModel):
    intent_kind: IntentKind
    concepts: list[BriefConcept] = Field(min_length=1)
    relations: list[QueryRelation]
    targets: list[TargetKind]
    criterion: str = Field(min_length=1)
```

#### 4.1.2 `core` / `context` 角色定义（严格相对于“要返回什么”）
- **`core`**：直接构成**预期返回答案主体**的概念（或明确关系投影的结果端）。
  - 例 1（机制探索：“系统如何解析并表示版本信息”）：解析逻辑与版本表示数据结构均为 `core`。
  - 例 2（查调用方/消费方：“哪些组件调用或消费了 X”）：**调用方/消费方本身是返回主体，属于 `core`**，而 `X` 作为关系锚点配合 `relations`（`calls`/`references`）指向结果端，**绝不把“调用方/消费方”一刀切降为 `context`**。
  - 例 3（查实现类：“哪些类实现了接口 X”）：实现类属于 `core`，抽象接口 `X` 作为关系锚点通过 `implements`/`extends` 反向投影。
- **`context`**：仅用于限定范围、消歧、加权排序或作为非返回端锚点的**背景/辅助概念**（例如查询“X 的核心实现逻辑，及其在报错/初始化时的使用背景”中，外围报错/初始化背景属于 `context`）。

#### 4.1.3 确定性校验与原子词项规范化（`model_validator`）
1. **概念与关系校验**：
   - `concepts` 名称唯一；**必须至少包含 1 个 `role == ConceptRole.CORE` 的概念**；
   - `relations` 端点须引用已有 concept 名称，禁止自环，至多 1 个 `$result` 端点。
2. **原子词项规范化（根治 Case 1 连字符/空格短语失配）**：
   - 合法代码标识符（`value.isidentifier()`，如 `"PlayIterator"`、`"run_state"`、`"__init__"`）**原样保留**；
   - 含空白或连字符的短语（匹配 `[\s\-]+`，如 `"personal-name"`、`"alternate-script"`、`"subfield 6"`）按 `[\s\-]+` 拆分为原子词，保留长度 `>= 2` 的片段（继承原 `weight` 与 `source`），避免退化为 `subtoken_fallback` 而跳过前缀扩展；
   - 在每个 concept 内按 `value.casefold()` 去重，重复时保留最大 `weight`（同分优先 `literal > synonym > derived`）；拆分后若某 concept 无有效词则抛 `ValueError` 触发 schema repair。
   - 允许跨 concept 存在少量共享词（Stage B 跨单元去重已精确处理）。
3. **Target 规则与护栏不变**：
   - Prompt 复用 Stage A 的保守 `Targets` 规则；
   - 返回后经 `codesense/search.py::_resolve_understanding_target` 执行文件目标护栏并记录 `effective_targets` / `target_adjustments`。

---

### 4.2 Step 1.5：确定性索引与图探测 `GroundedProbe`（`codesense/ql/probe.py`）

#### 4.2.1 合理信息密度与防爆保护上限（`ProbeConfig`）
本阶段**以效果优先，不在 Prompt 长度上做过度严苛的窄截断**，目标是“以合理长度向 LLM 提供最完整的高价值索引/图证据”，同时设置明确的防爆与截断保护上限，并在触发时显式记录 `truncated=True` 与 `truncation_reasons`（**不做未实测的 `<10ms` / `<700 tokens` 硬声明，实际耗时与渲染长度由 Phase 2 实测上报**）：

```python
@dataclass(frozen=True, slots=True)
class ProbeConfig:
    max_brief_terms: int = 24                  # Brief 候选词上限
    max_unlisted_query_terms: int = 6          # 最多提示的被遗漏高信号 query 原词
    max_total_terms: int = 30                  # 总探测词数硬上限
    example_max_df: int = 60                   # 仅对 eligible_df <= 60 的词附符号样例
    example_min_icf: float = 0.40              # 仅对 eligible_icf >= 0.40 的词附符号样例
    max_examples_per_term: int = 3             # 每词最多 3 个代表符号
    max_base_candidates: int = 10              # Mini-Base 展示 Top-10 预览候选
    max_graph_anchors: int = 5                 # 图摘要最多选 5 个锚点
    max_edges_scanned_per_dir: int = 200       # 单锚点单方向边扫描硬上限（替代昂贵全量 degree()）
    max_neighbors_per_group: int = 4           # 单锚点每类边方向最多展示 4 个邻居
    max_total_neighbors: int = 32              # 全部锚点总邻居条目硬上限
    max_path_chars: int = 120                  # 保留完整相对路径，仅超长路径中段省略
    max_rendered_chars: int = 10_000           # 渲染总字符防爆上限（约 ~2,500 tokens；超限时按优先级截断并标 truncated=True）
```

纯标准库输入（由 `search.py` 从 `RetrievalBrief` 映射，保持 `codesense/ql/` 零 `pydantic` 依赖）：
- `ProbeTerm(value: str, weight: float, source: str = "literal")`
- `ProbeConcept(name: str, role: str, terms: tuple[ProbeTerm, ...])`
- `ProbeInput(query: str, concepts: tuple[ProbeConcept, ...], target: tuple[str, ...] = ())`

#### 4.2.2 与 `match()` 严格一致的统计口径与缓存复用
**核心正确性要求**：禁止把 `resolver.resolved_postings()` 的未过滤结果直接当作 `match()` 的有效命中统计，也禁止用单个落地词的 `max(icf_ratio)` 冒充整体区分度。

1. **共享单次 `TermResolver` 与 `collect_term_hits` 过滤口径**：
   - 在 `codesense/ql/satisfiers/base.py::collect_term_hits` 增加可选参数 `resolver: TermResolver | None = None`（默认 `None` 时内部新建，完全向后兼容）；
   - `probe_brief` 创建**唯一一个 `TermResolver(ctx)` 实例**，贯穿 Term Grounding、Concept 覆盖度统计与 Mini-Base 检索全过程，避免重复查盘与重复展开。
2. **区块 1：Term Grounding 表（`terms` + `unlisted_query_terms`）**
   - 对每个探测词（按 `core` 优先、权重降序去重，上限 `max_brief_terms`）：
     - **原始统计**：`raw_df = len({h.posting.symbol_id for h in resolver.resolved_postings(term.value)})`；
     - **真实检索口径统计**：按与 `collect_term_hits` 完全一致的过滤条件（`_too_generic(surface, info, ctx)` 与 `score = 0.5 * term.weight * surface.score * field_weight * info.icf_ratio >= ctx.min_hit_score`，同时尊重 `subtoken` 规则），计算：
       - `eligible_df`：真正能进入 `match()` 的去重符号数；
       - `eligible_icf`：按**有效符号覆盖率**计算整体区分度——当 `N = ctx.population > 1` 且 `eligible_df > 0` 时为 $\max\left(0.0, \frac{\ln(N / \text{eligible\_df})}{\ln(N)}\right)$，当 `eligible_df == 0` 时为 `0.0`；
       - `landed_surfaces`：每个有效落地词的明细 `(target, reason, df, icf_ratio)`（按 `icf_ratio` 降序）；
       - `status`：若 `eligible_df == 0` 为 `"miss"`（即使 `raw_df > 0`，并附注 `filtered_raw_df=raw_df` 让模型知道它因过泛被过滤！）；否则按最优有效命中原因归类为 `"exact"` / `"normalized"` / `"expanded"` / `"subtoken"`；
       - `selectivity`：严格基于 **`eligible_icf`**（绝非 `max(surface.icf_ratio)`）划分：`"miss"`（`eligible_df == 0`）、`"high"`（`>= 0.65`）、`"medium"`（`0.34 <= v < 0.65`）、`"generic"`（`< 0.34`）；
     - **代表符号样例**：仅当 `0 < eligible_df <= config.example_max_df` 且 `eligible_icf >= config.example_min_icf` 时，挑最多 `max_examples_per_term` 个符号（按字段优先级 `name > signature > doc`、非 `file`/`variable` 优先、再按 `symbol_id` 升序），保留**完整相对路径** `kind:name@relative/path.py`。
   - **被遗漏的高区分度 query 原词提示（`unlisted_query_terms`）**：
     - 纯标准库分词提取 `query` 的原子词（长度 `>= 2`，过滤常见英文停用词，排除已在 `terms` 中出现的 `casefold` 词）；
     - 以同一口径计算 `eligible_df` / `eligible_icf`，仅保留 `eligible_df > 0` 且 `eligible_icf >= config.example_min_icf` 的词，按 `-eligible_icf` 截断至 `max_unlisted_query_terms` 条（且总探测词数不超过 `max_total_terms`，超限时记录截断标记）。
     - **语义定位**：用于**提示并减少** Step 1 遗漏高区分度 query 原词（而非承诺在截断下绝对零遗漏）。

3. **区块 2：Concept 覆盖度 & Mini-Base 预览（`concepts` + `base_preview`）**
   - 对每个 `ProbeConcept`，复用同一 `resolver` 经 `collect_term_hits` 统计其去重有效命中总数与 `kind` 分布（不重复调用 `cohere`，零多余图遍历）；
   - 将所有 `role == "core"` 概念词合并为**单个加权宽底盘**（同词取最大权），复用同一 `resolver` 执行 1 次 `eval_unit` → `cohere(..., ctx)` → 按 Stage B `rank_score`（含 `dedup_cross_unit_terms` 与 `low_priority_kind_multipliers(ctx, target)`）排序：
     - 记录 `zero_hits: bool`（`len(base_frag) == 0`）、Top-20 的 `kind` 分布与 **Top-10 候选预览**（`rank, kind, name, full_relative_path, score, top_2_matched_terms`）。
     - 若 `base_preview` 仍为空但 `context` 概念有命中，清晰标出 `core_zero_hits=True` 供 Step 2 放宽底盘。

4. **区块 3：1-Hop 索引图关系证据摘要（`graph_digest`）**
   - **语义定位**：本区块呈现的是**索引中已提取的图关系证据**（静态分析/启发式边可能不完备，**缺边绝不代表代码中不存在关系**）。
   - **锚点选择（最多 `max_graph_anchors = 5` 个）**：从 Mini-Base Top-20 中按得分降序挑选，优先覆盖不同文件与不同 `kind`（跳过 `kind == "file"`）。
   - **有界 1-Hop 邻接扫描（不调用全量 `EdgeStore.degree()`）**：
     - 对每个锚点 `sid`，按边组调用 `ctx.edges.out_edges(sid, kinds=...)` 与 `ctx.edges.in_edges(sid, kinds=...)`；
     - 若返回的边列表长度超过 `config.max_edges_scanned_per_dir`，不展开全量邻居，记录该方向为 `hub_skipped(edge_count=len(edges))` 并置 `truncated=True`；
     - 覆盖的语言无关边组：
       - `contains`（`in` = 宿主类/容器；`out` = 类成员方法/子声明）
       - `calls`（`out` = 被调目标；`in` = 调用方）
       - `references`（`out` / `in`）
       - `hierarchy`：`extends` / `implements` / `overrides`（`out` / `in`，在 Java/TS/Python 面向对象代码上天然生效）
     - **单条证据字段（保留完整信息）**：
       - `source`（`kind:name@relative/path`）
       - `edge`（具体边类型，如 `"references"`、`"calls"`、`"contains"`）
       - `direction`（`"out"` 或 `"in"`，相对于锚点）
       - `target`（`kind:name@relative/path`，完整相对路径）
       - `confidence`（`edge.confidence`，保留 2 位小数）
       - `in_probe_pool`（目标是否已出现在 `core | context` 候选集中，用于优先排序）
     - 邻居排序优先级：`in_probe_pool` 优先 → `-confidence` → 声明类（`callable`/`type`）优先于 `variable`/`field`/`file` → `symbol_id` 升序；每组上限 `max_neighbors_per_group`，全部锚点累计上限 `max_total_neighbors`（触发时置 `truncated=True`）。
   - **实证样例校准**：
     - *已观测索引事实*：在 Case 12 中，`qutebrowser/utils/version.py::from_elf` 存在指向 `qutebrowser/misc/elf.py::Versions` 的 `references` 边，可由本区块直接呈现给 Step 2；索引中未观测到 `from_elf → _find_versions` 的直接 `calls` 边（再次印证“缺边不代表无关系”，Step 2 仍需保留宽词法或同文件 `contains` 视角）。
     - *一般机制示意*：在面向对象或模块化项目中，类锚点经 `contains(out)` 展示成员方法、方法锚点经 `contains(in)` 展示宿主类、接口锚点经 `implements(in)` 展示实现类。

5. **渲染与总字符上限保护（`ProbeReport.render_for_prompt()`）**：
   - 输出紧凑可读的结构化纯文本（无多余缩进 JSON 开销），按重要性分层渲染：`Term Grounding` → `Unlisted High-Signal Query Terms` → `Concept Coverage & Mini-Base Preview` → `Index Graph Relation Evidence`；
   - 若总长度超过 `config.max_rendered_chars`，按低优先级先裁减（先裁减多余图邻居与低分 Preview 尾项），并在末尾显式附加 `[Probe output truncated: ...]`，同时在结构化报告上标记 `truncated=True` 与 `truncation_reasons`。

---

### 4.3 Step 2：Grounded Script Synthesis 提示升级（`codesense/llm/codegen.py`）

- **普通 `codegen` 路线 100% 不变**：`brief=None, probe=None` 时 `_generation_prompt` 逐字保持既有内容。
- **`ultra-codegen` 路线（支持 `Brief-only` 与 `Brief + Probe` 两种模式）**：
  - 保留既有 `understanding: QueryUnderstandingResult | None = None` 兼容参数；新增可选参数 `brief: RetrievalBrief | None = None`、`probe: ProbeReport | None = None`（`ScriptGenerator.generate` 与 `ScriptGenerator.repair` 均完整透传）；
  - 注入的 Prompt 指导段聚焦 **5 条通用原则**：
    1. **以 Probe 真实检索口径为准**：剔除 `status=miss`（含 `raw_df > 0` 但 `eligible_df == 0`）的词；谨慎降权或移除 `selectivity=generic` 词；参考 `unlisted_query_terms` 补回被遗漏的高区分度 query 原词。
    2. **按“返回主体（`core`）”与“背景限定（`context`）”构造底盘**：
       - 探索/定义类查询优先将 `core` 高信号词合成**单个加权宽底盘 `match({...})`**（仅当 `core` 明确包含独立子系统时使用少量 `|`），避免把实体词和泛动作词拆成平级 `|` 压杀类声明；
       - 当 `intent_kind` 为 `find_callers_or_consumers` 或 `find_implementations` 时，应从锚点概念经 `project(...)` 投影到返回主体（`core`），绝不把返回主体误降为辅助 `boost`；
       - 仅起背景/消歧作用的 `context` 概念放入 `boost(base, ...)` 或关系验证，不平级 `|` 稀释主体排名。
    3. **理性利用索引中的图关系证据**：当 `graph_digest` 展示高置信度 `references` / `calls` / `contains` / `implements` / `overrides` 指向与查询相关但词法重合度低的符号时，用 `project(..., edge=..., direction=...)` 将其纳入候选集（`|` 合并进底盘）再 `cohere`；同时牢记**索引图可能不完备，缺边不等于无关系**，不可仅因缺边而丢弃合理的词法底盘。
    4. **对比 `base_preview` 做增量增强**：若 Mini-Base Top-10 已命中核心目标，在其基础上精准补全与精排，避免盲目推倒重来。
    5. **沿用既有安全护栏**：`boost`/`cohere` 不新增节点；不默认加 `only(kind="callable")`；不把组件主题当 `file=` 路径。

---

### 4.4 `codesense/search.py` 编排、健壮回退与审计兼容

#### 4.4.1 回退矩阵与独立状态字段
| 阶段情况 | 运行行为 | `understanding_record` 状态字段 |
| --- | --- | --- |
| Step 1 `RetrievalBrief` 失败 / 异常 | 回退普通 `codegen`（保留 `preparation_notes`） | `status="failed"`, `error=...`, `probe_status="skipped"`, `probe=None` |
| Step 1 成功 + `enable_probe=False` | 走 **Brief-only** 生成脚本 | `status="completed"`, `probe_status="skipped"`, `probe=None`, `probe_truncated=False` |
| Step 1 成功 + Probe 抛出异常 | **保留 Brief**，回退 **Brief-only** 生成脚本（记录 `preparation_notes`） | `status="completed"`, `probe_status="failed"`, `probe_error=...`, `probe=None`, `probe_truncated=False` |
| Step 1 成功 + Probe 正常但零命中 | 正常将零命中事实传给 Step 2 | `status="completed"`, `probe_status="completed"`, `probe={"zero_hits": True, ...}`, `probe_truncated=...` |
| Step 1 成功 + Probe 正常（含截断） | 正常将 Brief + Probe 传给 Step 2 | `status="completed"`, `probe_status="completed"`, `probe_truncated=bool(...)`, `probe={...}` |

- **重放契约隔离**：`evaluation/script_replay.py` 仅通过 `understanding["status"] == "failed"` 判断 Step 1 是否降级为普通 `codegen`，并优先读取 `understanding["effective_targets"]`；由于 `probe_status` 独立于 `status`，Probe 异常回退 Brief-only 时**不会被重放误判为 Brief 失败**。
- **支持固定 Brief 复用的可注入参数**：`search(...)` 新增两个纯流水线可选参数（不进配置文件）：
  - `enable_probe: bool = True`
  - `probe_config: ProbeConfig | None = None`
  - `precomputed_brief: RetrievalBrief | None = None`（供消融实验在 `Brief-only` 与 `Brief + Probe` 两组间**100% 复用同一份已生成的 `RetrievalBrief`**，彻底消除 Step 1 LLM 采样方差！）
- **进度与审计记录**：
  - 新增进度事件：`ultra-codegen.brief.start/done`、`ultra-codegen.probe.start/done/failed`；
  - `understanding_record` 结构：
    ```json
    {
      "schema": "retrieval_brief:1",
      "status": "completed",
      "elapsed": 1.42,
      "result": { "...RetrievalBrief..." },
      "effective_targets": [],
      "target_adjustments": [],
      "probe_status": "completed",
      "probe_elapsed": 0.012,
      "probe_truncated": false,
      "probe_error": null,
      "probe": { "...ProbeReport.to_dict()..." },
      "error": null
    }
    ```
  - 同步增强 `evaluation/viewer/understanding.py`：若 `record.probe` 存在则在折叠区中展示 `probe_status` / `probe_elapsed` / `probe_truncated` 及摘要 JSON，保持旧报告 100% 兼容。

---

## 5. 测试策略

1. **架构隔离门禁**：`pytest tests/contract/test_ql_isolation.py` 验证 `codesense/ql/probe.py` 严格纯标准库。
2. **`RetrievalBrief` Schema 与校验测试（`tests/unit/llm/test_brief.py`）**：
   - Strict JSON Schema 合法性；
   - 原子词项规范化：`"personal-name"` → `["personal", "name"]`、`"subfield 6"` → `["subfield"]`，同时保留 `"PlayIterator"`、`"run_state"`；
   - 缺失 `core` 概念、非法关系端点、自环、多 `$result` 端点抛 `ValidationError` 并触发 repair；
   - 明确覆盖 `find_callers_or_consumers` 中调用方作为 `core` 的结构化用例。
3. **确定性 `GroundedProbe` 单元测试（`tests/unit/ql/test_probe.py`）**：
   - **统计口径一致性回归（直接复现评审两个反例）**：
     - 反例 1：Resolver 返回大量低 ICF 扩展 posting（`raw_df > 0`），但全被 `_too_generic` / `min_hit_score` 过滤 → 断言 `eligible_df == 0`、`eligible_icf == 0.0`、`status == "miss"`；
     - 反例 2：某词跨落地形态覆盖 801/1000 符号（含 1 个 `icf=1.0` 罕见落地词 + 1 个 `df=800` 泛落地词）→ 断言 `eligible_df == 801`、`eligible_icf ≈ 0.032`、`selectivity == "generic"`，严禁取 `1.0`；
   - `unlisted_query_terms` 捕获被漏掉的高区分度 query 原词，忽略停用词与低 `eligible_icf` 泛词；
   - 共享单次 `TermResolver` 缓存验证（计数断言无重复查盘）；
   - 1-Hop 图关系证据：验证 `source`、`edge`、`direction`、`target`（完整相对路径）、`confidence` 保留，覆盖 `contains`/`calls`/`references`/`implements`/`overrides`，验证超过 `max_edges_scanned_per_dir` 时 hub 截断置 `truncated=True`，不依赖 `EdgeStore.degree()`；
   - 零命中正常返回 `zero_hits=True`；超 `max_rendered_chars` / `max_total_neighbors` 时确定性截断并记录 `truncation_reasons`。
4. **编排、回退、Prompt 与重放测试（`tests/unit/llm/test_codegen_prompt.py`、`tests/unit/test_search.py`、`tests/unit/evaluation/test_script_replay.py`）**：
   - 普通 `codegen` Prompt 零变化；`ultra-codegen` 在 `Brief-only` 与 `Brief + Probe` 及 `repair` 下正确注入上下文；
   - 覆盖完整回退矩阵：Brief 失败 → `codegen`；Probe 抛异常 → Brief-only（且 `status="completed"`, `probe_status="failed"`，不被 `script_replay.py` 误判为 Brief 失败）；Probe 零命中 → 正常传给 Step 2；`precomputed_brief` 复用验证；
   - `script_replay.py` 对 `retrieval_brief:1` 报告的批量重放与独立调试导出 100% 兼容。

---

## 6. 预设验收标准与 4 组控制变量实验方案

> **明确前提**：固定脚本离线重放只能验证排序与重放一致性，**不能证明新 Prompt 与 Probe 的真实生成质量**；Stage C 必须由真实模型在线生成对照裁定。

### 6.1 四组控制变量对照（固定模型：`qwen3.7-plus`）

在冻结 Python 16 题（`outputs/taskflow_python/codesense-task-query-1204.jsonl`）上执行 4 组对照，并同步记录每组的 `primary` & `final` 指标、降级率、repair 次数、分阶段耗时（`brief_elapsed` / `probe_elapsed` / `codegen_elapsed`）与 Prompt/Completion token 统计：
1. **组 A — 普通 `codegen`**（单步盲写对照）；
2. **组 B — 旧 `ultra-codegen`**（`codesense-evaluation-1206-2.json` 基线：`File@20=82.29%`, `MRR=76.15%`, `Fn@10=33.56%`, `Fn@20=39.81%`, `Cls@20=51.79%`, `ClsF1=35.52%`）；
3. **组 C — 新 `ultra-codegen (Brief-only)`**（`enable_probe=False`）；
4. **组 D — 新 `ultra-codegen (Brief + Probe)`**（`enable_probe=True`，**通过 `precomputed_brief` 复用组 C 保存的完全相同的 16 份 `RetrievalBrief`**，彻底消除 Step 1 采样噪声，精准剥离 Probe 净收益）。

### 6.2 预先定义的通过标准（均为绝对百分点 `pp`）

1. **基线完整性**：`lexical` 相对 `1206-2` 保持 `0.00 pp` 零漂移；组 D 降级率 `<= 1/16`（`route_fidelity >= 93.75%`）。
2. **Python 主收益（组 D `Brief + Probe` vs 组 B 旧 `ultra-codegen`）**：
   - `Fn@20 >= +5.0 pp`（冲向 `45%+`，显著缩小或反超 `lexical` 的 `47.62%`）且 `Fn@10 >= +4.0 pp`；
   - `Cls@20 >= +0.0 pp`（守住或高于 `51.79%`）；
   - 权衡回撤红线：`File@20` 回撤 `<= 2.0 pp`，`MRR` 回撤 `<= 3.0 pp`（相对 `1206-2` 的高基线 `76.15%`）。
3. **Probe 净增量验证（组 D `Brief + Probe` vs 组 C `Brief-only`，同 Brief 复用）**：
   - 组 D 须在 `Fn@20`、`Cls@20`、`MRR` 至少一项上领先组 C `>= +2.0 pp`，且其他核心指标无 `> 2.0 pp` 回撤，证明 Probe 带来真实正向价值（若仅 Brief 有效而 Probe 无增量，则据实定论，不盲目保留复杂层）。
4. **Java 跨语言回归（`outputs/open_swe_traces`，固定 `qwen3.7-plus` 12 题）**：
   - 组 D 相对同模型基线，`File@20`、`Fn@20`、`Cls@20`、`MRR` 各项回撤均 `<= 2.0 pp`，确认 `hierarchy` + `contains`/`calls`/`references` Probe 在 Java 上泛化成立。
5. **后续模型扩展对照（上述 1–4 项稳定后再执行）**：
   - 冻结 Stage C 代码与 benchmark，换用更强编码/推理模型跑一轮对比，量化 `codegen` 与 `ultra-codegen` 随模型能力提升对 `lexical` 的扩展领先幅度。
