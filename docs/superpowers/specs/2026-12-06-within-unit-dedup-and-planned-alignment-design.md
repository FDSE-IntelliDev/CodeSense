# Stage B 收尾：单单元同落地词去重与 `planned` 排序口径统一设计

日期：2026-12-06。状态：设计定稿，配套实施计划见 [2026-12-06-within-unit-dedup-and-planned-alignment.md](../plans/2026-12-06-within-unit-dedup-and-planned-alignment.md)；代码已实现并完成审查修复；离线效果验收未通过，用户确认保留实现与新默认，详细执行结果见配套计划。

> 本文承接 [2026-12-06 Stage B 设计](2026-12-06-stage-b-ranking-and-cross-language-cohere-design.md) 与在线验收报告 `outputs/taskflow_python/codesense-evaluation-1206.json`。
> 本轮只做两项通用、无特判的底层排序基础设施收尾：① 补齐“单 unit 内同一落地倒排词条不重复计分”的 IR 基础不变量；② 将 Stage B 期间刻意隔离的 `planned` 路线统一到同一套 `cohere` 与 `rank_score` 评分内核，消除临时特判。
> **不改 Prompt、不微调 Stage B 已定参数、不引入任何语言或特定词黑名单**；更高阶的 `ultra-codegen` 两阶段检索（Retrieval Brief + Grounded Probe）留待后续 Stage C 独立推进。

---

## 1. 背景与问题证据

### 1.1 在线报告 `1206` 暴露的单 unit 重复叠分 bug

Stage B 上线后，在 `outputs/taskflow_python/codesense-evaluation-1206.json` 上，`lexical`、`codegen` 与 `ultra-codegen` 的 Function 指标均大幅提升（`codegen Fn@20: 31.99% → 45.91%`，`ultra-codegen Fn@20: 23.66% → 36.01%`），但新生成脚本暴露了一个与跨单元去重正交的底层缺陷——**单 `match()` 内部对同一落地倒排记录的重复计分**：

| 真实案例（`1206`） | 脚本单 `match()` 写法 | 实际运行时叠分路径 | 直接后果 |
| --- | --- | --- | --- |
| **Case 8 (`ultra-codegen`)** | `match({"repr": 0.8, "representation": 0.8, ...})` | `"repr"`（exact）与 `"representation"`（prefix 扩展）在 `collect_term_hits` 中分别向 `found[X]` 追加命中，**两次落地到同一个倒排词 `(X, name, "repr")` 与 `(X, signature, "repr")`**；随后 `eval_unit` 将 4 条证据全部喂进 `noisy_or`，把全仓普通 `__repr__` 方法从正常 `~0.338` 灌水抬至 **`0.5382`**。 | 全仓 19 个无关 `__repr__` 占据 `#2 ~ #20`，将金答案 `DistributionInfo`（`0.509`）与 `distribution`（`0.544`）彻底挤出 Top 20，该题全指标跌至 **0%**。 |
| **Case 1 (`ultra-codegen`)** | `match({"MARC": 1.0, "marc": 1.0, ...})` | 大小写两个 `Term` 分别命中 `(Y, name, "marc")` 两次并双双进入 `noisy_or`，把无关 `match_marc_name` / `flip_marc_name` 叠至 `0.8431 / 0.7481`。 | 将 `openlibrary/catalog/marc/parse.py::read_author_person` 挤出 Top 20，`FnRec` 跌至 **0%**。 |

**为什么这不是针对 case 的过拟合，而是补齐已有不变量**：
- `noisy_or` 要求各条证据相互独立；同一个符号、同一个字段上的同一个索引词条 `(symbol_id, field, landed_term)` 在源码中是同一处物理事实，不应重复计数。
- `codesense/ql/term_resolution.py::TermResolver.resolved_postings`（L102–133）对**单个查询词**已经执行了“按 `(target, symbol_id, field)` 只保留一条最优路径”的不变量；`codesense/ql/satisfiers/base.py::collect_term_hits` 在外层 `for term in terms:` 循环时没有延续该不变量，导致多词落地到同一倒排词时绕过了去重。
- 相比“在查询词侧预判词形变体后删掉某个查询词”，在**落地倒排层去重**绝不误杀独立命中（例如同时存在含 `representation` 的 `DistributionRepresentation` 与只含 `repr` 的 `__repr__` 时，前者完整保留精确命中，后者自动去重），且天然兜住大小写、前后缀、子词、缩写及“两个不同查询词共同扩展到第三个索引词”的全部情况。

