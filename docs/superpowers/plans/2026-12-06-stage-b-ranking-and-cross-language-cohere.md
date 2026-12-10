# Stage B：`cohere` 种子互证与强度校准、结构化跨单元去重与软降权实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking. 配套设计文档见 [2026-12-06-stage-b-ranking-and-cross-language-cohere-design.md](../specs/2026-12-06-stage-b-ranking-and-cross-language-cohere-design.md)。本稿只规划；先审核，再实施；不自动提交或推送。

**Goal:** 在不改动索引格式、不引入语言特判、零 LLM 成本的前提下，围绕 `cohere` 算子与 `rank_score` 公共排序链路实施四项确定性改进，并用生产一致的完整消融实验定参：
1. **修复 `cohere` 的“种子排除效应”并校准默认强度**：通过 $O(V + E)$ 双源标记 BFS 实现**种子互证**（种子不自加分，当且仅当到**最近其他种子**的最短距离落入 `[lo, hi]` 时获得 coherence，与既有 `reach` 的最近距离语义一致），并将候选默认 `cohere_boost` 从 `0.6` 下调至 `0.15`（保留显式 `cohere(..., boost=...)` 调用方参数）。
2. **结构化跨单元同词去重（含复合词部分重叠，且只去重一次）**：在 `UnitHit` 上保存每个落地索引词的封顶后权重 `term_weights`，按单个落地词 `(term, field)` 扣除同一节点跨多个词法单元的重复计分（涵盖 `exact`、`expansion` 与 `subtoken` 完整/部分重叠），同时完整保留异词跨概念累加；`cohere` 与最终 `rank_score` 严格只去重一次，禁止二次缩放 `coherence`。
3. **低优先级符号软降权**：在未请求 `variable`/`field` 时施加候选乘数 `0.5`（不硬删除），显式请求变量/字段时自动关闭。
4. **全链路排序与重放口径一致**：统一线上（`codegen`、`ultra-codegen`、`lexical`）、批量重放与独立导出调试脚本在任意 `EvalContext` 参数下的行为。

**Scope Boundary（实验隔离）:**
- **本轮覆盖**：`cohere` 算子 + `rank_score` 公共链路，即 `codegen`、`ultra-codegen` 和 `lexical`（`lexical` 经 `_cohere` 与最终 `_rank` 共享同一链路）。
- **本轮不改动**：`planned` 路线的 `codesense/ql/compile/plan.py`（`Cohere` / `Narrow` / `_top_with_boost`）及对应脚本 emit；`search.py` 在 `route == "planned"` 时保持原 `_rank(frag, limit)` 口径，确保实验隔离清晰。待本轮验证正向后，再单独对齐 `planned`。

**Architecture:** 严格遵守 `ARCHITECTURE.md` 单向分层：`codesense/ql/` **仅依赖标准库**（`tests/contract/test_ql_isolation.py` 强制门禁），`UnitHit.term_weights`、双源互证 BFS、`rank_score`、`cohere` 与 `EvalContext` 参数落在 `codesense/ql/`；运行时绑定与统一截断/排序落在 `codesense/search.py`；离线消融与调试导出落在 `evaluation/script_replay.py`。机制设计**零 `if language == ...` 特判**（设计上适用于 Python/Java/Go/C/C++/TypeScript/Rust 等语言；本轮离线实测覆盖 Python 与 Java）。

**Tech Stack:** Python >=3.10（conda `codesearch`）、标准库 QL、`pytest`、`ruff`；不引入新第三方依赖，不改动索引 `FORMAT_VERSION`。

---

## 背景与根因诊断

在 `outputs/taskflow_python/codesense-evaluation-1205-2.json` 固定脚本上执行离线诊断（共 46 个 gold 函数）发现：

1. **候选池召回已充分，核心瓶颈在 Top-20 排序**：`codegen` 已有 **43/46（93.5%）**、`ultra-codegen` 已有 **42/46（91.3%）** gold 函数进入 `top(20)` 之前的候选池，主要损失发生在截断前的排序阶段（9–11 个 gold 排在 `#21–#50`）。
2. **`cohere` 的两个独立问题必须拆开诊断与消融**：
   - **问题 A — 种子排除效应（算法缺陷，跨所有语言与图结构均存在）**：在 `codesense/ql/operators/hop.py::_distances` 中，所有 Top-`seeds`（默认 `20`）种子均被初始化为 `dist = 0`，BFS 遇到 `nxt in dist` 直接跳过，随后 `hops=(1, 2)` 过滤掉 `d == 0`。这导致 **Top-`seeds` 全部拿 `0%` coherence（即使两个 Top-20 种子彼此直接 `calls` 也不互加分），而排在 `#seeds+1` 之后的弱邻居拿 `+60%` 集体反超种子**。实际重放中，Case 14 的 `solr_update` 在 codegen 下原始排 **#10**、ultra-codegen 下原始排 **#13**，正因进了种子池拿不到 coherence，被邻居分别挤到 **#25** 与 **#35**；即便在仅含 2 个 method 和一条 `calls` 边的最小图上也可 100% 复现。
   - **问题 B — `contains` 拓扑偏置与过强默认乘数（`0.6`）**：在支持顶层函数的语言（Python/Go/C/C++/TS/Rust）中，类内成员相比无外层 `class` 的顶层函数拥有更多 `contains` 邻接；在 Java 中 `+60%` 也偏向方法/字段密集的“胖类”。将默认 `cohere_boost` 下调至候选值 `0.15`（让图连贯性回归温和局部平局打破）并与“种子互证”分别做 A/B 消融，才能分清两类效应的真实贡献。
