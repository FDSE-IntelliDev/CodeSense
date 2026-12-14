# P1 实施计划：线上/离线 Replay 对齐与 S-1～S6 Oracle 漏斗诊断

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. 配套设计文档见 [2026-12-12-p1-replay-parity-and-oracle-funnel-design.md](../specs/2026-12-12-p1-replay-parity-and-oracle-funnel-design.md)（Rev.2）。未获用户授权前不自动提交或推送。

**Goal:** 在零 LLM 成本、零改动 `codesense/ql/` 语义、不破坏线上 `search()` 与 `judge=True` 路径的前提下，分 P1-A（保真对齐）与 P1-B（S-1～S6 四分类漏斗）两步落地：
1. 在 `codesense/search.py` 抽取公共确定性后处理 `finalize_deterministic_candidates()` 与 `_build_rerank_pool_ids()`（返回 `DeterministicStageBundle` + `RerankPoolEntry`），严格区分 `pool_limit = limit + pool_margin`（S6）与 `effective_candidate_limit = max(CODEGEN_CANDIDATE_LIMIT, pool_limit)`（S1b），并将切分边界放在 `Target Enforcement + 可选 Intent Fallback` 之后以完整保住 `judge=True` 路径；
2. 对齐 `evaluation/script_replay.py`（补齐 S1b 外层 `top()`、透传报告 `pool_margin` / `enable_candidate_expansion`、调用共享后处理、对未持久化真实 judge 显式标注 `parity_unsupported_reason`），并通过 **S5 历史 88/88 逐题一致校验** 与 **S6 Mock-Reranker 7 场景合成一致校验**；
3. 实现 `evaluation/oracle_funnel.py` 与薄手动脚本 `scripts/analyze_oracle_funnel.py`：在 replay 执行命名空间无侵入观测 9 个 QL 算子（含 `boost` 双分支与 `cohere` 排位变动），严格区分 `symbol_id` / `(file, qualified_name, kind, line)` 候选身份与 `_score()` 评分身份，产出数学上严格非负的互斥五分划（`success`、`ranking_loss`、`pre_pool_loss`、`composition_loss`、`retrieval_miss` + 正向 `recovered_after_s0` / `recovered_from_zero` + 大 Gold `budget_loss`）、4 个固定评估切片、60% 决策结论、典型 Case 逐阶段追踪，以及可选的冻结 S6 池导出（供 P3-A 复用）；
4. 在 Loc-Bench 44 题（及共同 42 题交集）上完成端到端真实数据回放验收与漏斗报告落盘。

**Architecture:** 严格遵守 `ARCHITECTURE.md` 与 `AGENTS.md`：`codesense/ql/` 零修改（由 `tests/contract/test_ql_isolation.py` 门禁）；线上/离线唯一确定性后处理收口于 `codesense/search.py`；回放与 Oracle 诊断逻辑放 `evaluation/script_replay.py` 与 `evaluation/oracle_funnel.py`（复用 P0 的 `evaluation/benchmark_slices.py`）；`scripts/analyze_oracle_funnel.py` 仅放顶部注释常量与转发调用（无 `argparse`）。

**Tech Stack:** Python >=3.10（conda `codesearch`）、标准库 `dataclasses`/`json`/`pathlib`/`collections`/`time`、`pytest`、`ruff`。

---

## Global Constraints

- 运行测试与检查前激活 conda 环境 `codesearch`（`conda run -n codesearch ...`）。
- `codesense/ql/` 零改动；完成后必须通过 `pytest tests/contract/test_ql_isolation.py`。
- 模块顶层只放定义，不执行读盘、起进程或 `print`。
- `codesense/search.py` 抽取公共函数必须对现有线上 `search()` **严格行为等价**（含 `judge=True`、`rerank=True/False`、`lexical` 豁免、小 $K$ 边界），`tests/unit/test_search.py` 必须零回归。
- 单元测试 100% 离线执行（合成 `Index`/`EvalContext` + Mock `SnippetReranker`，严禁联网或调用真实 LLM）。
- 严格 TDD：每个 Task 先写失败测试并运行确认失败，再做最小实现直至绿灯。
- 不覆盖原始评估报告；产物写盘统一原子替换；不提交 `outputs/`；未获用户授权不 commit 或 push。

