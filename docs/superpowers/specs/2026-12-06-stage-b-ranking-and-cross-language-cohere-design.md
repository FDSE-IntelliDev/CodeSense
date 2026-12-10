# Stage B：`cohere` 种子互证与强度校准、结构化跨单元去重与软降权设计

日期：2026-12-06。状态：已吸纳 6 项评审意见与范围确认定稿，配套实施计划见 [2026-12-06-stage-b-ranking-and-cross-language-cohere.md](../plans/2026-12-06-stage-b-ranking-and-cross-language-cohere.md)；尚未修改业务代码。

> 本文承接 [2026-12-05 Stage A 优化设计](2026-12-05-codegen-prompt-target-and-replay-contract-design.md)。
> Stage A 通过宽底盘 Prompt、克制过滤与 Target / 重放契约，已将 `codegen` 与 `ultra-codegen` 的候选池召回推至 91%–93% 以上；
> 本文聚焦 Stage A 之后暴露的**纯确定性 Top-20 排序瓶颈**，在不改索引格式、不引入语言特判、零 LLM 成本的前提下，对 `cohere` 算子与 `rank_score` 公共排序链路给出可消融、可验证的设计方案。

---

## 1. 背景与诊断证据

### 1.1 Stage A 后的基线定位（`1205-2`）

冻结新版 16 条探索 benchmark（`outputs/taskflow_python/codesense-task-query-1204.jsonl`）与本地索引后，Stage A 产出 `outputs/taskflow_python/codesense-evaluation-1205-2.json`（`lexical` 零漂移，`codegen` / `ultra-codegen` 均为 0 降级、0 backfill、`primary == final`；`outputs/replay/replay-evaluation.json` 32/32 条零漂移复现）：

| 路线 | File@20 | MRR | Fn@20 | Cls@20 | Cls F1 | 候选池内 gold 函数占比（`top(20)` 前） |
| --- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`lexical`** | 76.04% | 57.26% | 40.03% | 58.04% | 41.39% | — |
| **`planned`** | 82.29% | 60.32% | 30.28% | 12.50% | 14.58% | — |
| **`codegen`** | 74.48% | 60.51% | 31.99% | 58.04% | 50.28% | **43 / 46（93.5%）** |
| **`ultra-codegen`** | 75.00% | 62.30% | 23.66% | 26.79% | 27.78% | **42 / 46（91.3%）** |

核心发现：**召回已经不是主瓶颈，Top-20 排序才是主瓶颈**——两路 codegen 均有 9–11 个 gold 函数已经进入最终候选池，却被压在 `#21–#50`。

### 1.2 排序退化的四类独立根因