3. **跨单元重复词叠分 vs 异词共振**：
   - 直接将 `|` 改为 `noisy_or` 会破坏异词跨概念共振；仅消除同一节点跨多个词法单元命中同一索引词条的重复计分、保留异词累加，可以抑制多 `match()` 拼盘里的重复词叠分，同时保住多概念命中优势。
4. **`variable`/`field` 占用 Top-20 坑位**：
   - `1205-2` 中 `codegen`（45/320）与 `ultra-codegen`（44/320）Top 20 约 14% 为 `variable`/`field`；未显式请求它们时施加候选软降权 `0.5×`（不硬删除），但单项开启可能在某些 query 上带来 `FileRec` 或 `Cls@20` 权衡，必须经完整 2×2×2 消融确认。
5. **不预支旧离线脚本数字**：此前离线探索脚本直接缩放了最终 `coherence` 通道（等效于连 Case 9 codegen、Case 4 ultra-codegen 里显式写的 `cohere(..., boost=0.6)` 也一起改低），与“只改默认值、保留显式参数”的生产契约不一致。**本计划所有候选默认参数（`cohere_boost=0.15`、`dedup_cross_unit_terms=True`、`low_priority_kind_weight=0.5`、种子互证）均以 Phase 2 按生产契约重跑的完整消融实测为准**。

---

## Global Constraints

- 运行命令前先激活 conda 环境 `codesearch`。
- `codesense/ql/` 严禁导入第三方库或 `codesense.search` / `codesense.llm` / `codesense.indexing`，每次修改 `ql/` 必须通过 `pytest tests/contract/test_ql_isolation.py`。
- 所有可调参数走 `EvalContext` / 函数参数注入，不进硬编码配置文件，不写任何语言分支特判（如 `if lang == "python"`）。
- **算法性能**：
  - 种子互证使用**单次双源标记多源 BFS**（每个节点最多入队 2 次、记录 2 个不同来源种子），时间复杂度严格 $O(V + E)$，不做按种子循环的 $|S|$ 次 BFS；
  - 跨单元同词去重基于结构化 `UnitHit.term_weights` 按单落地词线性扫描，**禁止用正则解析 `UnitHit.detail` 字符串**；单 unit 路径零额外开销。
- **去重只发生一次**：`cohere` 基于去重后的基础分计算增量并写入 `"coherence"`，最终 `rank_score` 直接累加 `"coherence"`，严禁二次按 `lex_total / raw_lex` 缩放。
- **全链路排序一致（本轮范围：`codegen`、`ultra-codegen`、`lexical`）**：脚本内 `top()` / `score_of()`、`_codegen()` 返回前 `top(answer, CODEGEN_CANDIDATE_LIMIT)`、`finalize_replay()` 的 `top(answer, 20)`、`search()` 最终 `_rank()`、`_backfill_codegen()` 的 `_rank()`、`_intent_fallback_decision` / `_judge` 以及 `export_debug_scripts` 必须共享同一排序口径与 `context_overrides`。
- **向后兼容**：
  - 保留 `_namespace` 现有的 `operator_trace` 参数；
  - 显式传入 `cohere(..., boost=0.6)` 或 `boost=0` 仍严格遵守调用方参数；
  - `UnitHit` 新增字段带默认值 `term_weights: tuple[tuple[str, float], ...] = ()`，兼容既有构造；
  - `score_of(frag, sid, by=None)`、`top(frag, n, by=None)`、`_rank(frag, limit)` 无新关键字参数时保持既有调用签名兼容。
- **临时开关清理与复现原则**：`EvalContext.cohere_mutual_seeds` 仅作为 Phase 2 消融实验 A/B 开关引入；一旦数据证明种子互证有效，**在 Task 5 移除该开关前先登记 Phase 2 消融对应的 CodeSense git revision**（保证历史携带该字段的导出脚本可切回对应 revision 复现），再直接删除该开关、将种子互证固化为 `cohere` 的内置默认逻辑（不留多余配置项）。
- 严格 TDD：每项任务先写失败单测并确认按预期失败，再最小实现直至绿灯；完成后三项门禁全绿：`ruff check .`、`ruff format --check .`、`pytest`。
- 未获授权不提交或推送；完整实现、完成 Phase 2 消融与开关收尾后再一次性更新 `CHANGELOG.md`。

## Review Focus

1. **种子互证正确性与复杂度**：验证 3 节点纯 `calls` 图 `A -> B -> C` 中互连种子 `A`/`B` 均获 coherence、孤立噪声种子 `D` 不自加分、非种子 `C` 正常获分，验证 `hops=2` 最近其他种子语义（`A—B—C` 全种子不命中、`A—mid—C` 命中 `{A, C}`），且 BFS 复杂度为 $O(V + E)$。
2. **结构化去重键真实性**：所有跨单元去重测试通过真实 `match()` 构造 evidence，覆盖 `exact`、`expansion`（归一到同一索引词 `surface.target`）、同复合词 `subtoken` 与**复合词部分重叠（`job_backend | job`、`job_backend | job_worker`）**，不手造带引号的 `detail`。
3. **无二次去重算术验证**：包含 `match | match -> cohere -> rank_score` 组合单测，验证 `raw=0.8 -> dedup=0.4 -> cohere(0.15)=+0.06 -> final=0.46`（而非 `0.43`）。
4. **线上 / 批量重放 / 独立导出三端一致**：在非默认 `context_overrides` 下，验证 `search`、`replay_evaluation` 与 `export_debug_scripts` 产出的排序与指标完全一致；同时验证 `planned` 未受本轮改动影响。
5. **生产契约下的 2×2×2 + 种子互证消融**：保留脚本内显式 `boost` 参数，诚实披露指标权衡与每条 query 涨跌，重算同口径 `lexical` 基线，并在 Python + Java 双数据集上通过底线门禁。

