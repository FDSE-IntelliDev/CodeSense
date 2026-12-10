# Stage B 收尾：单单元同落地词去重与 `planned` 排序口径统一实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. 配套设计文档见 [2026-12-06-within-unit-dedup-and-planned-alignment-design.md](../specs/2026-12-06-within-unit-dedup-and-planned-alignment-design.md)。代码已按计划实现并完成最终审查修复；离线效果验收未通过，按用户确认保留新默认，不自动提交或推送。

**Goal:** 完成两项零特判的底层排序基础设施收尾：
1. 在 `codesense/ql/satisfiers/base.py::collect_term_hits`（单个 lexical satisfier 边界）中补齐按 `(symbol_id, field, landed_term.casefold())` 的两趟线性 $O(H)$ 去重（先按单词贡献选最大胜者，再重建各 hit 保留部分，覆盖 `exact` / `expansion` / `normalized` 与 `subtoken` 完整/部分重叠），并通过 `EvalContext.dedup_within_unit_terms` 与 `script_replay.py` 支持零漂移回放与单因子消融；
2. 抽取纯 QL 共享 `low_priority_kind_multipliers`，将 `planned` 路线的 `Cohere`、全部 `Narrow`（含 `judge=True` 语义判断前截断）、`emit` 与 `search.py` 全部统一到 Stage B 公共排序内核，移除 `route != "planned"` 临时隔离分支。

**Architecture:** 严格保持 `ARCHITECTURE.md` 单向分层与 `codesense/ql/` 纯标准库隔离（`tests/contract/test_ql_isolation.py`）。`low_priority_kind_multipliers` 落在 `codesense/ql/operators/select.py` 作为单一事实来源，被 `plan.py`、`emit.py`、`search.py` 共同复用。不改任何 LLM Prompt、不改索引 `FORMAT_VERSION`、不引入词表黑名单或语言特判。

**Tech Stack:** Python >=3.10（conda `codesearch`）、标准库 QL、`pytest`、`ruff`。

---

## Global Constraints

- 运行命令前先激活 conda 环境 `codesearch`。
- `codesense/ql/` 严禁导入上层包或第三方库，每次改动 `ql/` 后必须跑 `pytest tests/contract/test_ql_isolation.py`。
- **算法性能与契约边界**：
  - 单 lexical satisfier 去重仅在同一 `(symbol_id, field)` 候选命中数 `> 1` 时触发两趟线性扫描 $O(H)$（零排序）；绝大多数单字段仅 1 条命中的符号走快速路径零额外开销；
  - 明确边界：去重保证范围为单个 lexical-style `Satisfier`（`collect_term_hits`）内，不跨自定义 `QueryUnit` 里的多个独立 `LexicalSatisfier` 删词（保护 `QueryUnit.combine="min"` 语义）；
  - 严格维护不变量：每条保留的 lexical `UnitHit` 均满足 $\sum_{(_, w) \in \text{term\_weights}} w == \text{hit.score}$，且裁剪后的 `detail` 仅展示保留子词。
- **`Plan` 与脚本等价契约**：`Plan.run(ctx)` 与执行 `to_script(plan, spec)` 的结果（含默认与非默认 `EvalContext` 参数）必须严格一致。
- **零漂移回放**：`dedup_within_unit_terms=False` 在 `outputs/taskflow_python/codesense-evaluation-1206.json` 上必须 32/32 条零漂移复现。
- 严格 TDD：先写失败测试，再做最小实现直至绿灯；完成后通过 `ruff check .`、`ruff format --check .`、QL 隔离与相关全套测试（全量 `pytest` 允许保留 4 项既有非本轮失败，严禁新增失败）。
- 未获授权不提交或推送；Phase 2 离线验证通过后再一次性更新 `CHANGELOG.md`。

---

## 文件与职责