| 编号 | 问题 | 实测与源码证据 | 影响范围 |
| --- | --- | --- | --- |
| **R1** | **`cohere` 的种子排除效应（算法缺陷）** | `codesense/ql/operators/select.py::cohere` 先取 `top(frag, seeds)`（默认 `seeds=20`）再调 `reach(..., hops=(1, 2))`；而 `codesense/ql/operators/hop.py::_distances` 将**所有种子**初始化为 `dist = 0`，BFS 扩展时以 `if nxt not in dist` 跳过已访问节点，最终 `1 <= d <= 2` 过滤掉全部 `dist == 0`。因此 **Top-`seeds` 种子永远拿 `0%` coherence（连两个互相直接 `calls` 的 Top-20 种子也不互加分），而排在 `#seeds+1` 及之后的邻居拿 `+60%` 集体反超种子**。Case 14 的 `solr_update` 在 codegen 原始排 **#10**、ultra-codegen 原始排 **#13**，因进入种子池拿不到 coherence，分别跌到 **#25** 与 **#35**；在仅含 2 个 method 和 1 条 `calls` 边的最小图上即可复现。 | **所有语言、所有边类型**（与是否顶层函数、是否有 `contains` 无关） |
| **R2** | **`cohere` 的 `contains` 拓扑偏置与过强默认乘数（`0.6`）** | 默认 `edge=("calls", "contains"), boost=0.6`。在支持顶层函数的语言（Python/Go/C/C++/TS/Rust）中，类内成员相比无外层 `class` 的顶层函数拥有密集 `contains` 邻接；即便在纯 OOP 的 Java 中，`+60%` 同样放大了字段/getter 密集的“胖类”。将图连贯性从“大幅改写词法排名的 `+60%`”收敛为“温和局部平局打破（候选 `+15%`）”，可降低拓扑密度差异对词法主信号的扭曲。 | 跨语言通用（设计适用多语言；当前实测覆盖 Python 与 Java） |
| **R3** | **多 `match()` 单元 `|` 并集的跨单元同词叠分** | 宽底盘脚本经常把多个概念写成 `u1 \| u2 \| u3`。`Frag.__or__` 在不同 unit 间直接求和；若同一词（或经扩展落地到同一索引词）出现在多个 unit，同一条索引命中会被重复计分 2–3 次，把单调命中高频词的噪声节点抬进前 20。但直接把 `|` 改为 `noisy_or` 会破坏**异词跨概念共振**，因此只能**扣除同一落地索引词的跨单元重复计分、保留异词累加**。 | 所有含多 `match()` 并集的查询脚本 |
| **R4** | **`variable` / `field` 占据约 14% Top-20 槽位** | `1205-2` 中 `codegen`（45/320）与 `ultra-codegen`（44/320）Top 20 约 14% 为 `variable`/`field`；在未请求变量/字段的探索题里它们挤占了函数与类的前 20 槽位。但硬过滤会误伤显式查常量/配置的场景，且软降权在单项开启时可能对个别 query 的 `FileRec`/`Cls@20` 产生权衡，须通过软乘数（候选 `0.5×`）与完整消融权衡定参。 | 未显式请求 `variable`/`field` 的常规检索 |

> **关键校准**：此前离线探索脚本对最终 `coherence` 通道做了统一缩放，等效于把 Case 9 codegen、Case 4 ultra-codegen 中**显式传入的 `cohere(..., boost=0.6)`** 也一起改低；而生产契约要求**保留显式调用参数、仅变更默认值**。因此本文不把旧脚本数字作为预期指标承诺，全部候选默认值均由 Phase 2 按生产契约执行的完整消融数据裁定。

---

## 2. 目标、范围边界与非目标

### 2.1 本轮目标

1. **修正 `cohere` 的种子排除缺陷并校准默认强度**：以 $O(V + E)$ 双源标记多源 BFS 实现种子互证，并引入候选默认 `cohere_boost = 0.15`（保留显式 `boost` 覆盖）。
2. **实现结构化、单次执行的跨单元同词去重**：通过 `UnitHit.term_weights` 记录每个落地索引词的封顶后权重，按单落地词 `(term, field)` 消除完整与部分重叠（含复合词 subtoken）的重复计分而不损异词共振，且严禁对 `coherence` 二次去重。
3. **提供条件化的 `variable`/`field` 软降权**：仅在未显式请求 `variable`/`field` 且 `low_priority_kind_weight < 1.0` 时生效，不硬删除节点。
4. **打通线上 / 批量重放 / 独立导出三端排序一致性**：覆盖脚本内 `top`/`score_of`、`_codegen` 与 `finalize_replay` 提前截断、最终 `_rank`、`_backfill_codegen`、`export_debug_scripts` 的非默认 `context_overrides` 透传。
5. **以数据驱动定参与开关清理**：通过完整 2×2×2 + 种子互证 A/B 消融（Python + Java）定参；若种子互证经数据证明有效，最终**删除临时开关**，直接固化为 `cohere` 内置行为。

### 2.2 显式范围边界（实验隔离）

- **本轮覆盖**：`cohere` 算子 + `rank_score` 公共链路，覆盖 `codegen`、`ultra-codegen` 和 `lexical`（`lexical` 经 `_cohere` 与最终 `_rank` 复用同一链路）。
- **本轮刻意不改**：`planned` 路线的 `codesense/ql/compile/plan.py`（`Cohere`、`Narrow`、`_top_with_boost`）及对应脚本 emit；`codesense/search.py::search` 在 `route == "planned"` 时保持原 `_rank(frag, limit)` 口径。保持清晰隔离，待本轮验证正向后再单独规划 `planned` 对齐。