---

## 文件与职责

| 文件 | 操作与职责 |
| --- | --- |
| `codesense/ql/frag.py` | `UnitHit` 新增可选结构化字段 `term_weights: tuple[tuple[str, float], ...] = ()`（冻结元组，记录每个落地索引词的封顶后权重，保持可哈希与向后兼容）。 |
| `codesense/ql/satisfiers/base.py` | `collect_term_hits` 在构造 `UnitHit` 时写入归一化落地索引词及其封顶后权重 `term_weights`：`exact`/`expansion` 写 `((surface.target.casefold(), score),)`，`subtoken` 合并时按子词汇总原始分并乘以 `min(cap, total) / total` 写有序元组。 |
| `codesense/ql/context.py` | `EvalContext` 新增候选参数与 `__post_init__` 校验：`cohere_boost: float = 0.15`、`dedup_cross_unit_terms: bool = True`、`low_priority_kind_weight: float = 0.5`，以及 Phase 2 消融用临时字段 `cohere_mutual_seeds: bool = True`（消融确认有效后于 Task 5 移除）。 |
| `codesense/ql/operators/hop.py` | 新增纯标准库辅助 `_mutual_seed_distances(edges, seeds, direction, limit, kinds, min_confidence) -> dict[int, int]`（单次双源标记 BFS，$O(V+E)$：非种子返回到最近种子的距离，种子返回到最近**其他不同种子**的距离）。 |
| `codesense/ql/operators/select.py` | 新增纯标准库 `rank_score(...)`（支持 `dedup_cross_unit` 与 `kind_multipliers`，且**不再二次缩放 `coherence`**）；`top(...)` 透传可选参数；`cohere(..., boost: float | None = None)` 读取 `ctx.cohere_boost`，使用 `dedup_cross_unit=ctx.dedup_cross_unit_terms` 选种与算增益，并按 `ctx.cohere_mutual_seeds` 选择 `_mutual_seed_distances` 或既有 `reach`。 |
| `codesense/ql/operators/__init__.py` | 导出 `rank_score`（不暴露到生成脚本白名单）。 |
| `codesense/search.py` | 新增 `_kind_multipliers(ctx, target)`；`_cohere(..., boost: float | None = None)` 透传默认 `None`；`_namespace(ctx, judge=False, progress=None, operator_trace=None, *, target=None)` 保留 `operator_trace` 并绑定同口径 `top` / `score_of`；`_codegen` 透传 `target` 并在返回前 `top(answer, CODEGEN_CANDIDATE_LIMIT, ...)` 使用同一口径；`_rank(frag, limit, *, ctx=None, target=())` 复用 `rank_score`；`search()` 仅对非 `planned` 路线（`codegen`/`ultra-codegen`/`lexical`）以及 `_backfill_codegen` / `_intent_fallback_decision` / `_judge` 透传 `ctx` 与 `effective_target`。 |
| `codesense/llm/codegen.py` | 同步 `_BASE_OPERATOR_SPEC` 中 `cohere` 默认 `boost=0.15` 说明。 |
| `evaluation/script_replay.py` | 新增共享白名单校验 `_validate_context_overrides`（加入 `cohere_boost`、`dedup_cross_unit_terms`、`low_priority_kind_weight` 及临时 `cohere_mutual_seeds`）；`finalize_replay` 提前解析生效 `target`，对 `top(answer, 20, ...)` 与 `_rank(frag, limit, ctx=ctx, target=target)` 统一口径；`_replay_group` 向 `_namespace` 传入 `target=hint`；`export_debug_scripts` 支持 `context_overrides` 并在导出脚本中持久化与恢复 `context_overrides` 和 `target=hint`。 |
| `tests/unit/ql/test_select.py`、`tests/unit/test_search.py`、`tests/unit/evaluation/test_script_replay.py` | 补齐真实 `match()` 结构化去重、种子互证与孤立种子不自加分、无二次去重组合算术、全链路及非默认 `context_overrides` 三端一致性、`planned` 隔离性等测试。 |

依赖顺序：Task 1 → Task 2 → Task 3 → Task 4 → Phase 2 消融 → Task 5（定参与移除临时开关）。

---

## Phase 1：代码实现与单元测试

### Task 1: `EvalContext` 参数、`cohere` 强度校准与 $O(V + E)$ 种子互证

**Files:** Modify `codesense/ql/context.py`, `codesense/ql/operators/hop.py`, `codesense/ql/operators/select.py`, `codesense/search.py`, `codesense/llm/codegen.py`, `tests/unit/ql/test_select.py`, `tests/unit/test_search.py`。

**Interfaces & Algorithm:**
- `EvalContext` 新增字段及 `__post_init__` 校验：
  - `cohere_boost: float = 0.15`（须非 `bool`、有限且 `>= 0`）
  - `dedup_cross_unit_terms: bool = True`（须 `bool`）
  - `low_priority_kind_weight: float = 0.5`（须非 `bool`、有限且 `0.0 <= v <= 1.0`）
  - `cohere_mutual_seeds: bool = True`（须 `bool`；Phase 2 消融用临时开关，验证有效后于 Task 5 移除并固化为内置行为）