### 1.2 `planned` 临时隔离已结束，双套排序口径需统一

Stage B 为保证对照实验干净，刻意保留了 `planned` 路的旧逻辑：
1. `codesense/ql/compile/plan.py` 中 `Cohere` 仍把邻域节点写入 `state.boosted`，与显式图关系约束 `Boost` 共用硬编码 `BOOST = 0.6`，且选种与 `Narrow` 仍用未去重的 `score_of`（无 `low_priority_kind_weight` 软降权）；
2. `Cohere` 在 `plan.py` 中不写入 `Frag.evidence`，导致 `Narrow` 阶段生效的 coherence 在最终 `search.py::_rank` 时丢失；
3. `codesense/search.py` 存在 3 处 `ctx if route != "planned" else None` 临时隔离分支（L647、L669、L696）。

现在 Stage B 已完成 Python 与 Java 双数据集验收，继续保留两套打分内核只会制造维护债和跨路线口径漂移，应将 `planned` 轻量对齐到同一套底层评分内核。

---

## 2. 目标与非目标

### 本轮目标
1. **单 lexical satisfier 内按落地倒排词去重（`dedup_within_unit_terms`）**：在 `collect_term_hits` 中对同一 `(symbol_id, field, landed_term.casefold())` 按**单项词权重**选出最强贡献再重建保留部分（含普通命中与 `subtoken` 复合词部分重叠），补齐“单词内 → 单 lexical satisfier 内 → 跨 unit 间”三层去重体系，并通过 `EvalContext` 支持零漂移回放与单因子消融。
   - **明确边界**：该不变量保证范围为**单个 lexical-style `Satisfier`（`collect_term_hits`）内**——覆盖 `match()`、`_lexical`、`planned`、`codegen`、`ultra-codegen` 全部标准路径；自定义 `QueryUnit` 若显式挂载多个独立 `LexicalSatisfier`（例如使用 `combine="min"` 表达单元内交集），不在 `eval_unit` 层跨 satisfier 删词，以免破坏 `QueryUnit.combine` 语义。
2. **`planned` 路线统一到 Stage B 公共排序内核**：
   - `plan.py::Cohere` 直接复用规范算子 `cohere(...)`（自动读取 `ctx.cohere_boost` 与 `ctx.dedup_cross_unit_terms`，写入真实 `"coherence"` 证据）；显式图约束 `Boost` 保持独立 `state.boosted` 与 `BOOST = 0.6`；
   - `planner.py` 中**所有 `Narrow`（含 `judge=True` 语义判断前的截断与 `ProjectTarget` 后的最终截断）**统一传入 `target=spec.target`；`plan.py::Narrow` 与 `emit.py` 复用共享纯 QL 辅助 `low_priority_kind_multipliers` 与 `rank_score`，严格保持 `Plan.run(ctx)` 与 `to_script(plan, spec)` 执行等价；
   - 移除 `codesense/search.py` 中 3 处 `if route != "planned"` 隔离分支，使 `lexical`、`planned`、`codegen`、`ultra-codegen` 四路完全同口径。

### 非目标
- **不改任何 LLM Prompt**（不修改 `codegen.py`、`compiler.py`），不调整已锁定的 `cohere_boost=0.20`、`low_priority_kind_weight=0.5`。
- **不改索引格式（`FORMAT_VERSION`）**，不重建本地索引。
- **不写任何词表黑名单或语言特判**（禁止特判 `__repr__`、`__init__` 或 `if language == ...`）。
- **不在本轮重构 `planned` 的计划编译策略**（不修改 `planner.py` 的选单/拆图策略，只统一其打分与 `cohere` 执行口径）。
- **不在本轮混入 Stage C（`ultra-codegen` Retrieval Brief + Grounded Probe）**。

---

## 3. 详细设计

### 3.1 单 unit 内同落地词去重（`codesense/ql/satisfiers/base.py`）

#### 3.1.1 控制参数与默认策略
在 `codesense/ql/context.py::EvalContext` 中新增与 `dedup_cross_unit_terms` 对称的布尔控制项：
- `dedup_within_unit_terms: bool = True`（在 `__post_init__` 中校验为 `bool`）。
- 同步加入 `evaluation/script_replay.py::_validate_context_overrides` 的 `switches` 白名单，以保证：
  1. 传入 `dedup_within_unit_terms=False` 可对 `1206` 报告实现 **0.0000 漂移**复现；
  2. 可在 Python（`1206`）与 Java（`open_swe_traces/1204`）上执行干净的单因子离线 A/B 验收。