### 2.3 非目标

- **不修改索引存储格式（`FORMAT_VERSION`）**，不重新构建索引。
- **不引入任何语言特判**（禁止 `if language == "python"` 等分支）。
- **不在本轮混入 `ultra-codegen` 两阶段 LLM 架构升级**（Retrieval Brief + Grounded Probe 留待 Stage B 收口后独立推进）。
- **不修改冻结的 benchmark query 与 gold**。

---

## 3. 详细设计

### 3.1 `cohere`：种子互证（$O(V + E)$ 双源标记 BFS）与强度校准

#### 3.1.1 语义定义（与既有最近距离语义一致）
对种子集合 $S = \text{nodes}(\text{top}(\text{frag}, \text{seeds}))$ 与跳数闭区间 $[lo, hi]$：
- 若 $lo == 0$：保持既有语义，任何节点到最近种子的最短距离 $d^*(v) = \min_{s \in S} d(s, v) \in [0, hi]$ 均命中（种子自身距离 0 直接命中）。
- 若 $lo \ge 1$（含默认 `hops=(1, 2)`）：
  - **非种子节点 $v \notin S$**：到**最近种子**的最短距离 $d^*(v) = \min_{s \in S} d(s, v)$ 落在 $[lo, hi]$ 内时获得 coherence（与旧版 `reach` 完全一致）。
  - **种子节点 $s \in S$**：**不因自身距离 0 获得自加分**；当且仅当到**最近其他种子**的最短距离 $d^*(s) = \min_{s' \in S \setminus \{s\}} d(s', s)$ 落在 $[lo, hi]$ 内时获得 coherence。
  - 边界示例（`hops=2`）：在 3 种子链 `A—B—C`（三者均为种子）上，每个种子到最近其他种子的最短距离都是 `1`，因此 `hops=2` 下三者均不命中（与 `reach` 对非种子采用最短距离的契约一致）；而在 `A—mid—C`（仅 `A`/`C` 为种子）上，两者到最近其他种子的距离为 `2`，`hops=2` 命中 `{A, C}`。

以最小反例 `A(1.0) -> B(0.9) -> C(0.7)` + 孤立种子 `D(0.85)`（`seeds=3, boost=0.6, hops=(1, 2)`，种子 `{A, B, D}`）为例：
- 旧版（种子排除）：`near = {C}` → `C=1.12 > A=1.00 > B=0.90 > D=0.85`（弱邻居 `C` 反超互连核心 `A`/`B`）；
- 新版（种子互证）：`A` 与 `B` 彼此 1 跳可达，`D` 孤立无其他种子可达，`near = {A, B, C}` → `A=1.60 > B=1.44 > C=1.12 > D=0.85`（核心簇保序、孤立高分噪声种子不获免费自加分）。

#### 3.1.2 $O(V + E)$ 双源标记多源 BFS 算法（`codesense/ql/operators/hop.py::_mutual_seed_distances`）
避免对 $|S|$ 个种子逐个跑 BFS（$O(|S|(V+E))$），采用**单次双源标记多源 BFS**：
- 为每个访问到的节点维护最多 2 条**不同来源种子**的最短到达记录：
  - `first[v] = (origin_1, d_1)`
  - `second[v] = (origin_2, d_2)`（满足 `origin_2 != origin_1`）
- 初始化：对所有 $s \in S$，`first[s] = (s, 0)`，将 `(s, s, 0)` 入队列。
- BFS 扩展：出队 `(node, origin, d)`，若 `d >= hi` 跳过；对每条合格邻边指向的 `nxt`：
  1. 若 `nxt not in first`：`first[nxt] = (origin, d + 1)`，入队 `(nxt, origin, d + 1)`；
  2. 否则若 `first[nxt][0] != origin` 且 `nxt not in second`：`second[nxt] = (origin, d + 1)`，入队 `(nxt, origin, d + 1)`。