- `codesense/ql/operators/hop.py::_mutual_seed_distances(edges, seeds, direction, limit, kinds, min_confidence) -> dict[int, int]`：
  - 单次双源标记多源 BFS，记录每个节点至多 2 个**不同来源种子**的最短距离 `first[v] = (origin1, d1)`、`second[v] = (origin2, d2)`；
  - 初始化每个种子 `s`：`first[s] = (s, 0)`，入队 `(s, s, 0)`；
  - 出队 `(node, origin, d)`，若 `d >= limit` 跳过；对每个邻居 `nxt`：
    - 若 `nxt not in first`：`first[nxt] = (origin, d + 1)` 并入队；
    - 否则若 `first[nxt][0] != origin` 且 `nxt not in second`：`second[nxt] = (origin, d + 1)` 并入队；
  - 返回距离表：对非种子 `v` 取 `first[v][1]`；对种子 `s` 若在 `second` 中取 `second[s][1]`（到最近**其他种子**的最短跳数），若不在 `second` 中则不返回（孤立种子不自加分；若 `lo == 0` 则种子本身仍满足 `0 <= d <= hi`，由调用方处理）。
- `cohere(frag, ctx, *, seeds=20, boost: float | None = None, edge=("calls", "contains"), hops=(1, 2), _trace=None) -> Frag`：
  - `effective_boost = ctx.cohere_boost if boost is None else boost`，保留有限非负非 `bool` 校验与 `effective_boost == 0` 短路；
  - 当 `ctx.cohere_mutual_seeds` 且 `lo >= 1` 时，利用 `_mutual_seed_distances` 计算 `near` 节点集（保持 `_trace` 观测语义）；否则走既有 `reach`（用于 Phase 2 A/B 对照）。
- `codesense/search.py::_cohere(frag, ctx, seeds=20, boost: float | None = None, *, progress=None)` 默认 `boost=None` 并透传给 `cohere`。
- `codesense/llm/codegen.py::_BASE_OPERATOR_SPEC` 中 `cohere` 默认 `boost` 文档同步为 `0.15`。

- [x] **Step 1: 写失败测试。** 在 `tests/unit/ql/test_select.py` 新增：
  - `test_cohere_uses_context_default_boost_and_honors_explicit_override`：验证默认 `EvalContext` 使用 `0.15`，`EvalContext(..., cohere_boost=0.3)` 使用 `0.3`，显式 `cohere(..., boost=0.6)` 仍使用 `0.6`；
  - `test_eval_context_validates_stage_b_ranking_parameters`：验证非法 `cohere_boost`（`-0.1`、`True`、`nan`）、`low_priority_kind_weight`（`-0.1`、`1.5`、`True`）、非 bool 开关均抛 `ValueError`；
  - `test_cohere_mutual_seeds_boosts_connected_seeds_but_not_isolated_seed`：
    - 构造纯 `calls` 边图（无 `contains`）：`A(1.0) -> B(0.9) -> C(0.7)` 与孤立节点 `D(0.85)`，设 `seeds=3`（种子为 `{A, B, D}`）、`boost=0.6`、`hops=(1, 2)`；
    - 断言 `cohere_mutual_seeds=True` 时：`A` 与 `B` 互相 1 跳可达均获得 `+60%`（`A=1.60 > B=1.44 > C=1.12 > D=0.85`），**`C` 不会反超 `A`/`B`，孤立种子 `D` 不自加分**；
    - 断言 `cohere_mutual_seeds=False` 时复现旧种子排除行为（`A`/`B`/`D` 均无 coherence，`C` 以 `1.12` 反超 `A` 成第一）；
    - 额外覆盖 `hops=2` 最近其他种子语义：① 3 种子链 `A—B—C`（三者均为种子）下最近其他种子距离均为 `1`，`hops=2` 不命中任何节点（与 `reach` 最近距离语义一致）；② `A—mid—C`（仅 `A`/`C` 为种子）下最近其他种子距离为 `2`，`hops=2` 命中 `{A, C}`。
- [x] **Step 2: 运行失败用例。** `pytest tests/unit/ql/test_select.py -k "cohere or stage_b" -q`，确认新增用例失败。
- [x] **Step 3: 最小实现。**
  - 修改 `codesense/ql/context.py`、`codesense/ql/operators/hop.py`、`codesense/ql/operators/select.py`、`codesense/search.py::_cohere`、`codesense/llm/codegen.py::_BASE_OPERATOR_SPEC`；
  - 更新 `tests/unit/ql/test_select.py` 中 2 处依赖旧默认 `0.6` 的断言（`test_cohere_operator_matches_legacy_lexical_coherence`、`test_cohere_integer_hops_means_exact_distance`），并核实 `tests/unit/test_search.py` 中显式 `boost=0.6` 用例保持原断言通过。
- [x] **Step 4: 验证。** `pytest tests/contract/test_ql_isolation.py tests/unit/ql/test_select.py tests/unit/llm/test_codegen_prompt.py -q`，确认全绿。

---

### Task 2: 结构化 `UnitHit.term_weights`、`rank_score`（单次按单落地词去重）与 `cohere` 集成

**Files:** Modify `codesense/ql/frag.py`, `codesense/ql/satisfiers/base.py`, `codesense/ql/operators/select.py`, `codesense/ql/operators/__init__.py`, `tests/unit/ql/test_select.py`。

**Interfaces & Exact Semantics:**
- `codesense/ql/frag.py::UnitHit` 新增字段：
  - `term_weights: tuple[tuple[str, float], ...] = ()`（每个落地索引词的封顶后权重元组；保留默认值以兼容非词法 `UnitHit`）。
