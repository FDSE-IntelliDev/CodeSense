# `project()` 反向依赖衰减与 Hub 扇出阻尼实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. 配套设计文档见 [2026-12-07-project-backward-hub-damping-design.md](../specs/2026-12-07-project-backward-hub-damping-design.md)；实验二探索记录见 [2026-12-07-owner-class-rollup-exploration.md](../specs/2026-12-07-owner-class-rollup-exploration.md)（本期不实施实验二）。

**Goal:** 完成 `project()` 反向依赖边（`calls` / `references` / `imports`）的默认衰减与 Hub 扇出阻尼，并补齐同源结构证据的合并契约与离线重放校验：
1. 在 `EvalContext` 注入 `project_backward_decay: float = 0.85` 与 `project_hub_fanout_pivot: float = 5.0`（支持 `1.0 / 0.0` 一键回退旧行为）；
2. 在 `Evidence.score_channels()` 中落实同源结构见证（相同 `(unit, signal, detail, field)`）取 `max(score)` 的契约，防止同一条 `coherence`/`boost` 证据经衰减与未衰减双分支汇合时重复加分；
3. 在 `codesense/ql/operators/project.py` 中对 `direction == "backward"` 且 `relation.kind in {"calls", "references", "imports"}` 按 `(source_id, relation.kind)` 去重目标数计算扇出并实施 `decay / sqrt(max(1.0, fanout / pivot))` 缩放，保持 `include_self`、`in_file`、`contains`、继承/覆盖边及所有正向边 `1.0×` 不变；
4. 在 `evaluation/script_replay.py` 同步支持这两项参数覆盖与精确范围校验，并完成四份报告 × 四条路由的离线验收与归档。

**Architecture:** 严格遵循 `ARCHITECTURE.md` 单向分层与 `codesense/ql/` 纯标准库隔离（`tests/contract/test_ql_isolation.py`）。`project()` 公开签名不变，参数由 `EvalContext` 统一注入，从而天然保持 `codegen`、`ultra-codegen` 与 `planned`（`plan.py` / `relation_endpoints.py` / `emit.py`）的严格等价。不改索引格式、不改任何 LLM Prompt。

**Tech Stack:** Python >=3.10（conda `codesearch`）、纯标准库 QL、`pytest`、`ruff`。

---

## Global Constraints

- 运行命令前先激活 conda 环境 `codesearch`。
- `codesense/ql/` 严禁导入上层包或第三方库，每次改动 `ql/` 后必须运行 `pytest tests/contract/test_ql_isolation.py`。
- **算法性能与零额外图查询**：
  - `fanout` 直接从单次 `in_edges(...)` 返回的 `selected` 中按 `relation.kind` 分组统计去重 `source_id`，复杂度 `O(len(selected))`，不新增任何 `EdgeStore` 查询；
  - 对同一 `(source_id, relation.kind)` 的 `_scale_evidence(src_ev, scale)` 惰性构造一次并缓存复用，避免对高扇入 Hub 重复分配 `UnitHit` 元组；
  - `direction == "forward"` 或关闭开关（`decay == 1.0 and pivot == 0.0`）走 `O(1)` 零拷贝快路径。
- **契约与边界**：
  - `Evidence.score_channels()` 按 `(hit.unit, hit.signal, hit.detail, hit.field)` 对 `is_structural` 取 `max`，不同 `unit` 通道或不同见证继续累加；
  - 衰减只限制单次反向依赖传播贡献，不设硬封顶强制最终节点分低于源锚点；
  - `evaluation/script_replay.py::_validate_context_overrides` 必须与 `EvalContext.__post_init__` 保持完全相同的边界校验（`0.0 < project_backward_decay <= 1.0`、`project_hub_fanout_pivot >= 0.0`，拒绝 `bool` / `NaN` / `Inf`）。