| 文件 | 操作与职责 |
| --- | --- |
| `codesense/ql/context.py` | `EvalContext` 新增 `dedup_within_unit_terms: bool = True`，并在 `__post_init__` 校验为 `bool`。 |
| `codesense/ql/satisfiers/base.py` | `collect_term_hits` 在 `subtoken` 合并时保留子词级明细映射，并在 `ctx.dedup_within_unit_terms` 为真时对同一 `(symbol_id, field)` 执行两趟线性扫描（先按 `(token, field)` 选最大单词贡献胜者，再重建各 hit 保留部分与 `score` / `term_weights` / `detail`）。 |
| `codesense/ql/operators/select.py` | 新增并导出纯标准库 `low_priority_kind_multipliers(ctx, target=None)`。 |
| `codesense/ql/operators/__init__.py` | 导出 `low_priority_kind_multipliers`（不暴露给生成脚本白名单）。 |
| `codesense/ql/compile/plan.py` | `Cohere.apply` 改为直接调用 `cohere(state.current, ctx, seeds=self.seeds, edge=self.edge, hops=self.hops)`；`Narrow` 新增可选 `target: tuple[str, ...] = ()`；`_top_with_boost` 支持 `ctx` 与 `target`，改用 `rank_score` + `low_priority_kind_multipliers` 叠加显式 `Boost`（`BOOST=0.6`）和 `KIND_PREFERENCE`。 |
| `codesense/ql/compile/planner.py` | 全部 4 处 `Narrow`（含 `judge=True` 语义判断前截断与 `ProjectTarget` 后最终截断）统一透传 `target=spec.target`。 |
| `codesense/ql/compile/emit.py` | `_HEADER` / `_IMPORTED_NAMES` / `_ORCHESTRATION_NAMES` 引入 `cohere`、`low_priority_kind_multipliers`、`rank_score` 及局部名 `kind_weights`；`Cohere` 发射 `frag = cohere(...)`；`Narrow` 发射 `rank_score` + `low_priority_kind_multipliers(ctx, step.target)`。 |
| `codesense/search.py` | `_kind_multipliers` 直接委托 `low_priority_kind_multipliers`；删除 L647、L669、L696 三处 `if route != "planned" else None` 隔离分支。 |
| `evaluation/script_replay.py` | `_validate_context_overrides` 的 `switches` 白名单新增 `"dedup_within_unit_terms"`。 |
| `tests/unit/ql/test_unit_eval.py`、`tests/unit/ql/compile/test_planner.py`、`tests/unit/ql/compile/test_emit.py`、`tests/unit/test_search.py`、`tests/unit/evaluation/test_script_replay.py` | 补齐单 unit 去重（exact/expansion/大小写/subtoken 完整与部分重叠/跨字段保留/独立词不误杀/开关关闭）、`planned` 对齐与脚本等价（默认与非默认 `EvalContext`）、重放校验与三端一致测试。 |

依赖顺序：Task 1 → Task 2 → Task 3 → Phase 2 离线验收与 `CHANGELOG.md`。

---

## Phase 1：代码实现与单元测试

### Task 1: `EvalContext.dedup_within_unit_terms` 与单 lexical satisfier 同落地词去重

**Files:** Modify `codesense/ql/context.py`, `codesense/ql/satisfiers/base.py`, `tests/unit/ql/test_unit_eval.py`, `tests/unit/ql/test_select.py`。

**Interfaces & Implementation Details:**
- `codesense/ql/context.py::EvalContext`：
  - 新增字段 `dedup_within_unit_terms: bool = True`，在 `__post_init__` 的 `for name in ("dedup_cross_unit_terms", "dedup_within_unit_terms"):` 校验 `isinstance(..., bool)`。