- `codesense/ql/satisfiers/base.py::collect_term_hits`：
  - `exact` 与 `expansion`：`term_weights=((surface.target.casefold(), score),)`；
  - `subtoken` 合并后的 `UnitHit`：按 `surface.target.casefold()` 汇总子词原始分 $w_i$（总和 $T = \sum w_i$），封顶分 $C = \min(\text{cap}, T)$，按 $\text{scale} = C / T$（$T > 0$）等比保留封顶后单词贡献，存为 `tuple((term, w * scale) for term, w in sorted(by_term.items()))`（严格满足 $\sum \text{term\_weights} == \text{hit.score}$）；
  - 明确语义：**按单个落地索引词（`surface.target`）去重**，既可消除 `"indexer"`（expansion 落地 `"index"`）与 `"index"`（exact 落地 `"index"`）的重复计分，也可消除 `job_backend | job`、`job_backend | job_worker` 等复合词部分重叠。
- `codesense/ql/operators/select.py::rank_score(frag, symbol_id, *, by=None, dedup_cross_unit=False, kind_multipliers=None) -> float`：
  - 若 `by is not None`：直接返回 `ev.scores.get(by, 0.0)`（保持单通道查询纯粹性）；
  - 若 `by is None`：
    - 将 `ev.scores` 分为词法/检索单元 `lex_units`（非 `"coherence"` 且不以 `"boost:"` 开头）与结构通道（`"coherence"`、`"boost:*"`）；
    - 当 `not dedup_cross_unit` 或 `len(lex_units) <= 1`：`lex_total = sum(lex_units.values())`，结构通道直接相加（与旧 `score_of` 数学严格等价，单 unit 零额外开销）；
    - 当 `dedup_cross_unit` 且 `len(lex_units) > 1`：
      1. 一次线性扫描 `ev.unit_hits`（跳过 `signal == Evidence.COMBINED`、`"structural"`、`"coherence"`、`"boost:*"`），展开每条 `hit` 的 `term_weights`（为空时回退 `((hit.detail.casefold(), hit.score),)`），按 `hit.unit` 收集单落地词条目 `((term, hit.field), w)`；
      2. 按单位分降序（同分按单位名稳定排序）遍历 `lex_units`，维护已见单落地词集合 `seen_keys: set[tuple[str, str]]`；
      3. 对每个 unit，计算未见过单落地词权重占比 `novel_w / total_w`（无明细记录或 `total_w <= 0` 时占比 `1.0`），累加 `lex_total += scores[u] * frac`，并将该 unit 的所有 `(term, field)` 写入 `seen_keys`；
      4. **直接加上 `"coherence"` 与 `"boost:*"`，严禁对 `"coherence"` 再乘 `lex_total / raw_lex`**（去重只在 `cohere` 算增益和 `rank_score` 算基础分时各执行一次对应阶段，绝不二次扣分）；
    - 若 `kind_multipliers` 非空且 `element.kind in kind_multipliers`：最终得分乘以 `kind_multipliers[element.kind]`。
- `top(frag, n, *, by=None, dedup_cross_unit=False, kind_multipliers=None) -> Frag` 改用 `rank_score(...)` 排序。
- `cohere(...)` 内部选种与计算增益：
  - 选种：`top_op(frag, seeds, dedup_cross_unit=ctx.dedup_cross_unit_terms)`；
  - 增量：`rank_score(frag, sid, dedup_cross_unit=ctx.dedup_cross_unit_terms) * effective_boost`。

- [x] **Step 1: 写失败测试。** 在 `tests/unit/ql/test_select.py` 新增（全部基于真实内存索引与 `match()` 生成 evidence，不手造带引号的 `detail`）：
  - `test_rank_score_deduplicates_exact_expansion_and_subtoken_hits_from_real_match`：
    - 在内存 `EvalContext` 中构建符号、postings 与 expansion（例如 `indexer -> index` prefix/stem 扩展，以及复合词 `job_backend`、`job_worker` 拆分为 `job`/`backend`/`worker` subtoken）；
    - 分别验证：① 两个 `match()` 均 exact 命中 `title`@`name` 时去重只计一次；② 一个 `match("indexer")`（expansion 落地 `index`）与一个 `match("index")`（exact 落地 `index`）合并时正确识别同一落地词并去重；③ 两个 `match("job_backend")`（同复合词 subtoken）合并时正确去重；④ **`match("job_backend") | match("job")`**（含高低分双向顺序：重复的 `job` 被完整扣掉，高分 `job` 在前时 `job_backend` 仅保留 `backend` 的封顶后占比）；⑤ **`match("job_backend") | match("job_worker")`**（共享 `job` 被扣掉，仅保留 `worker` 的封顶后占比）；⑥ 同一节点在两个 unit 命中不同词（如 `solr`@`name` 与 `http`@`doc`）时完整保留异词累加分；
  - `test_rank_score_does_not_double_deduplicate_coherence`（**组合算术测试**）：
    - 构造通过真实 `match | match` 产生重复命中（设单 unit 分 `s`，未去重 `2s`，去重后 `s`）的节点，经 `cohere(..., boost=0.15)` 后调用 `rank_score(..., dedup_cross_unit=True)`；
    - 精确断言最终得分为 `s + s * 0.15 = 1.15 * s`（严禁出现二次缩放后的 `1.075 * s`）；
  - `test_rank_score_applies_kind_multipliers_without_deleting_nodes`：验证 `kind_multipliers={"variable": 0.5, "field": 0.5}` 仅降权不删节点，且纯 `variable` 片段内部顺序不变；
  - `test_cohere_uses_dedup_scores_when_selecting_seeds`：验证 `ctx.dedup_cross_unit_terms=True` 时，靠重复词叠分的节点不会抢占异词共振节点的种子名额。