- 严格 TDD：每个 Task 先写失败测试，确认失败后再做最小实现至绿灯。
- 未获用户明确授权不执行 `git commit` / `git push`；Phase 2 离线验收全部通过后再一次性更新 `CHANGELOG.md` 和 `evaluation/README.md`。

---

## 文件与职责

| 文件 | 操作与职责 |
|---|---|
| `codesense/ql/context.py` | `EvalContext` 新增 `project_backward_decay: float = 0.85`、`project_hub_fanout_pivot: float = 5.0`，并在 `__post_init__` 严格校验类型与范围。 |
| `codesense/ql/frag.py` | `Evidence.score_channels()` 对 `hit.is_structural` 按 `(hit.unit, hit.signal, hit.detail, hit.field)` 取 `max(score)` 再按 `hit.unit` 汇总。 |
| `codesense/ql/operators/project.py` | 新增 `_BACKWARD_FANOUT_EDGES`、`_scale_evidence` 与按 `(source_id, relation.kind)` 去重目标数计 `fanout` 的反向衰减/Hub 阻尼逻辑（惰性缓存 + 零拷贝快路径）。 |
| `evaluation/script_replay.py` | `_validate_context_overrides` 新增 `project_backward_decay` 与 `project_hub_fanout_pivot` 及精确边界校验；`export_debug_scripts` 自动透传覆盖值。 |
| `tests/unit/ql/test_select.py` | 补充 `EvalContext` 对 `project_backward_decay` 与 `project_hub_fanout_pivot` 的默认值和非法值校验测试。 |
| `tests/unit/ql/test_frag.py` | 补充同源结构证据分叉衰减后汇合取 `max`（反例 `0.20` + `0.14` → `0.20`）以及不同 `unit` 结构通道正常累加测试。 |
| `tests/unit/ql/test_project_operator.py` | 补充反向依赖衰减、Hub 阻尼、混合边代数等价性、去重目标数、`include_self` / `in_file` / `contains` / `implements` / `forward` 保持 `1.0×`、以及关闭开关还原旧行为测试。 |
| `tests/unit/ql/compile/test_emit.py` | 补充 `planned` 反向 `calls`/`references` 投影的 `Plan` 执行与 `to_script()` 发射脚本等价测试。 |
| `tests/unit/evaluation/test_script_replay.py` | 补充 `context_overrides` 新参数合法值、越界值（`decay=0`、`decay=1.1`、`pivot=-1`、`bool`）校验及调试导出恢复测试。 |
| `CHANGELOG.md`、`evaluation/README.md` | Phase 2 离线验收通过后同步记录变更、默认值、回退参数及四路由验证摘要。 |

依赖顺序：Task 1 → Task 2 → Task 3 → Phase 2（Task 4 离线复核归档 → Task 5 门禁与文档收口）。

---

## Phase 1：代码实现与单元测试

### Task 1: `EvalContext` 投影衰减参数与 `Evidence.score_channels()` 同源结构见证契约

**Files:** Modify `codesense/ql/context.py`, `codesense/ql/frag.py`, `tests/unit/ql/test_select.py`, `tests/unit/ql/test_frag.py`。

**Interfaces & Exact Semantics:**
- `codesense/ql/context.py::EvalContext`：
  - 新增字段：
    ```python
    project_backward_decay: float = 0.85
    project_hub_fanout_pivot: float = 5.0
    ```
  - 在 `__post_init__` 中校验：
    - `project_backward_decay`：非 `bool`、`(int, float)`、`math.isfinite`、且 `0.0 < value <= 1.0`；否则抛 `ValueError("invalid project_backward_decay: expected a finite weight in (0, 1]")`；
    - `project_hub_fanout_pivot`：非 `bool`、`(int, float)`、`math.isfinite`、且 `value >= 0.0`；否则抛 `ValueError("invalid project_hub_fanout_pivot: expected a finite non-negative number")`。
