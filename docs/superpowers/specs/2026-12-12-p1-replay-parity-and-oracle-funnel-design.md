# P1 设计规范：线上/离线 Replay 对齐与 S-1～S6 Oracle 漏斗诊断（Rev.2）

**日期**：2026-12-12  
**状态**：Rev.2（已采纳 P1-1～P1-5 审核意见，待终审）  
**所属阶段**：P1（P1-A 线上/离线保真对齐 + P1-B 算子级观测与四分类 Oracle 漏斗，零 LLM 成本）  
**依赖**：P0（共享 `evaluation/benchmark_slices.py` 的固定 4 切片契约；P1 仅针对 CodeSense 报告，无 LLM 调用）

---

## 1. 背景与核心问题

首轮 Loc-Bench 42 题配对对比显示：CodeSense `codegen` / `ultra-codegen` 相对 Claude Code 存在 **约 17–18pp File@20 差距** 与 **约 8–12pp Function@20 差距**（按 P0 AST 修正后口径）；在漏掉的目标函数中，**55% 属于文件未召回，45% 属于文件已召回但文件内定位失败**。

但在决定下一阶段优先投入 **P2（两阶段证据驱动 codegen）**、**Prompt/组合优化** 还是 **P3-A（同池 LLM Rerank）** 之前，必须离线准确归因以下四类截然不同的失败原因（其中真实样本 `modin-3404` 与 `tfl-live-tracker-7` 已证实简单漏斗会产生误判）：

1. **Retrieval Miss（算子根本未触达）**：脚本里没有任何算子检索到目标；
2. **Composition Loss（算子触达但在脚本组合中丢失）**：例如 `modin-3404` 中 `match(params)` 已命中 `xgboost_ray.py` 的 `ModinXGBoostActor.set_train_data` 和 `_train`，但因后续 `boost(members, params)` 只给交集加分而未将其保留到 `S0`；
3. **Pre-Pool Loss（进入 `S0` 但在 `top(35)` / `cohere` / 后处理中丢失，未进 `S6`）**；
4. **Ranking Loss（已进入 `S6 Rerank Input Pool`，但被静态排序挤出 `S5 Top-20`）**。