- [x] **Step 2: 运行失败用例。** `pytest tests/unit/ql/test_select.py -k "deduplicates_exact or double_deduplicate or kind_multipliers or dedup_scores" -q`，确认失败。
- [x] **Step 3: 最小实现。** 更新 `codesense/ql/frag.py`、`codesense/ql/satisfiers/base.py`、`codesense/ql/operators/select.py`、`codesense/ql/operators/__init__.py`。
- [x] **Step 4: 验证。** `pytest tests/contract/test_ql_isolation.py tests/unit/ql/test_select.py tests/unit/ql/test_satisfiers.py -q`（若 `test_satisfiers.py` 存在则一并跑，否则跑 `tests/unit/ql/`），确认全绿。

---

### Task 3: 在 `search.py` 接入软降权并补齐全链路截断/排序一致性（保持 `planned` 隔离）

**Files:** Modify `codesense/search.py`, `tests/unit/test_search.py`。

**Interfaces & Complete Call-Site Checklist:**
- `_LOW_PRIORITY_KINDS = ("variable", "field")`
- `_kind_multipliers(ctx: EvalContext, target: tuple[str, ...] | None) -> Mapping[str, float] | None`：
  - 当 `ctx.low_priority_kind_weight >= 1.0` 时返回 `None`；
  - 当 `target` 非空且包含 `"variable"` 或 `"field"` 时返回 `None`；
  - 否则返回 `{"variable": ctx.low_priority_kind_weight, "field": ctx.low_priority_kind_weight}`。
- `_namespace(ctx: EvalContext, judge: bool = False, progress: Progress | None = None, operator_trace: list[dict[str, object]] | None = None, *, target: tuple[str, ...] | None = None)`：
  - **严格保留既有 `operator_trace` 参数与位置参数兼容**；
  - 将脚本内可见的 `top` 绑定为默认带 `dedup_cross_unit=ctx.dedup_cross_unit_terms` 与 `kind_multipliers=_kind_multipliers(ctx, target)`（仍允许调用方显式传 `by=...`）；
  - 将脚本内可见的 `score_of` 同步绑定为带同一 `dedup_cross_unit` 与 `kind_multipliers`（当 `by is None` 时）。
- `_codegen(...)`（覆盖先前遗漏的公共截断点）：
  - 调用 `_namespace(ctx, judge=judge, progress=progress, operator_trace=operator_trace, target=target)`；
  - 返回前（原 `L1264`）先确定 `returned_target = target if target is not None else _returned_target(answer)`，再调用 `top(answer, CODEGEN_CANDIDATE_LIMIT, dedup_cross_unit=ctx.dedup_cross_unit_terms, kind_multipliers=_kind_multipliers(ctx, returned_target))`，避免在进入 `_rank` 前把本应排在前 20 的函数提前截断。
- `_rank(frag: Frag, limit: int, *, ctx: EvalContext | None = None, target: tuple[str, ...] = ()) -> list[Hit]`：
  - `ctx is not None` 时使用 `rank_score(frag, sid, dedup_cross_unit=ctx.dedup_cross_unit_terms, kind_multipliers=_kind_multipliers(ctx, target))` 排序并输出 `Hit.score`；
  - `ctx is None` 时回退 `score_of(frag, sid)`（兼容既有单测及本轮隔离的 `planned` 路径）。
- `search()` 与辅助路径：
  - 当 `route != "planned"`（即 `codegen`、`ultra-codegen`、`lexical`）时：
    - `_rank(frag, limit, ctx=ctx, target=effective_target)`；
    - `_backfill_codegen` 内部 `_rank(lexical, len(lexical), ctx=ctx, target=target)`；
    - `_intent_fallback_decision` 与 `_judge` 中的 `top(...)` / 排序同步透传 `dedup_cross_unit` 与 `kind_multipliers`（保持开启 judge 时一致）；
  - 当 `route == "planned"` 时：调用 `_rank(frag, limit)`（不传 `ctx`），保证 `planned` 本轮零改动、隔离对比。

- [x] **Step 1: 写失败测试。** 在 `tests/unit/test_search.py` 新增：
  - `test_default_ranking_softly_demotes_variables_and_fields_below_functions`：验证默认 `target=None` 下 `variable`/`field` 软降权而不被删除，`low_priority_kind_weight=1.0` 时恢复原序；
  - `test_explicit_variable_or_field_target_disables_kind_penalty`：验证 `target="variable"` / `"field"` 时不降权；
  - `test_script_top_and_codegen_return_limit_use_stage_b_ranking`：构造超过 `CODEGEN_CANDIDATE_LIMIT`（20）个重复叠分 `variable` 节点 + 1 个异词 `function` 节点，验证脚本内 `top(...)` 与 `_codegen()` 返回前 `top(answer, CODEGEN_CANDIDATE_LIMIT)` 均不会误截断 `function`；
  - `test_planned_route_remains_isolated_from_stage_b_ranking`：验证 `planned` 路线最终排序不受 `EvalContext` 的 Stage B 开关影响（与本轮范围声明一致）。
- [x] **Step 2: 运行失败用例。** `pytest tests/unit/test_search.py -k "softly_demotes or disables_kind_penalty or codegen_return_limit or planned_route_remains_isolated" -q`，确认失败。
- [x] **Step 3: 最小实现。** 按上述清单更新 `codesense/search.py`。
- [x] **Step 4: 验证。** `pytest tests/unit/test_search.py tests/unit/test_evaluation_script.py -q`，确认全绿。

---

### Task 4: `evaluation/script_replay.py` 完整重放/导出一致性与全量门禁

**Files:** Modify `evaluation/script_replay.py`, `tests/unit/evaluation/test_script_replay.py`。