- `codesense/ql/frag.py::Evidence.score_channels`：
  - 将结构通道收集改为：
    ```python
    structural_witnesses: dict[tuple[str, str, str, str], float] = {}
    ```
    遍历 `self.unit_hits` 时，若 `hit.is_structural`：
    - `key = (hit.unit, hit.signal, hit.detail, hit.field)`
    - `prev = structural_witnesses.get(key)`
    - 若 `prev is None or hit.score > prev`，则 `structural_witnesses[key] = hit.score`；
  - 遍历结束后按 `unit` 聚合：`structural[unit] = structural.get(unit, 0.0) + score`；
  - 保留 `combined` / `raw` 分支完全不变。

- [ ] **Step 1: 写失败测试。**
  - 在 `tests/unit/ql/test_select.py` 新增 `test_eval_context_validates_project_damping_parameters`：
    - 验证默认 `ctx.project_backward_decay == 0.85`、`ctx.project_hub_fanout_pivot == 5.0`；
    - 验证边界合法值：`project_backward_decay=1.0`、`0.01`，`project_hub_fanout_pivot=0.0`、`10.0`；
    - 参数化验证非法值：`("project_backward_decay", 0.0)`、`(-0.5)`、`(1.01)`、`(True)`、`(float("nan"))`、`(float("inf"))`，以及 `("project_hub_fanout_pivot", -1.0)`、`(False)`、`(float("nan"))`、`(float("inf"))` 均抛 `ValueError`。
  - 在 `tests/unit/ql/test_frag.py` 新增：
    - `test_score_channels_deduplicates_same_structural_witness_across_scaled_paths`：构造同一 `coherence`（`score=0.20` 与 `score=0.14`，相同 `unit/signal/detail/field`）和同一 `boost:ctx`（`score=0.30` 与 `score=0.21`）合并到同一 `Evidence`，断言 `structural == {"coherence": 0.20, "boost:ctx": 0.30}`（绝非 `0.34` / `0.51`），`evidence.scores` 同步一致；
    - `test_score_channels_keeps_distinct_structural_channels_additive`：验证 `boost:a`（`0.20`）与 `boost:b`（`0.15`）、`coherence`（`0.20`）与 `coherence#2`（`0.10`）仍各自保留并累加。
- [ ] **Step 2: 运行失败用例。** `pytest tests/unit/ql/test_select.py tests/unit/ql/test_frag.py -k "project_damping_parameters or structural_witness or structural_channels" -q`，确认新增用例按预期失败。
- [ ] **Step 3: 最小实现。** 修改 `codesense/ql/context.py` 与 `codesense/ql/frag.py`。
- [ ] **Step 4: 验证。** `pytest tests/contract/test_ql_isolation.py tests/unit/ql/test_frag.py tests/unit/ql/test_select.py -q`，确认全绿。

---

### Task 2: `project()` 反向依赖衰减与按边类型 Hub 扇出阻尼

**Files:** Modify `codesense/ql/operators/project.py`, `tests/unit/ql/test_project_operator.py`, `tests/unit/ql/compile/test_emit.py`。