---

## 文件与职责清单

| 文件 | 操作与职责 |
| :--- | :--- |
| `codesense/search.py` | **修改**：新增 `RerankPoolEntry`、`DeterministicStageBundle`、`_build_rerank_pool_ids()`、`finalize_deterministic_candidates()`；`search()` 与 `_rerank_snippets()` 直接复用，保留 `judge=True` 位置与 `pool_limit` / `effective_candidate_limit` 双上限区分。 |
| `evaluation/script_replay.py` | **修改**：`finalize_replay()` 补齐 S1b 外层 `top(answer, effective_candidate_limit, ...)` + S2 `_enforce_target` + 共享 `finalize_deterministic_candidates()`；移除旧 `limit <= 20` 与硬编码 `top(answer, 20)`；支持 `pool_margin` / `enable_candidate_expansion` / `return_bundle`；识别未持久化的历史 `judge=True` 并标记 `parity_unsupported_reason`。 |
| `evaluation/oracle_funnel.py` | **新建**：`OBSERVED_OPERATORS`、9 算子只读代理（含 `boost` 双输入观测与 `cohere` 排位变动）、双身份去重规则、S-1～S6 漏斗采集、非负互斥四分类损失 + `recovered_after_s0`/`budget_loss`、60% 决策器、S5 历史 Parity 校验器、4 固定切片聚合、可选冻结 S6 池导出（含 `SnippetReader` 片段）。 |
| `scripts/analyze_oracle_funnel.py` | **新建**：薄手动入口脚本（无 `argparse`），顶部配置 `REPORT`、`BENCHMARK`、`INDEXES_DIR`、`PROJECTS_DIR`、`ROUTES`、`COHORT_REPORTS`、`OUTPUT`、`FROZEN_POOL_OUTPUT`，先跑 S5 88/88 Parity Gate，通过后产出 S-1～S6 漏斗与决策摘要。 |
| `tests/unit/test_search.py` | **修改**：新增 S6 合成一致性测试（Mock `SnippetReranker` 拦截 7 种边界场景与 `finalize_deterministic_candidates` 逐字段比对）。 |
| `tests/unit/evaluation/test_script_replay.py` | **修改**：适配并新增 `enable_candidate_expansion=True`、Roll-up/Cluster/Backfill、小 $K$（`K=3, margin=5`）、无 `top()` 脚本及 `parity_unsupported_reason` 单测。 |
| `tests/unit/evaluation/test_oracle_funnel.py` | **新建**：覆盖 9 算子观测（含 `modin-3404` 型 `boost` Composition Loss）、后处理捞回非负守恒（模拟 `tfl-live-tracker-7`）、多符号同限定名双身份（模拟 `Grid.face_lon`）、$|G| > K$ 预算溢出、`Total Loss == 0` 边界、60% 决策四分支与冻结 S6 池导出。 |

依赖顺序：`Task 1 → Task 2 → Task 3 → Task 4 → Task 5 → Task 6`。

---

## Task 1：抽取线上/离线共享确定性后处理（`codesense/search.py`）

**Files:**
- Modify: `codesense/search.py`, `tests/unit/test_search.py`

**Interfaces & Exact Semantics:**
- 在 `codesense/search.py` 定义不可变数据类：
  - `RerankPoolEntry(frozen=True, slots=True)`: `candidate_id: int`, `symbol_id: int`, `source: str`, `hit: Hit`
  - `DeterministicStageBundle(frozen=True, slots=True)`:
    - `target: tuple[str, ...]`
    - `enforced_frag: Frag`（S2 入口快照）
    - `expanded: ExpandedPool | None`（S3）
    - `static_hits: tuple[Hit, ...]`（S4）
    - `final_hits: tuple[Hit, ...]`（S5）
    - `supplementation: CodegenSupplementation | None`
    - `rerank_pool_ids: tuple[int, ...]`（S6 有序 ID，长度 $\le \text{pool\_limit}$）
    - `rerank_pool_entries: tuple[RerankPoolEntry, ...]`（`materialize_rerank_pool=True` 时填充，线上默认空元组零开销）
    - `notes: tuple[str, ...]`