- `codesense/ql/satisfiers/base.py::collect_term_hits`：
  - 将内部收集结构调整为按 `(symbol_id, field)` 分桶（或按 `symbol_id` 收集后按 `field` 分组），同时记录每条候选是否为 `subtoken` 及 `subtoken` 合并后的 `token_details: Mapping[str, str]`（每个 `token = surface.target.casefold()` 对应保留的子词 `detail`，同 `token` 多个子命中以 `"; "` 拼接）；
  - 新增纯函数 `_deduplicate_field_hits(entries, *, min_hit_score: float) -> list[UnitHit]`（两趟线性扫描 $O(H)$，零排序）：
    - 若 `len(entries) <= 1`，直接返回原 `UnitHit`；
    - **第一趟**：遍历 `(idx, hit, is_subtoken, token_details)` 及其 `hit.term_weights` 中的 `(token, weight)`，对每个 `token` 选出胜者 `winner[token]`，比较键为 `(-weight, is_subtoken, hit.detail, idx)`（最小者胜，即最大单词权重优先，同分优先非 `subtoken`，再按 `detail` 确定性兜底）；
    - **第二趟**：对每条候选计算 `remaining = tuple((t, w) for t, w in hit.term_weights if winner[t] == idx)`：
      - `not remaining` → 跳过；
      - `len(remaining) == len(hit.term_weights)` → 原样保留 `hit`；
      - 部分保留 → `trimmed_score = sum(w for _, w in remaining)`；若 `trimmed_score >= min_hit_score`，构造裁剪后的 `UnitHit(unit=hit.unit, signal=hit.signal, field=hit.field, detail="; ".join(token_details[t] for t, _ in remaining), score=trimmed_score, term_weights=remaining)`。
  - 仅当 `ctx.dedup_within_unit_terms` 为真时调用 `_deduplicate_field_hits`；为假时保持原始列表不变。

- [x] **Step 1: 写失败测试。**
  - 在 `tests/unit/ql/test_select.py` 的 `test_eval_context_validates_stage_b_ranking_parameters` 补充 `("dedup_within_unit_terms", 1)`；
  - 在 `tests/unit/ql/test_unit_eval.py` 新增：
    - `test_within_unit_dedup_collapses_exact_and_expansion_on_same_field_but_keeps_cross_field`：构造符号 `1` 在 `name` 与 `signature` 均有 `repr`，expansion `representation -> repr(0.8, prefix)`；用 `match({"repr": 0.8, "representation": 0.8}, ctx)` 验证 `name` 与 `signature` 各只留 1 条 `repr` 命中，单元分等于单独 `match({"repr": 0.8}, ctx)`，且 `dedup_within_unit_terms=False` 时分数更高（复现叠分）；
    - `test_within_unit_dedup_collapses_case_variants_on_same_field`：构造 `MARC` / `marc` 大小写双词在单 `match({"MARC": 1.0, "marc": 1.0}, ctx)` 内只计一次；
    - `test_within_unit_dedup_handles_compound_subtoken_partial_overlap_across_weight_regimes`：
      - ① 高权 exact：`match(["job", "job_backend"], ctx)`（`job=0.50` 胜出，`job_backend` 裁剪留 `backend=0.1625`，验证 `sum(term_weights) == hit.score` 且 `"job←job_backend"` 不出现在裁剪后 `detail`）；
      - ② **中间权重反例**：`match([("job", 0.6), ("job_backend", 1.0)], ctx)`（`job exact=0.30` 总分低于 `job_backend=0.325`，但单词贡献 `0.30 > 0.1625`，断言保留 `job=0.30` 与裁剪后的 `backend=0.1625`，单元分为 `noisy_or(0.30, 0.1625) = 0.41375`，绝不丢弃 `job=0.30`）；
      - ③ 低权 exact：`match([("job", 0.1), ("job_backend", 1.0)], ctx)`（`job_backend` 单子词 `0.1625 > 0.05`，完整保留 `job_backend=0.325`，丢弃低权 `job=0.05`）；
      - ④ 复合词互叠：`match(["job_backend", "job_worker"], ctx)`（共享 `job` 只计一次，保留 `backend` 与 `worker`）；
    - `test_within_unit_dedup_preserves_distinct_landed_terms`：构造同时含索引词 `representation` 与 `repr` 的独立符号，验证 `"representation"` exact 与 `"repr"` exact 落地词不同，均完整保留、零误杀。
- [x] **Step 2: 运行失败用例。** `pytest tests/unit/ql/test_unit_eval.py tests/unit/ql/test_select.py -k "within_unit_dedup or stage_b_ranking_parameters" -q`，确认新增用例失败。
- [x] **Step 3: 最小实现。** 更新 `codesense/ql/context.py` 与 `codesense/ql/satisfiers/base.py`。
- [x] **Step 4: 验证。** `pytest tests/contract/test_ql_isolation.py tests/unit/ql/test_unit_eval.py tests/unit/ql/test_select.py tests/unit/ql/test_term_resolution.py -q`，确认全绿。