**Interfaces & Exact Semantics:**
- `codesense/ql/operators/project.py`：
  - 定义常量：`_BACKWARD_FANOUT_EDGES = frozenset({"calls", "references", "imports"})`。
  - 新增纯辅助函数 `_scale_evidence(evidence: Evidence, scale: float) -> Evidence`：
    - 若 `scale >= 1.0` 或 `not evidence.unit_hits`，直接返回原 `evidence`（零拷贝）；
    - 否则重建 `unit_hits`，将每条 `UnitHit` 的 `score` 乘以 `scale`，`term_weights` 各项权重乘以 `scale`（保留其余字段与 `verdicts` 不变）。
  - 在 `project(...)` 内：
    - 计算 `decay = float(ctx.project_backward_decay)`、`pivot = float(ctx.project_hub_fanout_pivot)`、`damping_enabled = direction == "backward" and (decay < 1.0 or pivot > 0.0)`；
    - 对每个 `source_id`：
      1. 若 `include_self` 且通过 `wanted` 过滤，将未缩放的 `src_ev` 合并到 `evidence[source_id]`；
      2. 获取 `selected = ctx.edges.out_edges(...)` 或 `ctx.edges.in_edges(...)`；
      3. 若 `damping_enabled`，单趟遍历 `selected`，对 `rel.kind in _BACKWARD_FANOUT_EDGES` 收集 `targets_by_kind[rel.kind].add(rel.source_id)`（注意：`fanout` 在 `kind` 过滤前基于所有通过 `min_confidence` 的同类型入边计算）；
      4. 维护 `scaled_by_kind: dict[str, Evidence] = {}`，遍历 `selected`：
         - 仅当 `damping_enabled and relation.kind in _BACKWARD_FANOUT_EDGES` 时，惰性计算该 `relation.kind` 对应的 `fanout = len(targets_by_kind[relation.kind])`、`hub_scale = 1.0 / math.sqrt(fanout / pivot) if pivot > 0.0 and fanout > pivot else 1.0` 与 `scaled_by_kind[relation.kind] = _scale_evidence(src_ev, decay * hub_scale)`；
         - 其余情况（`forward`、`in_file`、`contains`、`implements`/`extends`/`overrides`）直接复用 `src_ev`；
         - 合并 `graph_hit`（`score=0.0`）并写入目标节点证据。

- [ ] **Step 1: 写失败测试。**
  - 在 `tests/unit/ql/test_project_operator.py` 新增：
    - `test_backward_dependency_projection_applies_base_decay_below_hub_pivot`：单个源节点有 2 条 `calls` 入边（`fanout=2 <= 5`），验证投影后目标 `score` 与 `term_weights` 精确缩放为 `0.85×`，同时源节点自身经 `include_self=True` 保持 `1.0×`；
    - `test_backward_hub_projection_applies_sqrt_fanout_damping`：构造 20 个调用方（`fanout=20, pivot=5.0` → `hub_scale = 1/sqrt(4) = 0.5`，总系数 `0.85 * 0.5 = 0.425`），验证每个调用方分数精确为 `0.425×`，且即便 `kind="method"` 只过滤出其中 2 个目标，`fanout` 仍按源节点真实入边去重目标数 `20` 计算；
    - `test_duplicate_edges_to_same_caller_count_once_in_fanout`：用自定义 `EdgeStore` 对同一调用方返回多条同类型 `calls` 边（不同 `site`），验证去重目标数正确；
    - `test_non_damped_edges_and_forward_direction_remain_unattenuated`：验证 `in_file`、`contains`（正向与反向）、`implements` / `extends` / `overrides`（正向与反向）、以及 `direction="forward"` 的 `calls` / `references` / `imports` 全部保持 `1.0×`；
    - `test_mixed_edge_backward_projection_matches_union_of_separate_projections`：
      - ① `project(anchor, ctx, edge=("calls", "references"), direction="backward")` 与 `project(..., edge="calls", direction="backward") | project(..., edge="references", direction="backward")` 对每个节点的 `rank_score` 严格相等；
      - ② `project(anchor, ctx, edge=("contains", "references"), direction="backward")` 中 `contains` 目标保持 `1.0×`，`references` 目标按 `references` 独立扇出衰减；
    - `test_disabling_project_damping_restores_legacy_unattenuated_scores`：`EvalContext(..., project_backward_decay=1.0, project_hub_fanout_pivot=0.0)` 下高扇入 `calls` 反向投影保持 `1.0×`；
    - `test_convergent_structural_evidence_through_damped_project_does_not_double_count`：源节点同时有 `lexical` 与 `coherence`（`0.20`）证据，经 `base | project(base, ctx, edge="calls", direction="backward")` 汇合回同一节点时，结构分保持 `0.20` 而非 `0.34`/`0.37`。
  - 在 `tests/unit/ql/compile/test_emit.py` 新增 `test_planned_backward_project_matches_emitted_script_with_damping`：构造带反向 `calls`/`references` `result_relation` 的 `QuerySpec`，在默认（`0.85 / 5.0`）与非默认（`0.6 / 2.0`）`EvalContext` 下分别验证 `Plan.run(ctx)` 与执行 `to_script(plan, spec)` 的命中顺序与每个节点 `rank_score` 完全一致。