- 结果抽取：
  - 对 $v \notin S$：取 `first[v][1]`；
  - 对 $s \in S$：若 `s in second`，取 `second[s][1]`；否则不输出。

**正确性与复杂度**：
- **正确性**：无权图 BFS 按距离单调非降扩展，且由鸽巢原理，任一中间节点保存的 2 个不同 `origin` 中至少有 1 个不同于目标种子 $s$，因此 `second[s][1]` 严格等于 $s$ 到最近其他种子 $s' \neq s$ 的精确最短跳数（$\le hi$）；孤立种子即使经过 `s -> x -> s` 折返，也因 `first[s][0] == s == origin` 被拒绝，绝不会产生自加分。
- **时间与空间复杂度**：每个节点最多入队 2 次、每条邻接表最多扫描 2 次，严格 $O(V + E)$。

#### 3.1.3 参数契约与临时开关生命周期
- `EvalContext` 新增 `cohere_boost: float = 0.15`（非 `bool`、有限且 `>= 0`）。
- `cohere(..., boost: float | None = None)`：未显式传 `boost` 时采用 `ctx.cohere_boost`；显式传 `boost=0.6` 或 `boost=0` 时严格遵守调用方参数。
- **消融临时开关与复现约定**：Phase 1 为支持 Phase 2 的 A/B 消融，在 `EvalContext` 与 `script_replay.py` 临时暴露 `cohere_mutual_seeds: bool = True`；**一旦 Phase 2 消融确认种子互证有效，在删除该开关前先记录 Phase 2 消融对应的 CodeSense git revision（确保历史携带该参数的导出脚本可切回对应 revision 复现），随后删除该开关并将 `_mutual_seed_distances` 固化为 `cohere` 的唯一内置逻辑**（若无效则回退移除）。

---

### 3.2 结构化跨单元去重与单次去重算术不变量

#### 3.2.1 放弃正则解析 `detail`，引入单落地词封顶权重 `UnitHit.term_weights`
真实 `codesense/ql/satisfiers/base.py::_detail()` 输出无引号字符串：
- `exact`：`title`
- `expansion`：`buf←buffer(prefix)`
- `subtoken`：`job←job_backend(subtoken); backend←job_backend(subtoken)`

解析可读展示字符串脆弱且易失配；而若把整个复合词元组 `("backend", "job")` 当作单个去重键，则无法消除 `match("job_backend") | match("job")` 或 `match("job_backend") | match("job_worker")` 中的部分词项重叠。改为在 `codesense/ql/frag.py::UnitHit` 增加向后兼容的结构化字段，记录每个落地索引词的封顶后权重：

```python
@dataclass(frozen=True, slots=True)
class UnitHit:
    unit: str
    signal: str
    detail: str
    field: str = ""
    score: float = 1.0
    term_weights: tuple[tuple[str, float], ...] = ()
```

在 `codesense/ql/satisfiers/base.py::collect_term_hits` 中统一按**落地后的规范索引词**填充：
- `exact` 与 `expansion`：`term_weights=((surface.target.casefold(), score),)`；
  - 选择落地索引词 `surface.target` 而非原始查询词 `term.value` 的理由：当 Unit A 查询 `"indexer"`（扩展落地到索引词 `"index"`）且 Unit B 查询 `"index"`（exact 落地到 `"index"`）时，两者实质命中了同一个倒排词项 `(symbol_id, field, "index")`，按落地词可准确识别并去重。
- `subtoken` 合并后的 `UnitHit`：先按 `surface.target.casefold()` 汇总各子词原始分 $w_i$（总和 $T = \sum w_i$），封顶分 $C = \min(\text{cap}, T)$，按比例 $\text{scale} = C / T$（$T > 0$ 时）保留封顶后的单词贡献，存入有序元组 `tuple((term, w * scale) for term, w in sorted(by_term.items()))`（严格满足 $\sum \text{term\_weights} == \text{hit.score}$）。
- 仅当非 lexical 的自定义 `UnitHit` 未填写 `term_weights`（为空元组）时，回退到 `((hit.detail.casefold(), hit.score),)`。