**Interfaces & Complete Call-Site Checklist:**
- 新增共享校验函数 `_validate_context_overrides(context_overrides: Mapping[str, object] | None) -> dict[str, object]`：
  - 白名单包含既有 5 个 term-resolution 开关，以及 Stage B 开关：
    - `"cohere_boost"`
    - `"dedup_cross_unit_terms"`
    - `"low_priority_kind_weight"`
    - `"cohere_mutual_seeds"`（Phase 2 消融用临时项，Task 5 移除）
  - 提前校验未知键与非法值（同时依赖 `EvalContext.__post_init__` 强校验）。
- 新增共享 target 提示解析 `_understanding_target_hint(route: str, understanding: Mapping[str, object] | None) -> tuple[str, ...] | None`（避免在 `finalize_replay`、`_replay_group`、`export_debug_scripts` 重复写 3 份解析逻辑）。
- `finalize_replay(...)`（覆盖先前遗漏的 `L155` 公共截断点）：
  - 在非报错分支先算 `target = hint if hint is not None else _returned_target(answer)`，再 `target = target if target is not None else _query_target(query)`；
  - 截断改为 `frag = top(answer, 20, dedup_cross_unit=ctx.dedup_cross_unit_terms, kind_multipliers=_kind_multipliers(ctx, target))`（与 `_codegen` 返回截断及线上一致）；
  - 最终排序改为 `primary_hits = _rank(frag, limit, ctx=ctx, target=target)`。
- `_replay_group(...)`：
  - 传入 `_namespace(ctx, judge=False, target=_understanding_target_hint(execution_route, target.understanding))`（注意区分 `ultra-codegen` 降级回 `codegen` 的 `execution_route`）。
- `export_debug_scripts(eval_json, query_id, *, out_dir, indexes_dir, context_overrides=None)`：
  - 接受并校验 `context_overrides`，在预检与导出的独立 Python 调试脚本中同时通过 `dataclasses.replace(_replay_context, **_replay_overrides, judge=_ReplayNullJudge())` 恢复 `context_overrides`，并将 `_replay_target_hint` 传给 `_namespace(_replay_context, judge=False, target=_replay_target_hint)`，保证独立导出脚本在非默认参数下与线上、批量重放零漂移。

- [x] **Step 1: 写失败测试。** 在 `tests/unit/evaluation/test_script_replay.py` 新增：
  - `test_replay_accepts_stage_b_context_overrides_and_rejects_invalid_values`：验证 Stage B 白名单合法写入 `config["context_overrides"]`，非法键/非法值抛 `ValueError`；
  - `test_online_batch_replay_and_exported_script_match_under_non_default_overrides`：
    - 构造含 >20 个重复叠分 `variable` 与异词 `function` 的微型索引；
    - 传入非默认 `context_overrides={"cohere_boost": 0.25, "dedup_cross_unit_terms": True, "low_priority_kind_weight": 0.4, "cohere_mutual_seeds": True}`；
    - 断言**线上 `search`、批量 `replay_evaluation`、以及执行 `export_debug_scripts` 导出的独立 `.py` 脚本**三者产出的 hits 顺序与分数完全一致，且与全关基线（`cohere_boost=0.6, dedup=False, var=1.0, mutual=False`）形成清晰可复现对照。
- [x] **Step 2: 运行失败用例。** `pytest tests/unit/evaluation/test_script_replay.py -k "stage_b_context_overrides or exported_script_match" -q`，确认失败。
- [ ] **Step 3: 最小实现。** 更新 `evaluation/script_replay.py`。
- [ ] **Step 4: 全量门禁验证。** 激活 `codesearch` 后依次执行：
  - `pytest tests/contract/test_ql_isolation.py`
  - `ruff check .`
  - `ruff format --check .`
  - `pytest`
  确认全部通过。

---

## Phase 2：生产契约完整消融、双语言回归与收尾定参（手工触发）

完成 Task 1–4 且全量门禁绿灯后，严格按生产契约（**保留脚本内显式 `cohere(..., boost=...)` 参数**）执行离线消融：

### Step 2.1：Python 完整 2×2×2 消融 + 种子互证 A/B 对比
在 `outputs/taskflow_python/codesense-evaluation-1205-2.json` 上通过 `replay_evaluation(..., context_overrides=...)` 运行：
1. **基线核验**：`{"cohere_boost": 0.6, "dedup_cross_unit_terms": False, "low_priority_kind_weight": 1.0, "cohere_mutual_seeds": False}` 必须与 `1205-2` 32/32 条零漂移；
2. **完整 2×2×2（8 组合）矩阵**（固定 `cohere_mutual_seeds=False` 测清原三因子交互，再叠加 `cohere_mutual_seeds=True` 测种子互证增量；若 `0.15` 与 `0.20` 接近可加测 `0.20`）：
   - `cohere_boost ∈ {0.6, 0.15}`
   - `dedup_cross_unit_terms ∈ {False, True}`
   - `low_priority_kind_weight ∈ {1.0, 0.5}`
   - 种子互证 A/B：`cohere_mutual_seeds ∈ {False, True}`（至少在基线 `0.6` 与最优组合 `0.15` 下各测一次，直接分离“种子排除效应”与“降低强度效应”）
3. **输出要求**：
   - 完整指标表：`File@20`、`MRR`、`Fn@5 / @10 / @20`、`Cls@20`、`ClsF1`（区分 `primary` 与 `final`）；
   - **逐题涨跌明细（per-query delta）**：列出每一项正向收益与负向退化的 `query_id` 及具体原因（重点核查 Case 4、Case 9 的显式 `boost=0.6`，Case 14 的 `solr_update`，以及此前出现权衡的 `Cls@20` 与 `ultra-codegen FileRec`）。