- [ ] **Step 2: 运行失败用例。** `pytest tests/unit/ql/test_project_operator.py tests/unit/ql/compile/test_emit.py -k "damping or hub or mixed_edge or unattenuated or legacy or double_count" -q`，确认新增用例失败。
- [ ] **Step 3: 最小实现。** 更新 `codesense/ql/operators/project.py`。
- [ ] **Step 4: 验证。** `pytest tests/contract/test_ql_isolation.py tests/unit/ql/ -q`，确认全部 QL 契约与单测全绿。

---

### Task 3: 离线重放与调试导出参数校验对齐（`evaluation/script_replay.py`）

**Files:** Modify `evaluation/script_replay.py`, `tests/unit/evaluation/test_script_replay.py`。

**Interfaces & Exact Semantics:**
- `evaluation/script_replay.py::_validate_context_overrides`：
  - 将 `"project_backward_decay"` 与 `"project_hub_fanout_pivot"` 加入 `weights` 允许集合；
  - 落实与 `EvalContext.__post_init__` **完全一致**的数值范围校验：
    - `project_backward_decay`：`not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value) and 0 < value <= 1`；
    - `project_hub_fanout_pivot`：`not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value) and value >= 0`；
    - 越界（如 `project_backward_decay=0`、`project_backward_decay=1.2`、`project_hub_fanout_pivot=-0.1`、`True`、`nan`）抛出 `ValueError`。
  - `export_debug_scripts` 复用 `_validate_context_overrides` 并将 `context_overrides` 写入生成脚本的 `_replay_overrides`，确保原生 IDE 调试与批量重放一致。

- [ ] **Step 1: 写失败测试。**
  - 在 `tests/unit/evaluation/test_script_replay.py` 新增：
    - 验证 `_validate_context_overrides` 接受 `{"project_backward_decay": 1.0, "project_hub_fanout_pivot": 0.0}` 与 `{"project_backward_decay": 0.85, "project_hub_fanout_pivot": 5.0}`；
    - 参数化验证非法值 `{"project_backward_decay": 0.0}`、`{"project_backward_decay": -0.1}`、`{"project_backward_decay": 1.5}`、`{"project_backward_decay": True}`、`{"project_hub_fanout_pivot": -1.0}`、`{"project_hub_fanout_pivot": False}` 均抛 `ValueError`；
    - 验证 `replay_evaluation(..., context_overrides=...)` 与 `export_debug_scripts(..., context_overrides=...)` 能正确应用和恢复 `project_backward_decay` / `project_hub_fanout_pivot`。
- [ ] **Step 2: 运行失败用例。** `pytest tests/unit/evaluation/test_script_replay.py -k "project_backward or project_hub" -q`，确认失败。
- [ ] **Step 3: 最小实现。** 更新 `evaluation/script_replay.py::_validate_context_overrides`。
- [ ] **Step 4: 验证。** `pytest tests/unit/evaluation/test_script_replay.py -q`，确认全绿。

---

## Phase 2：四路由离线验收、产物归档与文档收口

### Task 4: 基于真实产品代码的四份报告 × 四条路由离线验收

**Inputs（只读，绝不覆盖）：**
- `outputs/taskflow_python/codesense-evaluation-qwen4-1206-4.json`（`Py-q4`，16 题）
- `outputs/open_swe_traces/codesense-evaluation-qwen4-1206.json`（`Jv-q4`，12 题）
- `outputs/taskflow_python/codesense-evaluation-qwen3.7-1206-4.json`（`Py-q3.7`，16 题）
- `outputs/open_swe_traces/codesense-evaluation-qwen3.7-1206.json`（`Jv-q3.7`，12 题）