#### 3.2.2 `rank_score` 与单次去重不变量（杜绝 `coherence` 二次去重）
在 `codesense/ql/operators/select.py` 新增纯标准库函数：

```python
def rank_score(
    frag: Frag,
    symbol_id: int,
    *,
    by: str | None = None,
    dedup_cross_unit: bool = False,
    kind_multipliers: Mapping[str, float] | None = None,
) -> float: ...
```

计算规则：
1. 若 `by is not None`：直接返回 `ev.scores.get(by, 0.0)`（保持单通道读取纯粹性）。
2. 若 `by is None`：
   - 将 `ev.scores` 划分为词法/检索单元 `lex_units`（键不为 `"coherence"` 且不以 `"boost:"` 开头）与结构通道（`"coherence"`、`"boost:*"`）。
   - **快速路径**：当 `not dedup_cross_unit` 或 `len(lex_units) <= 1` 时，`lex_total = sum(lex_units.values())`，直接加结构通道（与 `score_of` 数学严格等价，单 unit 零额外扫描）。
   - **多单元去重路径**（`dedup_cross_unit and len(lex_units) > 1`）：
     1. 单次线性扫描 `ev.unit_hits`（跳过 `Evidence.COMBINED`、`"structural"`、`"coherence"`、`"boost:*"`），展开每条 `hit` 的 `term_weights`（空时回退 `((hit.detail.casefold(), hit.score),)`），按 `hit.unit` 收集单落地词条目 `((term, hit.field), w)`；
     2. 将 `lex_units` 按单位分降序（同分按单位名稳定排序）遍历，维护已见单落地词键集合 `seen_keys: set[tuple[str, str]]`；
     3. 对每个 unit，计算未见过单落地词的权重占比 $\text{frac} = \frac{\sum_{k \notin \text{seen}} w_k}{\sum w_k}$（若该 unit 无明细记录或总权 $\le 0$ 则 $\text{frac} = 1.0$），累计 `lex_total += scores[u] * frac`，再把该 unit 的所有 `(term, field)` 并入 `seen_keys`；
        - 由此：`match("job_backend") | match("job")` 会把重复的 `"job"` 完整扣掉；`match("job_backend") | match("job_worker")` 会扣掉重叠的 `"job"`，仅保留未见词 `"worker"` 的封顶后占比；
     4. **结构通道直接累加**：`total = lex_total + coherence_score + boost_sum`，**严禁再对 `coherence_score` 乘 `lex_total / raw_lex`**。
   - 若 `kind_multipliers` 非空且节点 `element.kind in kind_multipliers`：`total *= kind_multipliers[element.kind]`。

**单次去重算术不变量**：
- `cohere` 选种时调用 `top(..., dedup_cross_unit=ctx.dedup_cross_unit_terms)`，计算增量时调用 `rank_score(frag, sid, dedup_cross_unit=ctx.dedup_cross_unit_terms) * effective_boost` 写入 `"coherence"`。
- 因此若某节点两 unit 重复命中同一词（原始 `0.4 + 0.4 = 0.8`，去重后 `0.4`），经 `cohere(boost=0.15)` 写入 `0.4 × 0.15 = 0.06`；最终 `rank_score` 直接计算 `0.4 + 0.06 = 0.46`（绝不再二次缩放成 `0.43`）。

---

### 3.3 `variable` / `field` 条件软降权

- `EvalContext` 新增 `low_priority_kind_weight: float = 0.5`（非 `bool`、有限且 `0.0 <= v <= 1.0`）。
- `codesense/search.py::_kind_multipliers(ctx, target)`：
  - `ctx.low_priority_kind_weight >= 1.0` → 返回 `None`（关闭）；
  - `target` 非空且包含 `"variable"` 或 `"field"` → 返回 `None`（显式请求变量/字段时豁免）；
  - 其余情况 → 返回 `{"variable": ctx.low_priority_kind_weight, "field": ctx.low_priority_kind_weight}`。