---

### Task 2: 抽取共享 `low_priority_kind_multipliers` 并对齐 `planned`（`plan.py`、`planner.py`、`emit.py`）

**Files:** Modify `codesense/ql/operators/select.py`, `codesense/ql/operators/__init__.py`, `codesense/ql/compile/plan.py`, `codesense/ql/compile/planner.py`, `codesense/ql/compile/emit.py`, `tests/unit/ql/compile/test_planner.py`, `tests/unit/ql/compile/test_emit.py`。

**Interfaces & Exact Semantics:**
- `codesense/ql/operators/select.py` 新增并导出 `low_priority_kind_multipliers(ctx: EvalContext, target: Sequence[str] | None = None) -> Mapping[str, float] | None`：
  - `ctx.low_priority_kind_weight >= 1.0` 或 `target` 含 `"variable"`/`"field"` → `None`；
  - 否则 → `{"variable": ctx.low_priority_kind_weight, "field": ctx.low_priority_kind_weight}`。
- `codesense/ql/compile/plan.py`：
  - `Cohere.apply(ctx, state)`：直接调用 `state.current = cohere(state.current, ctx, seeds=self.seeds, edge=self.edge, hops=self.hops)`，不再写 `state.boosted`；
  - `Narrow` 新增可选字段 `target: tuple[str, ...] = ()`；
  - `_top_with_boost(frag, limit, boosted, preferred=frozenset(), *, ctx=None, target=())`：
    - 当 `ctx is not None` 时，基础分用 `rank_score(frag, sid, dedup_cross_unit=ctx.dedup_cross_unit_terms, kind_multipliers=low_priority_kind_multipliers(ctx, target))`，再乘以 `(1 + BOOST * (sid in boosted)) * (1 + KIND_PREFERENCE * (sid in preferred))`；
    - 当 `ctx is None` 时回退 `score_of(frag, sid)`（兼容直接调用旧签名的代码）。
  - `Narrow.apply(ctx, state)` 调用 `_top_with_boost(found, self.limit, state.boosted, preferred, ctx=ctx, target=self.target)`。
- `codesense/ql/compile/planner.py`：
  - **全部 4 处 `Narrow` 构造（L190 `if spec.concept:` 判断前截断、L199、L201、L206 `ProjectTarget` 后最终截断）**统一传入 `target=spec.target`。
- `codesense/ql/compile/emit.py`：
  - `_HEADER` 导入 `cohere, eval_unit, intent, low_priority_kind_multipliers, project, rank_score, reach, score_of, top`；同步更新 `_IMPORTED_NAMES` 与 `_ORCHESTRATION_NAMES`（新增 `"kind_weights"` 防命名冲突）；
  - `_step_source(Cohere)` 发射 `frag = cohere(frag, ctx, seeds=..., edge=..., hops=...)`；
  - `_step_source(Narrow)` 发射 `kind_weights = low_priority_kind_multipliers(ctx, {step.target!r})` 并在排序键中调用 `rank_score(frag, s, dedup_cross_unit=ctx.dedup_cross_unit_terms, kind_multipliers=kind_weights)`（叠加 `(1 + 0.6 * (s in boosted))` 与可选 `(1 + 0.3 * (s in preferred))`）。