#### 3.1.2 统一去重规则（按 `(token, field)` 选最大单词贡献，覆盖 exact / expansion / normalized / subtoken 完整与部分重叠）
在 `collect_term_hits` 完成单个 lexical satisfier 内每个 `term` 的普通命中收集与 `subtoken` 封顶合并后，若 `ctx.dedup_within_unit_terms` 为真，对每个 `(symbol_id, field)` 内的候选 `UnitHit` 列表执行**两趟线性扫描去重**（仅针对同一字段；**不同字段如 `name` 与 `signature` 的命中保持独立，继续正常参与 `noisy_or` 互证**）：

> **为什么不能按整条 `hit.score` 贪心排序**：反例为 `job exact`（`job=0.3000`，总分 `0.3000`）与 `job_backend subtoken`（`job=0.1625, backend=0.1625`，总分 `0.3250`）。按整条总分排序会让总分更高的 `job_backend` 先占走 `job`，反而丢掉更强的 `job=0.3000`。必须先在每个 `(token, field)` 粒度上选出最强单项贡献，再重建各条 hit 的保留部分。

1. **前置信息保留**：在 `subtoken` 合并阶段，除按 `token = surface.target.casefold()` 汇总封顶后权重 `term_weights` 外，同时在局部映射中保留每个落地子词对应的可读明细 `token_details[token]`（如 `"backend←job_backend(subtoken)"`），以便部分裁剪时同步裁剪 `detail` 展示文本，不误导 `_why()`。
2. **第一趟（按 `token` 选出最大单项贡献胜者）**：
   - 遍历同一 `(symbol_id, field)` 下的每条候选 `(idx, hit, is_subtoken, token_details)` 及其 `term_weights` 中的每个 `(token, weight)`；
   - 对每个 `token` 维护唯一胜者 `winner[token]`，比较优先级严格确定性：
     1. **最大单项权重 `weight`**（高者胜）；
     2. 同分时优先非 `subtoken` 命中（直接命中优先于复合词拆分）；
     3. 仍同分时按字典序较小的 `hit.detail`（与输入顺序无关，保证完全确定性）。
3. **第二趟（按胜者归属重建每条 hit）**：
   - 对每条候选 `(idx, hit, ..., token_details)`，筛选归属于当前 hit 的落地词子集 `remaining = tuple((t, w) for t, w in hit.term_weights if winner[t].idx == idx)`：
     - **空集（`not remaining`）**：整条丢弃；
     - **完整保留（`len(remaining) == len(hit.term_weights)`）**：原样保留 `hit`；
     - **部分保留（多子词 `subtoken` 命中部分词被更强证据接管）**：构造裁剪后的 `UnitHit`：
       - `score = sum(w for _, w in remaining)`
       - `term_weights = remaining`
       - `detail = "; ".join(token_details[t] for t, _ in remaining)`
       - 若 `score >= ctx.min_hit_score` 则保留。
4. **不变量与复杂度**：
   - 任意保留下来的 lexical `UnitHit` 仍严格满足 $\sum_{(_, w) \in \text{term\_weights}} w == \text{hit.score}$；
   - 在单个 lexical satisfier 内，同一个 `(symbol_id, field)` 下的每个规范落地词 `token = surface.target.casefold()` 严格仅保留单项贡献最强的一条证据进入 `eval_unit` 的 `noisy_or`；
   - **时间复杂度**：对单字段命中数 `<= 1` 的符号直接跳过；命中数 `> 1` 时仅需两趟线性扫描 $O(H)$，**零排序开销**。

#### 3.1.3 典型场景走查
- **Case 8（`{"repr": 0.8, "representation": 0.8}` 命中 `__repr__`）**：
  - `name` 字段：`winner["repr"]` 选 `repr`（`0.23 > 0.18`），`representation` 丢弃；
  - `signature` 字段同理保留 `0.14`、丢弃 `0.11`；
  - 最终 `noisy_or(0.23, 0.14) ≈ 0.338`，跨字段互证完好无损，重复叠分彻底消失。
- **Case 1（`{"MARC": 1.0, "marc": 1.0}` 命中 `match_marc_name`）**：
  - 两者 `surface.target.casefold()` 均为 `"marc"`，在 `name` 字段仅保留 1 条。