- 特性：属于乘性软降权而非硬过滤——当检索结果仅有变量/字段（或脚本内 `only(frag, kind="variable")`）时，全体乘以同一正常数不改变相对顺序，也不丢弃候选。

---

### 3.4 全链路排序一致与重放/导出契约

为了杜绝“脚本内或提前截断用的是旧排序，最终 `_rank` 才用新排序，导致目标函数早已被切掉”的隐性漂移，本轮范围内（`codegen`、`ultra-codegen`、`lexical`）的所有排序与截断点必须全量对齐：

| 调用点 | 文件与位置 | 必须对齐的行为 |
| --- | --- | --- |
| 脚本内 `top` / `score_of` | `codesense/search.py::_namespace` | 保留既有 `operator_trace` 参数；新增可选 `target: tuple[str, ...] | None = None`；绑定带 `dedup_cross_unit=ctx.dedup_cross_unit_terms` 与 `kind_multipliers=_kind_multipliers(ctx, target)` 的 `top` 和 `score_of`。 |
| `_codegen` 返回前截断 | `codesense/search.py::_codegen` | 传 `target` 给 `_namespace`；返回前先求 `returned_target = target if target is not None else _returned_target(answer)`，再调用 `top(answer, CODEGEN_CANDIDATE_LIMIT, dedup_cross_unit=..., kind_multipliers=_kind_multipliers(ctx, returned_target))`。 |
| 线上最终排序与补齐 | `codesense/search.py::search` / `_backfill_codegen` / `_intent_fallback_decision` / `_judge` | `route != "planned"` 时全部向 `_rank` / `top` 透传 `ctx` 与 `effective_target`；`route == "planned"` 保持 `_rank(frag, limit)` 隔离不动。 |
| 离线重放截断与排序 | `evaluation/script_replay.py::finalize_replay` / `_replay_group` | 提取共享 `_understanding_target_hint(route, understanding)`；`_replay_group` 传 `target=hint` 给 `_namespace`；`finalize_replay` 先求生效 `target`，再对 `top(answer, 20, ...)` 与 `_rank(frag, limit, ctx=ctx, target=target)` 统一口径。 |
| 独立调试脚本导出 | `evaluation/script_replay.py::export_debug_scripts` | 接收并校验 `context_overrides`（共享 `_validate_context_overrides`），在导出的独立 `.py` 文件中用 `replace(_replay_context, **_replay_overrides, judge=NullJudge())` 恢复覆盖参数，并向 `_namespace` 传入 `_replay_target_hint`。 |

---

## 4. 测试策略与核心不变量

1. **架构隔离门禁**：`tests/contract/test_ql_isolation.py` 确认 `codesense/ql/` 保持纯标准库、零上层依赖。
2. **种子互证正确性（`tests/unit/ql/test_select.py`）**：
   - 纯 `calls` 图 `A(1.0) -> B(0.9) -> C(0.7)` + 孤立 `D(0.85)`，验证互连种子 `A`/`B` 获 coherence、弱邻居 `C` 不反超、孤立种子 `D` 不自加分；
   - `hops=2` 最近其他种子语义验证：3 种子链 `A—B—C`（全为种子）下最近其他种子距离均为 `1`，`hops=2` 不命中；而 `A—mid—C`（仅 `A`/`C` 为种子）下最近其他种子距离为 `2`，`hops=2` 命中 `{A, C}`。
3. **真实 `match()` 构造的结构化去重测试（`tests/unit/ql/test_select.py`）**：
   - 全部经内存索引真实 `match()` 产出 `UnitHit`，覆盖 `exact`、`expansion`（异查询词落地同索引词）、同复合词 `subtoken`、**复合词部分重叠（`job_backend | job` 与 `job_backend | job_worker`）**以及异词保留累加；禁止手造带引号的 `detail`。