- [x] **Step 1: 写失败测试并核对受影响既有测试。**
  - 在 `tests/unit/ql/compile/test_planner.py` 新增：
    - `test_cohere_step_writes_coherence_evidence_using_context_boost_without_mutating_boosted`：验证 `Cohere().apply(ctx, state)` 写入 `"coherence"`（默认 `0.20`，随 `ctx.cohere_boost` 变化），且不改动 `state.boosted`；
    - `test_narrow_uses_dedup_and_kind_multipliers_and_exempts_explicit_variable_target`：验证多 unit 重复词去重、`variable` 软降权以及 `Narrow(limit=..., target=("variable",))` 豁免降权；
    - `test_planner_preserves_explicit_variable_and_field_targets_before_intent_narrow`：构造 61 个得分 `0.4` 的 `variable`（及 `field` 变体）+ 60 个得分 `0.3` 的 `function`，在 `concept="relevant"`（`judge=True`）与 `target=("variable",)` / `("field",)` 下运行完整 `plan(spec, ctx).run(ctx)`，断言 `Intent` 前 `Narrow` 收到 `target=spec.target`、变量/字段不被软降权挤出前 60、`ProjectTarget` 正常返回非空结果。
  - 在 `tests/unit/ql/compile/test_emit.py` 新增：
    - `test_emitted_script_matches_plan_under_stage_b_ranking_controls`：构造多单元重复词 + `variable`/`function` + `Cohere` + `Boost` + `Narrow`（含 `judge=True` 带 `concept` + `target=("variable",)`），在默认与非默认 `EvalContext` 参数下验证 `exec(to_script(execution, spec))` 与 `execution.run(ctx)` 返回完全一致的节点集合与排序分数。
  - 核查并按新契约更新 `tests/unit/ql/compile/test_emit.py` 中 2 处依赖旧 `Cohere=0.6`/`boosted |=` 行为的既有测试：
    - `test_cohere_unions_with_an_earlier_boost`（L433–458）：调整 `second` 权重（或传入 `cohere_boost=0.6`）使其在分离 `Boost`/`Cohere` 契约下继续验证两者叠加不覆盖，同时验证 `run_script == planned`；
    - `test_boost_state_is_initialized_once_and_only_union_updated`（L505–528）：`assert source.count("boosted |=") == 2`（两个显式 `Boost`）且 `assert "frag = cohere(frag, ctx," in source`。
- [x] **Step 2: 运行失败用例。** `pytest tests/unit/ql/compile/test_planner.py tests/unit/ql/compile/test_emit.py -k "cohere_step or narrow_uses_dedup or stage_b_ranking_controls" -q`，确认失败。
- [x] **Step 3: 最小实现。** 更新 `codesense/ql/operators/select.py`、`codesense/ql/operators/__init__.py`、`codesense/ql/compile/plan.py`、`codesense/ql/compile/planner.py`、`codesense/ql/compile/emit.py` 及上述 2 处既有测试断言。
- [x] **Step 4: 验证。** `pytest tests/contract/test_ql_isolation.py tests/unit/ql/compile/ -q`，确认全绿。

---

### Task 3: `search.py` 移除 `planned` 隔离并接入 `script_replay.py` 白名单

**Files:** Modify `codesense/search.py`, `evaluation/script_replay.py`, `tests/unit/test_search.py`, `tests/unit/evaluation/test_script_replay.py`。

**Interfaces:**
- `codesense/search.py`：
  - 导入并复用 `low_priority_kind_multipliers`（`_kind_multipliers` 直接委托它，或保留薄包装避免破坏内部引用）；
  - 删除 L647（`_intent_fallback_decision`）、L669（`_judge`）、L696（`_rank`）三处的 `ctx if route != "planned" else None`，全部直接传 `ctx=ctx`。
- `evaluation/script_replay.py`：
  - `_validate_context_overrides` 的 `switches` 白名单新增 `"dedup_within_unit_terms"`。

- [x] **Step 1: 写失败测试。**
  - 在 `tests/unit/test_search.py` 将 `test_planned_route_remains_isolated_from_stage_b_ranking` 更新为 `test_planned_route_shares_stage_b_ranking_policy`：构造含 `variable` 与 `function` 或图邻接的上下文，验证 `planned` 路线在 `low_priority_kind_weight=0.5` vs `1.0` 以及 `cohere_boost=0.20` vs `0.6` 时与公共 Stage B 排序口径同步变化；
  - 在 `tests/unit/evaluation/test_script_replay.py` 扩展 `test_replay_accepts_stage_b_context_overrides_and_rejects_invalid_values` 与 `test_online_batch_replay_and_exported_script_match_under_non_default_overrides`，覆盖 `"dedup_within_unit_terms": False/True`（合法写入、非 bool 抛 `ValueError`、且线上/批量重放/独立导出三端一致）。