- **单 satisfier 复合词部分重叠（覆盖低 / 中 / 高三档权重）**：
  - **高权 exact（`job=0.50` vs `job_backend=0.1625+0.1625=0.325`）**：`winner["job"]` 选 `job(0.50)`，`winner["backend"]` 选 `job_backend(0.1625)` → 最终 `noisy_or(0.50, 0.1625) = 0.58125`；
  - **中间权重反例（`job=0.30` vs `job_backend=0.1625+0.1625=0.325`）**：虽 `job_backend` 总分 `0.325 > 0.30`，但单词贡献 `0.30 > 0.1625`，`winner["job"]` 仍选 `job(0.30)`，`job_backend` 裁剪留 `backend(0.1625)` → 最终 `noisy_or(0.30, 0.1625) = 0.41375`；
  - **低权 exact（`job=0.05` vs `job_backend=0.1625+0.1625=0.325`）**：`winner["job"]` 选 `job_backend(0.1625 > 0.05)`，低权 `job(0.05)` 丢弃，`job_backend` 完整保留 `0.325`。
- **独立词零误杀**：
  - `class DistributionRepresentation` 若同时有索引词 `representation`（由 `"representation"` 精确命中）与 `distribution`（由 `"distribution"` 精确命中），两者落地词不同，完整保留各自得分。

---

### 3.2 `planned` 路线统一到 Stage B 公共排序内核

#### 3.2.1 抽取共享纯 QL 软降权辅助（消除重复定义）
在 `codesense/ql/operators/select.py` 新增并由 `codesense/ql/operators/__init__.py` 导出：

```python
_LOW_PRIORITY_KINDS = ("variable", "field")

def low_priority_kind_multipliers(
    ctx: EvalContext,
    target: Sequence[str] | None = None,
) -> Mapping[str, float] | None:
    """Softly demote variable/field unless explicitly part of the requested target."""
    if ctx.low_priority_kind_weight >= 1.0 or (
        target and {"variable", "field"}.intersection(target)
    ):
        return None
    return {kind: ctx.low_priority_kind_weight for kind in _LOW_PRIORITY_KINDS}
```

- 仅依赖标准库与 `EvalContext`，100% 遵守 `tests/contract/test_ql_isolation.py`；
- `codesense/search.py::_kind_multipliers` 直接复用它（不再在 `search.py` 维护副本），`plan.py` 与 `emit.py` 也直接调用同一函数，确保三处永远只有一处事实来源。

#### 3.2.2 `plan.py::Cohere` 复用规范 `cohere` 算子（与显式 `Boost` 职责分离）
修改 `codesense/ql/compile/plan.py`：
1. **`Cohere.apply(ctx, state)`**：
   - 改为直接调用规范算子：
     ```python
     if not state.current:
         return
     state.current = cohere(
         state.current,
         ctx,
         seeds=self.seeds,
         edge=self.edge,
         hops=self.hops,
     )
     ```
   - 收益：
     - 自动遵循 `ctx.cohere_boost`（默认 `0.20`）与 `ctx.dedup_cross_unit_terms`（默认 `True`）选种和算增益；
     - `"coherence"` 作为真实证据写入 `state.current.evidence`，后续 `ProjectTarget`、`Narrow` 与 `search.py::_rank` 看到同一份分数，**彻底修复原先 `Cohere` 只影响 `Narrow` 截断却在最终 `_rank` 消失的不一致**；
     - `state.boosted` 回归纯粹语义：仅承载经统计校验的显式图关系约束 `Boost`（保留 `BOOST = 0.6`，强于环境邻域的 `0.20`）。
2. **`Narrow` 与 `_top_with_boost` 对齐 `rank_score`（所有 `Narrow` 均传入 `target=spec.target`）**：
   - `Narrow` 新增可选字段 `target: tuple[str, ...] = ()`；
   - `codesense/ql/compile/planner.py` 中**全部 4 处 `Narrow` 构造（L190 语义判断前截断、L199、L201、L206 最终截断）**统一透传 `target=spec.target`，杜绝 `judge=True` 且显式 `target=("variable",)` / `("field",)` 时，变量在进入 `Intent` 前被提前软降权挤出前 60 导致 `ProjectTarget` 返回空；
   - `Narrow.apply(ctx, state)` 与 `_top_with_boost(frag, limit, boosted, preferred, *, ctx=None, target=())`：
     - 当 `ctx is not None` 时，基础分改用 `rank_score(frag, sid, dedup_cross_unit=ctx.dedup_cross_unit_terms, kind_multipliers=low_priority_kind_multipliers(ctx, target))`；
     - 再叠乘显式关系增益 `(1 + BOOST * (sid in boosted))` 与模型软类型偏好 `(1 + KIND_PREFERENCE * (sid in preferred))`；
     - 注意：`low_priority_kind_multipliers` 仅看硬契约 `target`（不看软偏好 `self.kind`），从而与 `search.py::_rank(..., target=effective_target)` 严格一致。
   - **关于 `Boost` 增益与最终 `_rank`**：本轮保持 `Boost` 仅在 `Narrow` 选 Top-K 时作用于 `state.boosted` 的既有契约（不改动 `Boost` 写入 `Frag.evidence` 的模型，以免扩大改动面）。