4. **单次去重组合算术测试（`tests/unit/ql/test_select.py`）**：
   - `match | match -> cohere(boost=0.15) -> rank_score(dedup_cross_unit=True)` 精确验证 `s + 0.15s = 1.15s`（无二次缩放）。
5. **全链路与 `planned` 隔离测试（`tests/unit/test_search.py`）**：
   - 验证 >20 个重复叠分 `variable` 不会在脚本内 `top()` 或 `_codegen()` 返回截断处挤掉异词 `function`；
   - 验证显式 `target="variable"` / `"field"` 关闭降权；
   - 验证 `planned` 路线排序不受 Stage B 开关影响。
6. **三端一致性测试（`tests/unit/evaluation/test_script_replay.py`）**：
   - 在非默认 `context_overrides` 下，验证**线上 `search` == 批量 `replay_evaluation` == 独立执行 `export_debug_scripts` 产物**三者完全一致。

---

## 5. 消融方案、验收门槛与后续路线

### 5.1 生产契约下的完整消融矩阵

在 `outputs/taskflow_python/codesense-evaluation-1205-2.json`（保留显式 `cohere(..., boost=...)` 参数）上执行：
- **基线零漂移验证**：全关基线与 `1205-2` 32/32 条零漂移；
- **完整 2×2×2（8 组合）矩阵**：`cohere_boost ∈ {0.6, 0.15}` × `dedup_cross_unit_terms ∈ {False, True}` × `low_priority_kind_weight ∈ {1.0, 0.5}`；
- **种子互证 A/B 消融**：在 `0.6` 基线与最优 `0.15` 组合下分别对比 `cohere_mutual_seeds ∈ {False, True}`，独立量化“种子排除效应”与“强度下调效应”；
- **Java 跨语言回归**：在 `outputs/open_swe_traces/codesense-evaluation-1204.json` 上对比 `Stage A 基线` 与 Python 胜出候选组合（含种子互证 A/B）；
- **同口径基线校准**：按最终选定默认参数同步重算 `lexical`；`planned` 保持隔离并在报告中显式标注。

### 5.2 验收门槛与权衡红线（均为绝对百分点 `pp`）

以下幅度全部指**绝对百分点变化**（percentage points，记作 `pp`，例如 `31.99% → 36.99%` 为 `+5.0 pp`）：

1. **Python 主收益**：`codegen` 与 `ultra-codegen` 较 `1205-2` 均满足 `Fn@20 >= +5.0 pp` 且 `MRR >= +3.0 pp`；
2. **权衡回撤红线**：诚实披露全部 per-query 涨跌归因；`File@20` 回撤上限 `<= 2.0 pp`；`Cls@20` 回撤上限 `<= 6.5 pp`（8 条含类题下约至多半题回撤；若超出上限则必须依据 8 组合消融表调小降权力度或回退对应因子，不可放行）；
3. **Java 无明显退化**：`open_swe_traces` 上 `File@20`、`Fn@20`、`Cls@20`、`MRR` 各项回撤均 `<= 2.0 pp`；
4. **多语言表述边界**：明确区分“机制设计无语言特判、适用于 Python/Java/Go/C/TS/Rust”与“当前离线实测仅覆盖 Python 与 Java”。

### 5.3 收尾定参与后续衔接

- 删除临时开关前，**先在 Phase 2 消融报告与实验记录中登记本次消融对应的 CodeSense git revision**（并说明历史携带 `cohere_mutual_seeds` 的导出脚本需切回该 revision 复现）。
- 消融确认后，**直接移除临时开关 `cohere_mutual_seeds`**（将种子互证固化为 `cohere` 内置行为），锁定胜出默认参数，跑齐 `ruff check .`、`ruff format --check .`、`pytest` 三项门禁并更新 `CHANGELOG.md`。
- 完成后按冻结 benchmark 跑在线报告（`codesense-evaluation-1206.json`）确认端到端表现；随后视需要决定是否单独对齐 `planned`，并切入 **Stage C：`ultra-codegen` 新两阶段架构升级（Retrieval Brief + 确定性 Grounded Probe）**。