同时，现有 [script_replay.py](../../../evaluation/script_replay.py#L175-L231) 仍停留在旧版 `frag = top(answer, 20)`，未对齐线上 [codesense/search.py](../../../codesense/search.py#L752-L903) 的动态候选池、Candidate Expansion、Protected Static Selection 与 S6 Rerank 输入池构造逻辑。

**本 Spec 的目标**：分 **P1-A** 与 **P1-B** 两步，在零 LLM 成本、不修改 `codesense/ql/` 的前提下，先实现线上/离线确定性流水线 100% 对齐，再建立数学上严格非负、区分四类损失的 **S-1～S6** 离线诊断漏斗。

---

## 2. 非目标（Out of Scope）

* **不修改 `codesense/ql/` 任何算子语义**：QL 算子保持纯标准库与零副作用；算子观测仅在 replay 执行命名空间内通过只读代理完成。
* **不改写历史脚本**：绝不删除脚本里的 `top()` 或重写算子表达式。
* **不调用 LLM**：P1 阶段不执行 S7 LLM Rerank，也不重新生成脚本。
* **不改变线上 `search()` 的任何检索与 `judge=True` 行为**：P1-A 属于严格行为等价重构。

---

## 3. P1-A：抽取线上/离线共享的确定性后处理并建立双层 Parity Gate

### 3.1 完整保留线上语义边界（含 `effective_candidate_limit`、`pool_limit` 与 `judge` 顺序）

线上 [codesense/search.py](../../../codesense/search.py) 的真实确定性控制流包含三处必须严格保留的边界（不可合并或篡改）：

1. **两个独立的上限参数**（参考 [search.py:518](../../../codesense/search.py#L518) 与 `_codegen`）：
   * **S6 Rerank 池上限**：`pool_limit = limit + pool_margin if limit > 0 else 0`（小 $K$ 如 `K=3, margin=5` 时为 `8`，绝不用 `max(CODEGEN_CANDIDATE_LIMIT, ...)` 强拉到 20）；
   * **S1b 脚本运行期外层收口上限**：`effective_candidate_limit = max(CODEGEN_CANDIDATE_LIMIT, pool_limit)`，对应 [search.py:1767](../../../codesense/search.py#L1767) 的 `top(answer, effective_candidate_limit, **_ranking_options(ctx, returned_target))`。
   * Replay 在 `S1 (Script Output)` 与 `S2 (Target Enforcement)` 之间**必须保留 `S1b` 外层 `top(answer, effective_candidate_limit, ...)`**，确保未来遇到未写 `top()` 或写 `top(100)` 的脚本时与线上完全一致。
2. **保留 `Target Enforcement → Intent Fallback (可选) → Candidate Expansion → Static Ranking` 顺序**：
   * 绝不能因为本次实验 `judge=False` 就把 `Target Enforcement` 和 `Candidate Expansion` 焊死而破坏 `judge=True` 路径；
   * 因此公共后处理边界切分在 **`_enforce_target` + 可选 `_judge` 之后**（或允许显式传入 `enforced_frag`），并在离线 replay 遇到“历史执行过真实 `judge=True` 且报告未保存判断结论”的记录时显式标注 `parity_unsupported_reason = "historical_llm_judge_unpersisted"`。

### 3.2 共享数据结构与导出函数（位于 `codesense/search.py`）

```python
@dataclass(frozen=True, slots=True)
class RerankPoolEntry:
    """One ordered entry in S6 Rerank Input Pool, matching _rerank_snippets 1-to-1."""

    candidate_id: int      # 1-based static_rank
    symbol_id: int
    source: str            # "base" | "rollup" | "cluster" | "backfill"
    hit: Hit               # 物化后的完整 Hit（含 file/name/qualified_name/kind/line/score/why）

@dataclass(frozen=True, slots=True)
class DeterministicStageBundle:
    """Shared deterministic post-processing snapshot for online search and offline replay."""

    target: tuple[str, ...]
    enforced_frag: Frag                      # S2: Target Enforcement 后的 Frag
    expanded: ExpandedPool | None            # S3: Candidate Expansion (含 rollup/cluster 集合与加分)
    static_hits: tuple[Hit, ...]             # S4: Protected Static Top-K (或 _rank Top-K)
    final_hits: tuple[Hit, ...]              # S5: Lexical Backfill 后的确定性 Top-K
    supplementation: CodegenSupplementation | None
    rerank_pool_ids: tuple[int, ...]         # S6: 有序 symbol_id（长度 <= pool_limit）
    rerank_pool_entries: tuple[RerankPoolEntry, ...]  # S6: 仅离线诊断或需要时物化
    notes: tuple[str, ...]
```

抽取两个受控公共函数：
1. **`_build_rerank_pool_ids(static_hits, frag, expanded, *, ctx, target, pool_limit) -> list[int]`**
   * 直接提炼自 [search.py:1187-1210](../../../codesense/search.py#L1187-L1210)，保证 S5 全部命中严格排在 S6 前部（`M5 ⊆ M6`），再按 `expanded.addition_scores` / `rank_score` 从剩余节点补足至 `pool_limit`。
   * 线上 `_rerank_snippets()` 直接调用该函数构造候选池。
2. **`finalize_deterministic_candidates(...) -> DeterministicStageBundle`**
   * 接收经过 `S2 Target Enforcement`（及线上可选 `Intent Fallback`）后的 `frag`，串联 `S3 Candidate Expansion → S4 Protected Static Top-K → S5 Lexical Backfill → S6 Rerank Pool IDs`；
   * 参数全部显式注入：`frag`、`ctx`、`query`、`route`、`target`、`limit`、`pool_margin`、`enable_candidate_expansion`、`project=""`、`vocabulary=()`、`judge=False`、`progress=None`、`materialize_rerank_pool=False`；
   * 保留 `route == "lexical"` 保护（跳过 Stage 1 扩展与 Stage 2 重排）。

### 3.3 `evaluation/script_replay.py` 对齐改造

* `finalize_replay(...)` 改为：
  1. 从原报告 `config` 读取并透传 `limit`（移除旧 `<= 20` 限制）、`pool_margin`（默认 15）、`enable_candidate_expansion`（默认 True）；
  2. 计算 `pool_limit = limit + pool_margin if limit > 0 else 0` 与 `effective_candidate_limit = max(CODEGEN_CANDIDATE_LIMIT, pool_limit)`；
  3. 依次执行 `S1b top(answer, effective_candidate_limit, ...)` → `S2 _enforce_target(...)` → `finalize_deterministic_candidates(...)`；
  4. 返回 `S5 final_hits` 作为回放最终静态输出，同时允许通过可选参数返回完整 `DeterministicStageBundle` 供 P1-B 漏斗分析使用。

### 3.4 双层 Parity Gate（S5 历史校验 + S6 合成校验）

1. **第一层：S5 历史报告逐题校验（Loc-Bench 88/88）**
   * 对 [codesense-evaluation-qwen37-clean-1211-rerank.json](../../../outputs/locbench/codesense-evaluation-qwen37-clean-1211-rerank.json) 的 44 题 × 2 路线（`codegen` + `ultra-codegen`，共 88 条成功脚本）离线回放；
   * 逐题比对：
     * `actual_route` 一致；
     * `final_hits` 的有序 `(file, qualified_name, kind, line)` 身份序列与原报告逐位一致，分数误差 `< 1e-9`；
     * Backfill 数量与 `source` 一致；
     * 核心指标（`file_recall`、`function_recall`、`file_mrr`、`function_mrr`、`file_f1`）差值 `< 1e-12`；
   * **硬门槛**：**88/88 必须 100% 一致**，否则先查因修复，绝不进入 P1-B 归因。
2. **第二层：S6 真实 Rerank 输入池一致性合成测试**
   * 在单测中使用 Mock `SnippetReranker` 拦截线上 `search(..., rerank=True)` 实际传入的 `candidates: list[RerankCandidate]`，与离线 `finalize_replay(..., materialize_rerank_pool=True)` 产出的 `bundle.rerank_pool_entries` 逐位比对：
     ```python
     (candidate_id, symbol_id, static_rank, source, file, name, line)
     ```
   * 覆盖 7 类边界场景：Roll-up 新增节点、Cluster 新增节点、Lexical Backfill 补入节点、`enable_candidate_expansion=False`、非默认小 $K$（如 `K=3, margin=5` → `pool_limit=8`）、空候选、仅 file target。

---

## 4. P1-B：算子级候选观测与 S-1～S6 四分类 Oracle 漏斗

### 4.1 算子级只读观测器（S-1 层，`evaluation/oracle_funnel.py`）

仅在离线 replay 构造执行命名空间时，对以下 9 个 QL 算子注入轻量只读包装器（调用原算子并原样返回其 `Frag`，不改动 `codesense/ql/`，不保存庞大完整 `Frag` 落盘）：

```python
OBSERVED_OPERATORS = frozenset({
    "match",
    "eval_unit",
    "project",
    "reach",
    "hop",
    "only",
    "boost",
    "cohere",
    "top",
})
```

每次调用仅记录轻量审计摘要（按该题 Gold 即时求交集，避免内存与磁盘膨胀）：

```json
{
  "operator": "match",
  "call_index": 2,
  "candidate_count": 662,
  "unique_file_count": 48,
  "matched_gold_files": ["modin/experimental/xgboost/xgboost_ray.py"],
  "matched_gold_functions": [
    "modin/experimental/xgboost/xgboost_ray.py:ModinXGBoostActor.set_train_data",
    "modin/experimental/xgboost/xgboost_ray.py:_train"
  ],
  "gold_best_ranks": {"modin/experimental/xgboost/xgboost_ray.py:ModinXGBoostActor.set_train_data": 41}
}
```

* **针对 `boost(primary, aux)` 的专项观测**：除输出 `Frag` 外，分别记录 `primary` 与 `aux` 两个输入分支命中的 Gold 及规模，直接捕捉 `modin-3404` 这类“目标仅出现在 `aux` 分支而被 `boost` 丢弃”的组合损失；
* **针对 `cohere(frag)` 的专项观测**：记录调用前后每个仍在集合中的 Gold 元素的静态排名变化（前移/后移/跌出 Top-35 数）；
* **针对 `top(frag, k)` 的专项观测**：记录所有 `top()` 调用的 `k`、输入/输出规模与丢失的 Gold；`S0 (Pre-Top)` 取产出最终 `answer` 链路的末次 `top()` 调用的 `input_frag`（无 `top()` 时 `S0 = S1`）。
* **审慎解读说明**：`S-1` 仅代表目标曾被某算子触达，不代表高相关性（例如 662 候选的宽泛 `match` 可能偶发命中）；因此每个算子记录均强制附带 `candidate_count` 与 `gold_best_ranks`，供人工与统计联合判断。

### 4.2 完整 S-1～S6 漏斗阶段定义

| 阶段 | 名称 | 来源 | 诊断目的 |
|---|---|---|---|
| **S-1** | `operator_observed` | 所有 `OBSERVED_OPERATORS` 输出（及 `boost` 双分支输入）触达的 Gold 并集（附算子规模与排名） | 区分“算子从未触达（Retrieval Miss）”与“算子触达但在脚本组合中丢弃（Composition Loss）” |
| **S0** | `pre_top` | 末次 `top()` 调用的 `input_frag`（附 `cohere` 前/后排位变动） | 衡量脚本组合完成后、`top(35)` 截断前的实际候选集 |
| **S1** | `script_output` | 脚本最终 `answer` `Frag`（并记录 `S1b` 外层 `effective_candidate_limit` 截断前后差异） | 衡量 `top(35)` 与运行期外层上限的截断损失 |
| **S2** | `target_enforced` | `bundle.enforced_frag` | 衡量 `_enforce_target` 是否误删 Gold |
| **S3** | `candidate_expanded` | `bundle.expanded.frag`（扩展关闭时同 S2） | 衡量 Stage 1（Roll-up + Main-File Cluster）新增覆盖 |
| **S4** | `static_top_k` | `bundle.static_hits` | 衡量静态排序截断到 Top-$K$ 时的排位损失 |
| **S5** | `lexical_backfill` | `bundle.final_hits` | 当前无 Rerank 确定性基线输出 |
| **S6** | `rerank_input_pool` | `bundle.rerank_pool_entries`（长度 $\le \text{pool\_limit}$） | **真实 Rerank 输入池上限**（满足 $M_5 \subseteq M_6$） |

### 4.3 严格区分两套身份规则（杜绝候选预算失真）

针对诸如 `uxarray/grid/grid.py` 中 `Grid.face_lon`（getter line 1041 与 setter line 1052）这类同文件同限定名多符号场景，严禁在统计候选数或排名时按 `(file, qualified_name, kind)` 合并：

| 用途 | 严格身份定义 |
|---|---|
| 运行期候选身份（`Frag` / `RerankPoolEntry`） | `symbol_id`（唯一整数 ID） |
| 历史报告元素身份（Parity 校验 / 排序位置） | `(file, qualified_name, kind, line)` |
| 文件级评分身份（与 `_score()` 严格一致） | `file` |
| 函数级评分身份（与 `_score()` 严格一致） | `(file, qualified_name)` |

每个阶段 $s \in \{\text{S0}, \dots, \text{S6}\}$ 记录：
* `candidate_count`（按 `symbol_id` 计数，真实反映预算占用）；
* `unique_file_count`；
* `file_coverage`、`function_coverage`；
* `oracle_file_recall_at_k` = $\min(|M_s^{\text{file}}|, K) / |G^{\text{file}}|$、`oracle_function_recall_at_k` = $\min(|M_s^{\text{fn}}|, K) / |G^{\text{fn}}|$；
* 相对上一阶段的 `gold_files_lost` / `gold_files_added`、`gold_functions_lost` / `gold_functions_added`。

### 4.4 基于 Gold 集合的非负四分类损失归因（修复减法负数漏洞）

由于 `Target Projection`、`Roll-up`、`Main-File Cluster` 与 `Lexical Backfill` 都会在 S0 之后引入新候选（已由 `kiasambrook__tfl-live-tracker-7` 实证：`S0=0/2 → S5=1/2 → S6≥1/2`），**禁止使用 `Oracle(S0) - Oracle(S6)` 相减公式**。

改为直接基于 Gold 集合 $G$（分别对 File 和 Function 计算）的**互斥且完备集合划分**。令：
* $M_{-1}$ = S-1 全部观测算子触达的 Gold 集合；
* $M_0$ = S0 (`pre_top`) 命中的 Gold 集合；
* $M_5$ = S5 (`lexical_backfill` 最终静态输出) 命中的 Gold 集合；
* $M_6$ = S6 (`rerank_input_pool`) 命中的 Gold 集合（由构造保证 $M_5 \subseteq M_6$）。

单题 5 个互斥子集构成对 $G$ 的精确划分（**全部严格非负**）：

| 集合定义 | 名称 | 物理含义 | 对应优化杠杆 |
|---|---|---|---|
| $M_5$ | `success` | S5 已成功返回 | — |
| $M_6 \setminus M_5$ | `ranking_loss` | 已进入 S6 输入池，但未排进 S5 Top-$K$ | **P3-A（同池 Rerank / 静态排序优化）** |
| $M_0 \setminus M_6$ | `pre_pool_loss` | S0 已包含，但在 `top(35)` / S2–S6 中丢失 | **确定性截断、扩池、排序保护与 `cohere` 调优** |
| $M_{-1} \setminus (M_0 \cup M_6)$ | `composition_loss` | 曾被某算子触达，但在脚本组合（如 `boost` / `&` / `only`）中丢失且未被后处理捞回 | **Codegen Prompt 与脚本算子组合约束** |
| $G \setminus (M_{-1} \cup M_0 \cup M_6)$ | `retrieval_miss` | 所有观测算子均未触达，且后处理也未捞回 | **P2（两阶段证据驱动检索）与索引关系增强** |

**严格恒等式**（在当前 Loc-Bench 全部样本 $|G| \le K=20$ 下直接成立）：

$$|G| = |\text{success}| + |\text{ranking\_loss}| + |\text{pre\_pool\_loss}| + |\text{composition\_loss}| + |\text{retrieval\_miss}|$$
$$\text{Total Loss} = |\text{ranking\_loss}| + |\text{pre\_pool\_loss}| + |\text{composition\_loss}| + |\text{retrieval\_miss}|$$

* **额外正向诊断指标（独立统计，不混入损失划分）**：
  * `recovered_after_s0` = $M_6 \setminus M_0$（后处理相对 S0 捞回的 Gold，如 `tfl-live-tracker-7`）；
  * `recovered_from_zero` = $M_6 \setminus M_{-1}$（算子完全未触达、纯靠 Backfill / Expansion 捞回的 Gold）。
* **大 Gold 预算扩展（$|G| > K$ 未来通用性）**：若未来 benchmark 单题 $|G| > K$，额外将 `ranking_loss` 拆为 `achievable_ranking_loss`（上限 $\min(|M_6|, K) - |M_5|$）与不可避免的 `budget_loss`（$\max(0, |M_6| - K)$ 与 $\max(0, |G| - K)$ 的差额），保持每项严格非负。
* **汇总与占比口径**：
  * 同时报告**微平均（全局 Gold 计数及占总损失比例）**与**宏平均（仅对 `Total Loss > 0` 的样本求平均占比，总损失为 0 的样本不参与分母，避免 0/0）**；
  * 同时按 P0 固定的 **4 个评估切片**分别输出四类损失分解。

### 4.5 量化决策门槛（60% 规则）

按 File 与 Function（重点看 `Overall` 与 `No Symbol Overlap × Cross Directory` 切片）检查四类损失占比：

| 主导损失（占比 > 60%） | 下一步优先方向 |
|---|---|
| `retrieval_miss` | **优先 P2（两阶段证据驱动 `codegen`）** |
| `composition_loss` | **优先优化 Codegen Prompt / 脚本分支融合契约**（低成本，无需先加第二轮 LLM） |
| `pre_pool_loss` | **优先调整确定性候选池、截断与 `cohere` 护栏**（零 LLM 成本） |
| `ranking_loss` | **优先 P3-A（冻结 S6 池做分层 Rerank 消融）** |
| 无单一类别超过 60% | 按占比最高的两个维度串联推进（例如先修 `composition_loss` / P2 抬池子，再跑 P3-A） |

### 4.6 可选冻结 S6 池导出（衔接 P3-A）

`evaluation/oracle_funnel.py` 支持可选开关 `export_frozen_pool_path: Path | None = None`：当提供路径且本地 `projects_dir` 可用时，顺带把 S6 每个候选的 `candidate_id`、`symbol_id`、`static_rank`、`source`、`file`、`name`、`qualified_name`、`line`、`end_line`、`evidence` 与由 `SnippetReader` 截取的 `snippet` 原子落盘，供 P3-A 直接消费做真正的同池 Rerank 消融。

---

## 5. 模块与文件规划

| 文件 | 职责 | 约束 |
|---|---|---|
| [codesense/search.py](../../../codesense/search.py) | 抽取 `_build_rerank_pool_ids()` 与 `finalize_deterministic_candidates()` → `DeterministicStageBundle`；线上 `search()` 与 `_rerank_snippets()` 复用 | 严格行为等价；`judge=True` 路径不受影响；`test_search.py` 100% 通过 |
| [evaluation/script_replay.py](../../../evaluation/script_replay.py) | `finalize_replay()` 补齐 `S1b` 外层 `effective_candidate_limit` + `S2` + `finalize_deterministic_candidates()`；支持从 report config 透传参数；对未落盘的历史 `judge=True` 显式标 `parity_unsupported_reason` | 消除两套排序逻辑；兼容既有 `test_script_replay.py` |
| `evaluation/oracle_funnel.py` | 9 算子只读观测包装（含 `boost` 双分支与 `cohere` 排位诊断）、S-1～S6 漏斗与四分类非负损失计算、双身份维护、4 固定切片汇总、Parity 校验器、可选冻结 S6 池导出 | 零 LLM 调用；不修改 `codesense/ql/` |
| `scripts/analyze_oracle_funnel.py` | 薄手动入口脚本（顶部常量配置：`REPORT`、`BENCHMARK`、`INDEXES_DIR`、`PROJECTS_DIR`、`ROUTES`、`COHORT_QUERY_IDS`、`OUTPUT`、`FROZEN_POOL_OUTPUT`），执行 S5 Parity 校验 + S-1～S6 漏斗分析并打印四类损失决策表与典型 Case 追踪 | 无 `argparse`，不写业务逻辑 |

---

## 6. 测试与验收清单

### 6.1 单元测试
1. `tests/unit/test_search.py` & `tests/unit/evaluation/test_script_replay.py`：
   * 既有测试零回归（含 `judge=True` 路径）；
   * **S6 合成一致性测试**：通过 Mock `SnippetReranker` 拦截线上 `search(..., rerank=True)` 传入的 `RerankCandidate`，逐字段核对离线 `bundle.rerank_pool_entries`（覆盖 Roll-up、Cluster、Lexical Backfill、关闭扩展、`K=3, margin=5` 小 $K$、空候选、仅 file target 全部 7 种场景）。
2. `tests/unit/evaluation/test_oracle_funnel.py`：
   * 9 算子观测覆盖单次 `top()`、多次 `top()`、无 `top()` 及 `boost(primary, aux)` 丢弃 `aux` 命中的 `Composition Loss` 合成用例（模拟 `modin-3404`）；
   * 后处理新增召回用例（模拟 `tfl-live-tracker-7`：`S0=0/2, S5=1/2, S6=1/2`）：验证 4 类损失全部 `>= 0`、`recovered_after_s0 == 1`、且总和严格等于 `|G|`；
   * 多符号同限定名用例（模拟 `Grid.face_lon` getter/setter 两行）：验证 `candidate_count == 2`（按 `symbol_id` 不合并）而函数评分去重与 `_score()` 一致；
   * $|G| > K$ 预算溢出与 `Total Loss == 0` 边界用例。

### 6.2 真实数据验收门槛
* `ruff check .`、`ruff format --check .` 与全部相关 `pytest` 绿灯；
* 对 Loc-Bench 44 题（及共同 42 题交集）运行 `scripts/analyze_oracle_funnel.py`：
  1. **P1-A 硬校验通过**：`codegen` 44 题 + `ultra-codegen` 44 题（共 88 条）离线回放 S5 与原报告逐题 **100% 一致**；
  2. **P1-B 诊断报告落盘**：产出 `outputs/locbench/oracle-funnel-qwen37-1211.json`，完整给出：
     * S-1～S6 各阶段与 4 个固定切片的 `Coverage`、`Oracle@20`、`Gold Lost/Added`、`recovered_after_s0`；
     * File 与 Function 各自的四分类损失（`Retrieval Miss`、`Composition Loss`、`Pre-Pool Loss`、`Ranking Loss`）计数与微/宏平均占比；
     * `modin-3404`、`tfl-live-tracker-7`、`nautobot-6837`、`zulip-31168`、`UXARRAY-1117`、`MONAI-8123` 等典型 Case 的算子级与阶段级定位结论；
     * 依据 60% 门槛给出明确的下一阶段决策（先 P2、先 Prompt/组合优化、先截断护栏，还是先 P3-A）。