- 抽取 `_build_rerank_pool_ids(static_hits, frag, expanded, *, ctx, target, pool_limit) -> list[int]`：
  - 严格复用原 `_rerank_snippets()` 第 1187–1210 行排序逻辑：`static_hits` 排前，再按 `expanded.addition_scores[sid]` 或 `rank_score(frag, sid, **options)` 降序、`-sid` 稳定决胜补齐至 `pool_limit`（**保持 `pool_limit = limit + pool_margin if limit > 0 else 0`，不与 `CODEGEN_CANDIDATE_LIMIT` 混用**）。
- 抽取 `finalize_deterministic_candidates(...) -> DeterministicStageBundle`：
  - 接收已完成 `S2 _enforce_target`（以及线上可选 `Intent Fallback`）的 `frag`，依次执行：
    1. `S3 Candidate Expansion`（`route != "lexical"` 且 `enable_candidate_expansion` 且 `limit > 0` 且 `len(frag)`）；
    2. `S4 Static Top-K`（`protected_static_select` + `_materialise_ordered`，或无新增时走 `_rank`）；
    3. `S5 Lexical Backfill`（仅 `route in CODEGEN_ROUTES`）；
    4. `S6 Rerank Pool IDs`（`route != "lexical"` 且 `limit > 0` 时调用 `_build_rerank_pool_ids`；当 `materialize_rerank_pool=True` 时按 `_rerank_snippets` 相同 `source` 规则标注 `"backfill"` / `"rollup"` / `"cluster"` / `"base"` 并物化 `RerankPoolEntry`）。
- 线上 `search()`：
  - 保持第 752 行 `_enforce_target` → 第 760–810 行可选 `judge` 顺序**完全不变**；
  - 第 817–866 行改为调用 `bundle = finalize_deterministic_candidates(...)`；
  - `_rerank_snippets()` 复用 `_build_rerank_pool_ids()`（或直接消费 `bundle.rerank_pool_ids`），保证 S6 唯一事实来源。

**Steps:**
- [ ] **Step 1.1**：在 `tests/unit/test_search.py` 先写 **S6 合成一致性失败测试**：用 Mock `SnippetReranker` 拦截 `search(..., rerank=True)` 传入的 `RerankCandidate` 列表，逐字段比对 `finalize_deterministic_candidates(..., materialize_rerank_pool=True).rerank_pool_entries`（`candidate_id`, `symbol_id`, `static_rank`, `source`, `file`, `name`, `line`），覆盖 7 类场景：
  1. 触发 Owner Class Roll-up；
  2. 触发 Main-File Cluster；
  3. 触发 Lexical Backfill（不足 `limit` 饥饿池）；
  4. `enable_candidate_expansion=False`；
  5. 非默认小 $K$（`limit=3, pool_margin=5` → 验证 `pool_limit == 8` 而非 20）；
  6. 空候选；
  7. 仅 `target=("file",)`。
- [ ] **Step 1.2**：运行 `conda run -n codesearch pytest tests/unit/test_search.py -k "rerank_pool_parity" -q` 确认失败（新导出函数尚不存在）。
- [ ] **Step 1.3**：在 `codesense/search.py` 实现 `RerankPoolEntry`、`DeterministicStageBundle`、`_build_rerank_pool_ids()` 与 `finalize_deterministic_candidates()`，并重构 `search()` / `_rerank_snippets()` 调用它们。
- [ ] **Step 1.4**：运行全量 `conda run -n codesearch pytest tests/unit/test_search.py -q`，确认既有测试（含 `judge=True` 与 `rerank=True`）及新增 7 场景测试 100% 通过。

---

## Task 2：对齐离线 `evaluation/script_replay.py` 与 S1b/S2–S6 契约

**Files:**
- Modify: `evaluation/script_replay.py`, `tests/unit/evaluation/test_script_replay.py`

**Interfaces & Exact Semantics:**
- `finalize_replay(...)` 参数扩展（保持向后兼容默认值）：
  - `pool_margin: int = 15`
  - `enable_candidate_expansion: bool = True`
  - `return_bundle: bool = False`（为 True 时在返回 dict 中挂 `"deterministic_bundle": bundle` 与 `"s1b_frag": bounded_frag` 供 P1-B 消费）
  - 放宽 `limit` 校验为正整数（`not isinstance(limit, bool) and isinstance(limit, int) and limit > 0`），不再硬编码 `<= 20`。