### Step 2.2：Java 跨语言回归验证
在 `outputs/open_swe_traces/codesense-evaluation-1204.json` 上对比：
- `Stage A 基线` vs `Python 胜出候选组合`（含种子互证开/关 A/B）；
- 若某候选组合在 Java 上出现退化，回退微调候选默认值（如 `cohere_boost` 调至 `0.20` 或调整 `low_priority_kind_weight`），**绝不引入语言特判**。

### Step 2.3：验收标准与负向红线（均为绝对百分点 `pp`）
以下幅度均指**绝对百分点变化**（percentage points，记作 `pp`，例如 `31.99% → 36.99%` 为 `+5.0 pp`）。任一候选默认组合要成为最终默认，须同时满足：
1. **Python 核心收益**：`codegen` 与 `ultra-codegen` 的 `Fn@20` 与 `MRR` 均较 `1205-2` 显著提升（`Fn@20 >= +5.0 pp` 且 `MRR >= +3.0 pp`）；
2. **权衡回撤红线**：诚实接受轻微结构性权衡，但单指标回撤不得突破红线——`File@20` 回撤上限 `<= 2.0 pp`；`Cls@20` 回撤上限 `<= 6.5 pp`（8 条含类题下约至多半题回撤，并在 per-query 报告中逐题归因；若超过上限，则必须依据 8 组合消融表调小降权力度或回退对应因子，不可放行）；
3. **Java 无明显退化**：`open_swe_traces` 上 `File@20`、`Fn@20`、`Cls@20`、`MRR` 各项回撤均 `<= 2.0 pp`；
4. **同口径基线校准**：按最终选定默认值同步重跑 `lexical`（离线或在线），避免拿新版 `codegen`/`ultra-codegen` 去和旧版 `lexical` 比较；`planned` 保持本轮隔离口径并在对比表中显式注明。

---

### Task 5: 固化胜出默认参数、移除临时 `cohere_mutual_seeds` 开关并更新 `CHANGELOG.md`

> 仅在 Phase 2 消融数据产出的胜出配置确认后执行。

**Files:** Modify `codesense/ql/context.py`, `codesense/ql/operators/select.py`, `evaluation/script_replay.py`, `codesense/llm/codegen.py`, 相关单元测试, `CHANGELOG.md`。

- [x] **Step 1: 记录消融复现 revision，再固化种子互证逻辑（如数据证明有效）。**
  - 删除开关前，先在 Phase 2 消融记录与 `CHANGELOG.md` 草稿中登记本次 Phase 2 消融对应的 CodeSense git revision（明确注明历史携带 `cohere_mutual_seeds` 的导出脚本需切回该 revision 复现）；
  - 删除 `EvalContext.cohere_mutual_seeds` 与 `evaluation/script_replay.py` 白名单中的 `"cohere_mutual_seeds"`；
  - 将 `cohere` 内部 `lo >= 1` 分支直接固定为 `_mutual_seed_distances`（不再保留布尔分支与配置开关），同步精简单测。
  - （若数据意外证明种子互证无效或退化，则回退移除 `_mutual_seed_distances` 与开关，在报告中记录消融结论。）
- [x] **Step 2: 锁定胜出默认值并同步文档。**
  - 将 `EvalContext` 中 `cohere_boost`、`dedup_cross_unit_terms`、`low_priority_kind_weight` 调整为 Phase 2 胜出组合，同步 `codesense/llm/codegen.py` 中的默认 `boost` 注释。
- [ ] **Step 3: 终态门禁验证。**
  - `pytest tests/contract/test_ql_isolation.py`
  - `ruff check .`
  - `ruff format --check .`
  - `pytest`
- [ ] **Step 4: 更新 `CHANGELOG.md` 与在线确认。**
  - 记录 Stage B 最终落地参数、双语言消融结果与本轮范围（`planned` 留待后续对齐）；
  - 冻结 `outputs/taskflow_python/codesense-task-query-1204.jsonl` 跑在线报告（`codesense-evaluation-1206.json`），确认全链路表现后切入 **`ultra-codegen` 新两阶段（Retrieval Brief + Grounded Probe）** 升级。

## 本轮实施与验收记录（2026-12-06）

- Task 1–4 实现及相关 759 个测试通过；完整 pytest 为 1857 passed / 4 failed / 118 deselected，失败与修改前基线完全相同（CodeGraph 超时、viewer 默认路径、CodeGraph 输出路径、query mining 输出路径）。ruff、格式与 QL 隔离通过，完整门禁仍未全绿。
- Python 16 格主矩阵 + 3 组微调共 19 配置；基线 32/32 条的命中顺序、分数及完整指标零漂移。Java 基线零漂移，入选默认在两组报告上逐题复现入选变体。
- Task 5 依负向实验分支移除种子互证及临时开关，最终 cohere_boost=0.20、dedup_cross_unit_terms=True、low_priority_kind_weight=0.5；planned 保持隔离。
- Python codegen/ultra-codegen Fn@20 为 42.41%/45.76%，MRR 为 64.72%/70.90%；Java codegen 三类 Recall 持平、MRR -1.32 pp，在红线内。种子互证 Java A/B 额外导致 codegen File -16.67 pp、Fn -14.29 pp，故不固化该算法。
- 记录位于 outputs/replay/stage-b-2026-12-06/README.md、acceptance.json、matrix-summary.json、逐题差值与 java-mutual-ab.json；同口径 lexical 已重算。
- 复现采用 dirty HEAD f8438bf + provenance.json + phase2-source.tar.gz 的精确源码归档，未创建提交；单独 checkout HEAD 不能恢复实验中未提交的变更。
- 真实模型在线确认仍留待手工触发，未覆盖 benchmark、索引及既有报告，未提交或推送。