- [x] **Step 2: 运行失败用例。** `pytest tests/unit/test_search.py tests/unit/evaluation/test_script_replay.py -k "planned_route_shares or stage_b_context_overrides or exported_script_match" -q`，确认失败。
- [x] **Step 3: 最小实现。** 更新 `codesense/search.py` 与 `evaluation/script_replay.py`。
- [x] **Step 4: 全量质量门禁验证。** 激活 `codesearch` 后依次执行：
  - `pytest tests/contract/test_ql_isolation.py`
  - `ruff check .`
  - `ruff format --check .`
  - `pytest tests/unit/ql/ tests/unit/test_search.py tests/unit/evaluation/test_script_replay.py tests/unit/llm/test_codegen_prompt.py -q`
  确认全部通过。

---

## Phase 2：零 LLM 双语言离线验收（含 `codegen`/`ultra-codegen` 与 `planned`）与收尾（手工触发）

完成 Task 1–3 且门禁全绿后，不调用 LLM，执行双语言离线对照：

1. **Python `codegen` / `ultra-codegen` 单因子验收**（固定脚本：`outputs/taskflow_python/codesense-evaluation-1206.json`）：
   - 对照组：`context_overrides={"dedup_within_unit_terms": False}` → 必须与 `1206` 32/32 条零漂移；
   - 实验组：`context_overrides={"dedup_within_unit_terms": True}`（即新默认）；
   - 输出 `File@20`、`MRR`、`Fn@5/@10/@20`、`Cls@20`、`ClsF1` 汇总及全 16 题 per-query 涨跌（重点核查 Case 1 与 Case 8 恢复幅度）；
   - 红线：各项整体指标回撤均 `<= 1.0 pp`。
2. **Java `codegen` / `ultra-codegen` 跨语言回归**（固定脚本：`outputs/open_swe_traces/codesense-evaluation-1204.json`）：
   - 对比 `dedup_within_unit_terms=False` vs `True`；
   - 红线：`File@20`、`Fn@20`、`Cls@20`、`MRR` 各项回撤均 `<= 1.0 pp`。
3. **`planned` 零 LLM 离线前后对比**（固定已保存的 `routes["planned"]["understanding"]` 重建 `build_spec → plan → run → _enforce_target → _rank`）：
   - 在 Python（`outputs/taskflow_python/codesense-evaluation-1206.json`）与 Java（`outputs/open_swe_traces/codesense-evaluation-1204.json`）上，分别对比改前基线（报告已保存的 `planned` 指标）vs 改后（Stage B 统一排序口径 + `dedup_within_unit_terms=True`）；
   - 单独报告 `planned` 的 `File@20`、`MRR`、`Fn@20`、`Cls@20`、`ClsF1` 收益与回撤及 per-query 归因，确认排序对齐未引入意外检索退化。
4. **更新 `CHANGELOG.md`**：
   - 记录单 lexical satisfier 同落地词去重（含 Python/Java 离线实测结果）及 `planned` 对齐到 Stage B 公共排序内核（含 `planned` 离线前后实测结果，四路口径彻底统一）。
5. **后续衔接**：
   - 底层排序内核收口完成后，即可进入 **Stage C：`ultra-codegen` 新两阶段架构升级（Retrieval Brief + 确定性 Grounded Probe）**。

## 执行结果（2026-12-06）

- Task 1–3 已实现；审查补齐原始命中顺序、结构信号命名冲突、脚本 combine/fields 与精度契约。
- Python 关闭去重 32/32 零漂移；双语言固定脚本与已保存 understanding 的 planned 回放完成。
- 效果验收未通过：Python ultra-codegen Fn@5 -1.04pp；planned Python File@20 -6.77pp、Java Cls@20 -9.09pp。用户明确选择保留实现与新默认，不放宽红线、不调参数。
- 相关测试及质量检查通过；完整 pytest 保留已知失败，详细记录见 outputs/replay/within-unit-2026-12-06/README.md 与 acceptance.json。没有调用真实 LLM、重建索引、提交或推送。