#### 3.2.3 `emit.py` 保持与 `Plan.run(ctx)` 严格执行等价
同步更新 `codesense/ql/compile/emit.py`（维持 `tests/unit/ql/compile/test_emit.py` 的核心契约——运行生成的 Python 脚本必须与 `Plan.run(ctx)` 返回相同结果）：
- `_HEADER` 与 `_IMPORTED_NAMES` 增加 `cohere`、`low_priority_kind_multipliers`、`rank_score`（并保留 `_ORCHESTRATION_NAMES` 中的局部保留名如 `kind_weights` 防止与 unit 标识符冲突）；
- `_step_source(Cohere)` 改为发射：
  ```python
  # structural coherence: top 20 as seeds, 1-2 hops out
  frag = cohere(frag, ctx, seeds=20, edge=['calls', 'contains'], hops=(1, 2))
  ```
- `_step_source(Narrow)` 改为使用 `rank_score` 与 `low_priority_kind_multipliers(ctx, step.target)`：
  ```python
  kind_weights = low_priority_kind_multipliers(ctx, <step.target>)
  frag = frag.induced(sorted(
      frag.nodes,
      key=lambda s: (
          -rank_score(
              frag, s,
              dedup_cross_unit=ctx.dedup_cross_unit_terms,
              kind_multipliers=kind_weights,
          ) * (1 + 0.6 * (s in boosted)) [* (1 + 0.3 * (s in preferred))],
          s,
      ),
  )[:limit])
  ```

#### 3.2.4 `codesense/search.py` 移除临时隔离特判
- 删除 `codesense/search.py` L647、L669、L696 三处 `ctx if route != "planned" else None`，所有路线统一传入 `ctx` 与 `effective_target`；
- `_kind_multipliers` 直接委托 `low_priority_kind_multipliers`；
- 四条路线（`lexical`、`planned`、`codegen`、`ultra-codegen`）彻底共享同一底层评分内核。

---

## 4. 受影响的既有测试与新增测试策略

### 4.1 需要同步更新语义的既有测试
因 `planned` 不再隔离且 `Cohere` 改写真实证据、不再写入 `state.boosted`，下列既有测试需按新契约更新断言：
- `tests/unit/test_search.py::test_planned_route_remains_isolated_from_stage_b_ranking` → 替换为 `test_planned_route_shares_stage_b_ranking_policy`（验证 `planned` 随 `EvalContext` 的 `cohere_boost` / `dedup_cross_unit_terms` / `low_priority_kind_weight` 同步变化）；
- `tests/unit/ql/compile/test_emit.py` 中直接断言 `Cohere` 输出 `boosted |=` 次数（如 `L526`）或依赖 `Cohere` 走 `0.6` 固定乘数的用例 → 更新为断言 `cohere(frag, ctx, ...)` 且继续严格校验 `exec(to_script)` 与 `Plan.run(ctx)` 返回相同结果；
- `tests/unit/ql/compile/test_planner.py` 中涉及 `Cohere` 写入 `state.boosted` 的断言（如有）→ 更新为检查 `state.current.evidence` 中的 `"coherence"` 得分。