- 当 `script_error is None` 时，严格复现线上步骤：
  1. `pool_limit = limit + pool_margin if limit > 0 else 0`
  2. `effective_candidate_limit = max(CODEGEN_CANDIDATE_LIMIT, pool_limit)`
  3. **S1b**：`bounded = top(answer, effective_candidate_limit, **_ranking_options(ctx, target))`（对应 [search.py:1767](../../../codesense/search.py#L1767)）
  4. **S2**：`enforced = _enforce_target(bounded, ctx, target)`
  5. **S3–S6**：`bundle = finalize_deterministic_candidates(enforced, ctx=ctx, query=query, route=actual_route, target=target, limit=limit, pool_margin=pool_margin, enable_candidate_expansion=enable_candidate_expansion, materialize_rerank_pool=return_bundle)`
- 在 `_finish()` / `_replay_group()` 中：
  - 从 `report["config"]` 读取并透传 `candidate_pool_margin`（默认 15）、`enable_candidate_expansion`（默认 True）与 `search_limit`（默认 20）；
  - 检测历史记录是否真实运行过未持久化裁判结果的 `judge=True`（例如 `notes` 或 `runtime` 标记触发了 `intent` judge 且无保存裁决），若命中则显式写入 `parity_unsupported_reason = "historical_llm_judge_unpersisted"`，不伪造一致结论。

**Steps:**
- [ ] **Step 2.1**：在 `tests/unit/evaluation/test_script_replay.py` 新增失败测试：
  1. 开启 `enable_candidate_expansion=True` 且触发 Roll-up/Cluster 时，`finalize_replay` 与线上 `search(..., rerank=False)` 的 `hits` 序列与分数逐位一致；
  2. 无 `top()` 的脚本产出 >35 个候选时，S1b 外层 `effective_candidate_limit` 与线上一致截断；
  3. 小 $K$（`limit=3, pool_margin=5`）时 `bundle.rerank_pool_ids` 长度上限为 8；
  4. 历史触发真实 LLM judge 的记录正确标注 `parity_unsupported_reason`。
- [ ] **Step 2.2**：运行 `pytest tests/unit/evaluation/test_script_replay.py -q` 确认新增测试失败。
- [ ] **Step 2.3**：修改 `evaluation/script_replay.py`。
- [ ] **Step 2.4**：运行 `pytest tests/unit/evaluation/test_script_replay.py -q` 确认全部通过。

---

## Task 3：算子级只读观测器（S-1）与 S-1～S6 漏斗采集器（`evaluation/oracle_funnel.py` 前半部）

**Files:**
- Create: `evaluation/oracle_funnel.py`, `tests/unit/evaluation/test_oracle_funnel.py`

**Interfaces & Exact Semantics:**
- `OBSERVED_OPERATORS = frozenset({"match", "eval_unit", "project", "reach", "hop", "only", "boost", "cohere", "top"})`
- `OperatorCallSummary(frozen=True, slots=True)`:
  - `operator: str`, `call_index: int`, `candidate_count: int`, `unique_file_count: int`
  - `matched_gold_files: tuple[str, ...]`, `matched_gold_functions: tuple[str, ...]`
  - `gold_best_ranks: dict[str, int]`（记录输出中每个命中 Gold 元素的最佳 1-based 静态排名）
  - `limit_arg: int | None = None`（仅 `top`）
  - `boost_inputs: dict[str, object] | None = None`（仅 `boost`：分别记录 `primary` 与 `aux` 的 `candidate_count`、`matched_gold_files`、`matched_gold_functions`）
  - `cohere_rank_changes: dict[str, dict[str, int]] | None = None`（仅 `cohere`：记录输入/输出共有 Gold 的 `before_rank`、`after_rank`、`delta`）
- `ScriptObserver`：
  - `wrap_namespace(namespace: dict[str, object]) -> dict[str, object]`：仅浅拷贝 `namespace` 并包装 `OBSERVED_OPERATORS` 中的可调用项，原样返回原算子输出，绝不改动 `codesense/ql/`；
  - 对每个输出 `Frag`（以及 `boost` 双输入 `Frag`）即时抽取其与该题 Gold 的交集，不保留大 `Frag` 引用（除记录供 S0 使用的末次 `top()` `input_frag` 与所有 `top()` 的 `(input_frag, output_frag, k)` 轻量索引）；
  - 确定 `S0`：优先取满足 `obs.output_frag is answer` 的末次 `top()` 的 `input_frag`；若脚本末行对 `top()` 结果有变量重绑但等价则取最后一次 `top()` 的 `input_frag`；若无任何 `top()` 调用则 `S0 = answer` 且 `has_top_call = False`。
- **双身份严格分离**：
  - 候选计数与位置身份：运行期 `Frag` / `RerankPoolEntry` 严格按 `symbol_id` 去重计数（绝不合并同文件同限定名不同行号的 getter/setter）；历史报告校验按 `(file, qualified_name, kind, line)` 逐位比对；
  - 评分身份：仅在求 Gold 覆盖集 $M_s^{\text{file}}$ 与 $M_s^{\text{fn}}$ 时，复用 `evaluation.retrieval_metrics` 相同的 `file` 与 `(file, qualified_name)` 归一化规则（并尊重 `include_test_files`）。

**Steps:**
- [ ] **Step 3.1**：创建 `tests/unit/evaluation/test_oracle_funnel.py`，先写算子观测与双身份单元测试：
  1. 单次 `top()`、多次 `top()`、无 `top()` 三类脚本准确提取 `S0` 且脚本最终 `answer` 零变化；
  2. `modin-3404` 风格 `boost(members, params)`：`aux` 分支命中目标而 `boost` 输出丢失时，`boost_inputs["aux"]` 与 `S-1` 准确捕获目标；
  3. `cohere()` 观测准确记录 Gold 排位前移/后移；
  4. `Grid.face_lon`（同文件同限定名、line 1041 与 1052 两个不同 `symbol_id`）验证 `candidate_count == 2` 而 `matched_gold_functions` 按 `(file, qualified_name)` 正确计为 1 个金标命中。
- [ ] **Step 3.2**：运行 `pytest tests/unit/evaluation/test_oracle_funnel.py -q` 确认失败。
- [ ] **Step 3.3**：实现 `evaluation/oracle_funnel.py` 的观测器与阶段指标提取部分。
- [ ] **Step 3.4**：运行 `pytest tests/unit/evaluation/test_oracle_funnel.py -q` 确认通过。

---

## Task 4：非负四分类损失归因、60% 决策器、Parity 校验与冻结 S6 池导出（`evaluation/oracle_funnel.py` 后半部）

**Files:**
- Modify: `evaluation/oracle_funnel.py`, `tests/unit/evaluation/test_oracle_funnel.py`

**Interfaces & Exact Semantics:**
- `classify_gold_losses(*, gold: set[str], m_s_minus_1: set[str], m_s0: set[str], m_s5: set[str], m_s6: set[str], limit: int) -> dict[str, object]`：
  - 严格断言 `m_s5 <= m_s6`（S5 必为 S6 子集，违背则直接抛 `AssertionError` 暴露实现 bug）；
  - 互斥五分划（全部严格非负）：
    - `success = m_s5`
    - `ranking_loss = m_s6 - m_s5`
    - `pre_pool_loss = m_s0 - m_s6`
    - `composition_loss = m_s_minus_1 - (m_s0 | m_s6)`
    - `retrieval_miss = gold - (m_s_minus_1 | m_s0 | m_s6)`
  - 正向诊断：
    - `recovered_after_s0 = m_s6 - m_s0`
    - `recovered_from_zero = m_s6 - m_s_minus_1`
  - 大 Gold 预算拆解（当 `len(gold) > limit` 时有效，否则 `budget_loss = 0`）：
    - `achievable_ranking_loss_count = max(0, min(len(m_s6), limit) - len(m_s5))`
    - `budget_loss_count = max(0, len(m_s6) - limit)`（以及相对全集不可避免上限 `irreducible_budget_overflow = max(0, len(gold) - limit)`）
  - 占比计算：仅当 `total_loss > 0` 时返回四类 `shares`；`total_loss == 0` 时 `shares = None`（绝不做 0/0）。
- `decide_priority(loss_shares: Mapping[str, float] | None, *, threshold: float = 0.6) -> dict[str, object]`：
  - 映射 `retrieval_miss → P2`、`composition_loss → Prompt/脚本组合优化`、`pre_pool_loss → 确定性截断/扩池/cohere护栏`、`ranking_loss → P3-A`，均未超 60% 时返回占比最高两项的串联建议。
- `verify_s5_parity(original_route_result, replay_route_result) -> dict[str, object]`：
  - 核对 `actual_route`、有序 `(file, qualified_name, kind, line)`、`abs(score_diff) < 1e-9`、backfill 数量/来源、核心指标 `< 1e-12`；返回 `{"matched": bool, "mismatches": [...]}`。
- `analyze_oracle_funnel(*, report_path: Path, indexes_dir: Path, benchmark_path: Path | None = None, projects_dir: Path | None = None, routes: Sequence[str] = CODEGEN_ROUTES, cohort_query_ids: Sequence[str] = (), output_path: Path | None = None, frozen_pool_output_path: Path | None = None, require_parity: bool = True) -> dict[str, object]`：
  - 先跑全部有效题的 S5 Parity Gate；若 `require_parity=True` 且存在非 `parity_unsupported_reason` 的不一致，在报告中标明 `parity_passed=False` 并附逐题差异明细（拒绝输出误导性决策建议）；
  - 聚合 S-1～S6 七阶段宏平均、四类损失的微平均计数 + 宏平均占比（仅 `total_loss > 0` 样本）、复用 `evaluation/benchmark_slices.py` 输出 4 固定切片与可选 `cohort_query_ids` 交集、高亮典型失败 Case 明细；
  - 当提供 `frozen_pool_output_path` 且 `projects_dir` 存在时，调用 `codesense.source.snippets.SnippetReader` 导出冻结 S6 池 JSONL/JSON（含 `candidate_id`, `symbol_id`, `static_rank`, `source`, `file`, `name`, `qualified_name`, `line`, `end_line`, `evidence`, `snippet`），供 P3-A 直接消费。

**Steps:**
- [ ] **Step 4.1**：在 `tests/unit/evaluation/test_oracle_funnel.py` 新增失败测试：
  1. `tfl-live-tracker-7` 模拟用例（`m_s_minus_1=∅, m_s0=∅, m_s5={fn1}, m_s6={fn1}, gold={fn1, fn2}`）：验证四类损失全 `>= 0`、`retrieval_miss={fn2}`、`recovered_after_s0={fn1}`、`recovered_from_zero={fn1}`、恒等式 `sum == |G|`；
  2. `modin-3404` 模拟用例（`m_s_minus_1={fn1, fn2, fn3}, m_s0={fn1}, m_s5={fn1}, m_s6={fn1}`）：验证 `composition_loss={fn2, fn3}`；
  3. $|G| > K$ 预算溢出用例与 `total_loss == 0`（`shares is None`）用例；
  4. `decide_priority` 60% 门槛覆盖全 5 个分支（4 个单主导 + 1 个双路串联）；
  5. `verify_s5_parity` 正例通过、顺序/分数/backfill 偏差精准报出；
  6. 冻结 S6 池导出校验字段齐全且 `snippet` 非空。
- [ ] **Step 4.2**：运行 `pytest tests/unit/evaluation/test_oracle_funnel.py -q` 确认新增测试失败。
- [ ] **Step 4.3**：补完 `evaluation/oracle_funnel.py`。
- [ ] **Step 4.4**：运行 `pytest tests/unit/evaluation/test_oracle_funnel.py -q` 确认全部通过。

---

## Task 5：薄手动分析脚本（`scripts/analyze_oracle_funnel.py`）

**Files:**
- Create: `scripts/analyze_oracle_funnel.py`
- Modify: `tests/unit/evaluation/test_oracle_funnel.py`（增加脚本常量加载与冒烟测试）

**Interfaces & Exact Semantics:**
- 顶部集中注释常量（无 `argparse`，不写业务逻辑）：
  - `REPORT = "outputs/locbench/codesense-evaluation-qwen37-clean-1211-rerank.json"`
  - `BENCHMARK = "outputs/locbench/locbench_v1_benchmark_raw.jsonl"`
  - `INDEXES_DIR = "evaluation/projects/.indexes"`
  - `PROJECTS_DIR = "evaluation/projects"`
  - `ROUTES = ("codegen", "ultra-codegen")`
  - `COHORT_REPORTS = ("evaluation/claude/outputs/claude-evaluation-locbench_raw-qwen37-turn50-1211.json",)`（可选：自动提取三方共同成功 42 题交集）
  - `OUTPUT = "outputs/locbench/oracle-funnel-qwen37-1211.json"`
  - `FROZEN_POOL_OUTPUT = "outputs/locbench/frozen-s6-pool-qwen37-1211.json"`（空字符串关闭）
  - `REQUIRE_PARITY = True`
  - `SPOTLIGHT_INSTANCE_IDS = ("modin-project__modin-3404", "kiasambrook__tfl-live-tracker-7", "nautobot__nautobot-6837", "zulip__zulip-31168", "UXARRAY__uxarray-1117", "Project-MONAI__MONAI-8123")`
- `main()` 调用 `analyze_oracle_funnel(...)` 并打印精简控制台报告：Parity 通过率、S-1～S6 漏斗表、File/Function 四分类损失占比与决策建议、4 固定切片汇总、Spotlight Case 逐阶段诊断。

**Steps:**
- [ ] **Step 5.1**：在 `tests/unit/evaluation/test_oracle_funnel.py` 新增脚本冒烟测试（`monkeypatch` 指向临时 fixture）。
- [ ] **Step 5.2**：创建 `scripts/analyze_oracle_funnel.py`。
- [ ] **Step 5.3**：运行 `pytest tests/unit/evaluation/test_oracle_funnel.py -q` 确认通过。

---

## Task 6：全量质量门禁与 Loc-Bench 真实 88 脚本回放验收

**Steps:**
- [ ] **Step 6.1**：运行代码规范与核心测试套件：
  ```bash
  conda run -n codesearch ruff check codesense/search.py evaluation/script_replay.py evaluation/oracle_funnel.py scripts/analyze_oracle_funnel.py tests/unit/test_search.py tests/unit/evaluation/test_script_replay.py tests/unit/evaluation/test_oracle_funnel.py
  conda run -n codesearch ruff format --check codesense/search.py evaluation/script_replay.py evaluation/oracle_funnel.py scripts/analyze_oracle_funnel.py tests/unit/test_search.py tests/unit/evaluation/test_script_replay.py tests/unit/evaluation/test_oracle_funnel.py
  conda run -n codesearch pytest tests/contract/test_ql_isolation.py tests/unit/test_search.py tests/unit/evaluation/test_script_replay.py tests/unit/evaluation/test_oracle_funnel.py -q
  ```
- [ ] **Step 6.2**：运行真实 Loc-Bench 离线回放与漏斗诊断：
  ```bash
  conda run -n codesearch python scripts/analyze_oracle_funnel.py
  ```
- [ ] **Step 6.3**：逐项核验收口指标：
  1. **P1-A 硬门槛**：`codegen` 44 题 + `ultra-codegen` 44 题（共 88 条）S5 Parity **88/88 = 100% 通过**；
  2. **P1-B 数学守恒**：全部 44 题 × 2 路线无任何负损失，恒等式 `success + ranking_loss + pre_pool_loss + composition_loss + retrieval_miss == |G|` 100% 成立；
  3. **典型 Case 印证**：`modin-3404` 正确归入 `composition_loss`，`tfl-live-tracker-7` 正确记录 `recovered_after_s0 == 1`；
  4. **输出落地**：`outputs/locbench/oracle-funnel-qwen37-1211.json` 与 `outputs/locbench/frozen-s6-pool-qwen37-1211.json` 完整落盘，依据 60% 门槛给出明确的下一阶段路线选择（P2 / Prompt 组合优化 / 截断护栏 / P3-A）。