**Verification Steps:**
- [ ] **Step 1: 使用正式产品代码（不打任何 monkeypatch）运行四路由离线验收脚本**（存入 scratch 目录，不污染 `scripts/`）：
  - `codegen` / `ultra-codegen` 调用正式 `evaluation.script_replay.replay_evaluation`；
  - `planned` 使用各报告落盘的固定 `understanding` 调用正式 `codesense.search.search(..., route="planned")`（零 LLM）；
  - `lexical` 调用正式 `codesense.search.search(..., route="lexical")`；
  - 分别跑两组配置：① 回退旧行为（`project_backward_decay=1.0, project_hub_fanout_pivot=0.0`）；② 新默认（`0.85 / 5.0`）。
- [ ] **Step 2: 核对全部验收红线**（记录全部 9 项指标：`File@20`、`File MRR`、`Func MRR`、`Class MRR`、`Fn@5`、`Fn@10`、`Fn@20`、`Cls@20`、`Cls F1`）：
  - 回退组（`1.0 / 0.0`）相对原报告既有指标 **0.00pp 零漂移**；
  - 默认组（`0.85 / 5.0`）：
    - `lexical` 与 `planned`（4 份报告）全部 9 项指标 **0.00pp 零漂移**；
    - 4 份报告 × `codegen` / `ultra-codegen` 全部 `@5/@10/@20` 召回（`File@20`、`Fn@5`、`Fn@10`、`Fn@20`、`Cls@20`）**零回撤（`≥ 0.00pp`）**；
    - `Py-q4` 核心收益与 `Jv-q4` MRR 容忍红线（`File MRR ≤ 2.0pp`、`Func MRR ≤ 3.0pp`、`Class MRR ≤ 0.5pp`）全部通过，且精确复现 `outputs/replay/project-damping-verification-2026-12-07.json` 的数字；
    - `Py-q3.7` 与 `Jv-q3.7` 全部 9 项指标零回撤。
- [ ] **Step 3: 归档可复现实验产物**到 `outputs/replay/project-damping-2026-12-07/`（受 `.gitignore` 忽略，不提交）：
  - `summary.json`（含配置快照、git commit / dirty 状态、输入报告路径、四份报告 × 四条路由 × 两组配置的完整 9 项指标与差值）；
  - `README.md`（简洁可读的参数快照、对比表和通过结论）。

---

### Task 5: 质量门禁检查与文档收口

- [ ] **Step 1: 运行全套静态与测试门禁**：
  - `ruff check .` → `All checks passed!`
  - `ruff format --check .` → 全部文件已格式化
  - `pytest tests/contract/test_ql_isolation.py tests/unit/ql/ tests/unit/llm/ tests/unit/test_search.py tests/unit/evaluation/test_script_replay.py -q` → 全绿
- [ ] **Step 2: 同步文档**（仅在 Phase 2 验收通过后执行）：
  - 更新 `CHANGELOG.md`：新增一条精炼记录，说明 `project()` 反向依赖衰减（`0.85`）与按边类型 Hub 阻尼（`pivot=5.0`）、`Evidence.score_channels()` 同源结构见证取 `max` 契约、`script_replay` 覆盖校验，以及四份报告 × 四路由的实测结果（含 `Jv-q4` 小幅 MRR 权衡与归档路径）；
  - 更新 `evaluation/README.md`：在离线重放与 `context_overrides` 参数说明中补充 `project_backward_decay` 与 `project_hub_fanout_pivot` 的默认值及回退旧行为参数。
- [ ] **Step 3: 检查 `git status` / `git diff --stat`**，确认未提交任何密钥、`outputs/` 产物或临时文件，向用户汇报最终验收结果。