### 4.2 新增核心单元测试
1. **单 lexical satisfier 同落地词去重（`tests/unit/ql/test_unit_eval.py`）**：
   - `repr`（exact）+ `representation`（prefix 落地 `repr`）：同一字段只计最强 1 条，跨字段（`name` + `signature`）仍保留 `noisy_or` 互证；
   - 大小写重复 `MARC` + `marc`：同一字段只计 1 条；
   - 复合词与单词混合（覆盖低/中/高三档权重）：`job=0.05`、**中间权重反例 `job=0.30`（总分低于 `job_backend=0.325` 但单词贡献高于 `0.1625`）**、`job=0.50` 与 `job_backend` 组合，断言裁剪后的 `sum(term_weights) == hit.score` 且 `detail` 仅展示保留子词；
   - 复合词与复合词混合：`match(["job_backend", "job_worker"])` 在单 satisfier 内不重复计 `"job"`；
   - 独立词零误杀：同一符号同时命中不同索引词时完整保留 `noisy_or` 增益；
   - `dedup_within_unit_terms=False` 开关验证恢复旧行为。
2. **`planned` 对齐与脚本等价（`tests/unit/ql/compile/test_emit.py`、`tests/unit/ql/compile/test_planner.py`、`tests/unit/test_search.py`）**：
   - `Cohere` 在 `Plan.run(ctx)` 中写入 `"coherence"` 证据、读取 `ctx.cohere_boost`（默认 `0.20`）且不污染 `state.boosted`；
   - `Boost` 显式关系约束仍使用 `state.boosted` 与 `BOOST = 0.6`；
   - 完整 `plan(spec, ctx).run(ctx)` + `to_script` 在 `judge=True`（带 `concept`）且显式 `target=("variable",)` / `("field",)`（含 >60 个高分变量 + 60 个函数）下，变量在 `Intent` 前 `Narrow` 不被降权误挤、`ProjectTarget` 正常返回变量；
   - `Plan.run(ctx)` 与 `exec(to_script(plan, spec))` 在**默认与非默认 `EvalContext` 参数**（含 `cohere_boost`、`dedup_cross_unit_terms`、`low_priority_kind_weight`、多单元重复词、`variable`/`field` 降权与 `target=("variable",)` 豁免）下返回完全一致的结果与分数；
   - `test_ql_isolation.py` 继续 100% 通过。
3. **重放与导出校验（`tests/unit/evaluation/test_script_replay.py`）**：
   - `dedup_within_unit_terms` 加入 `context_overrides` 白名单与类型校验；验证非 bool 值抛 `ValueError`，合法值在批量重放与独立导出脚本间完全一致。

---

## 5. 离线验证方案与门禁

实施完成后，不调用 LLM，先执行零成本双语言离线验收（同时覆盖 `codegen` / `ultra-codegen` 与 **`planned` 本身**）：

1. **Python `codegen` / `ultra-codegen` 单因子验收**（固定脚本：`outputs/taskflow_python/codesense-evaluation-1206.json`）：
   - 对照组：`context_overrides={"dedup_within_unit_terms": False}` → 必须与 `1206` 32/32 条零漂移；
   - 实验组：`context_overrides={"dedup_within_unit_terms": True}`（即新默认）；
   - 输出 `File@20`、`MRR`、`Fn@5/@10/@20`、`Cls@20`、`ClsF1` 汇总及全 16 题 per-query 涨跌（重点核查 Case 1 与 Case 8 恢复幅度）；
   - 红线：各项整体指标回撤均 `<= 1.0 pp`。
2. **Java `codegen` / `ultra-codegen` 跨语言回归**（固定脚本：`outputs/open_swe_traces/codesense-evaluation-1204.json`）：
   - 对比 `dedup_within_unit_terms=False` vs `True`，验证 Java 上零明显退化（各项指标回撤 `<= 1.0 pp`）。
3. **`planned` 零 LLM 离线前后对比**（固定已保存的 `routes["planned"]["understanding"]` 重建 `build_spec → plan → run → _enforce_target → _rank`）：
   - 在 Python（`outputs/taskflow_python/codesense-evaluation-1206.json`）与 Java（`outputs/open_swe_traces/codesense-evaluation-1204.json`）上，分别对比改前基线（与报告已保存的 `planned` 指标核对）vs 改后（Stage B 统一排序口径 + `dedup_within_unit_terms=True`），单独输出汇总指标与 per-query 涨跌归因，确认对齐未引入实际检索退化。
4. **代码质量门禁**：
   - `pytest tests/contract/test_ql_isolation.py`
   - `ruff check .`
   - `ruff format --check .`
   - 相关全套单元测试全绿（并同步记录全量 `pytest` 既有 4 项与本轮无关的失败）。

完成本次小收尾后，四条路线的底层打分内核将彻底统一；下一步即可在稳定内核上专注推进 **Stage C（`ultra-codegen` 两阶段升级：Retrieval Brief + 确定性 Grounded Probe）**。
