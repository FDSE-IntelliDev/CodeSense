# 扩展候选池（宿主类汇聚 + 主文件聚簇）与可选 Snippet Rerank 设计

> 日期：2026-12-08（合并并演进自原 `2026-12-07-owner-class-rollup-exploration.md` 离线探索记录）  
> 状态：已实现核心代码与单测（`limit`/`pool_margin` 解耦、`codesense/ql/expansion.py` 宿主类 Roll-up + 主文件聚簇 + 受保护静态重排、`codesense/llm/rerank.py` 可选 `--rerank` / `RERANK=False`）；待在线对照评测。  
> 关联文档：[project() 反向依赖衰减与 Hub 扇出阻尼设计](2026-12-07-project-backward-hub-damping-design.md)、[Stage C 检索简报与本地探针设计](2026-12-06-ultra-codegen-brief-and-grounded-probe-design.md)、[统一 Token 消耗统计设计](2026-12-08-unified-token-usage-accounting-design.md)

---

## 1. 探索背景与实证诊断

### 1.1 现役排序与重排现状核查

在启动新设计前，先明确当前系统的两项事实：

1. **现役无代码片段重排器**：线上唯一生效的排序是 `codesense/search.py::_rank()` 的确定性 Stage B 评分公式（三层落地词去重 + `boost` + `cohere(0.20)` + `variable/field 0.5×` + `project()` 反向 Hub 阻尼），全程不读函数体源码。
2. **既有 LLM `intent` / `OpenAICompatibleJudge` 默认关闭且不是重排器**：`search(..., judge=False)` 默认关闭（`scripts/evaluation.py` 未开启）；且 `intent()` 仅把 `name/file/container/signature/doc[:200]/evidence` 送给 LLM 做 `yes/no/unsure` 二值过滤（直接丢弃节点、**不改写 `rank_score` 排序**），无法解决“核心函数排在 `#8–#30`、噪声排在 `#1–#5`”的排序问题。
3. **`topK`（`limit`）与内部候选池当前耦合写死在 20**：
   - CLI（`codesense/cli.py:330`）已有 `-n/--limit`（默认 20），评估脚本（`scripts/evaluation.py:38`）已有 `SEARCH_LIMIT = 20`；
   - 但 `codesense/llm/codegen.py:31` 硬编码 `CODEGEN_CANDIDATE_LIMIT = 20`，`codesense/search.py:484` 禁止 `limit > 20`，且 `search.py:1403` 在 `_codegen` 返回前就直接 `top(answer, 20)` 截断——导致后续汇聚、聚簇或重排阶段**没有候选余量**，也无法在 CLI/评估端自由调整 `limit > 20`。

### 1.2 实测差距根因：槽位密度与宿主类缺位

在 TaskFlow Python v3（16 题，所有类型合计上限 20 条）上对照 Claude Code 与 CodeSense：

| 系统 | 均值返回数（上限 20） | 均值覆盖不同文件数 | 类（`class`）占比 |
| :--- | :---: | :---: | :---: |
| **Claude Code** (`qwen3.7`) | 16.8 条 | **5.6 个文件** | **21.3%**（57 / 268） |
| **CodeSense `ultra-codegen`** (`qwen3.7`) | 20.0 条 | 9.6 个文件 | 10.9%（35 / 320） |
| **CodeSense `ultra-codegen`** (`qwen4 1207`) | 20.0 条 | 7.7 个文件 | 10.3%（33 / 320） |

差距并非返回数量口径不同，而是两类结构性现象：
1. **类（`class / type`）汇聚盲区**：大量业务类的类名短且泛化（如 `ModeManager`、`TabEventFilter`、`TextBase`），语义分散在其内部多个方法上。现役 `Evidence.score_channels()` 对同 unit 投影只取 `max`，`cohere` 又绝不新增节点，导致宿主类本体长期跌出 Top-20。
2. **候选文件过于分散**：CodeSense 把 20 个槽位铺散到 8–10 个文件，外围单点文件挤占了主文件内协同函数与宿主类的位置，拉低 `File F1`（29.8% vs 50.9%）与 `MRR`（78.5% vs 100%）。

### 1.3 原实验二（Owner Class Roll-up）离线探索归档结论

#### 现役类召回与过滤能力盘点

| 能力维度 | 现役算子 / 入口 | 当前盲区 |
| :--- | :--- | :--- |
| **词项召回** | `match(...)`、`eval_unit(...)` | 泛化短类名（`ModeManager`、`TextBase`、`List`）自身缺词法信号，语义落在成员方法上 |
| **图关系召回** | `project(..., edge="contains", direction="backward")` | 探索题极少手写；且同 unit 多成员投影只取 `max`，无法体现“命中 5 个方法 > 命中 1 个方法” |
| **图邻域 / 凝聚** | `reach`、`hop`、`cohere` | `cohere` 不新增节点，类本体未进候选池时无法救回 |
| **类型过滤** | `only(kind="class" \| "type")`、`_enforce_target` | 只减不增，无法补回缺失类候选 |

#### 典型 Case 候选池实证（`Py-q4`，应用实验一 `project()` Hub 阻尼后）

- **Case 4（`qutebrowser` · QObject 调试日志与事件处理，`codegen` `Cls@20 = 0.0%`）**：
  - `ModeManager` 本体不在候选池内，但 Top-40 有 **2 个成员**（全池 **10 个成员**）；
  - `TabEventFilter` 本体排 `#221`，但 Top-20 内直接命中 **3 个成员**（全池 **8 个成员**）；
  - `Application` 本体排 `#594`，Top-40 有 **2 个成员**（全池 **3 个成员**）。
- **Case 16（`qutebrowser` · 状态栏组件校验与渲染，`codegen` `Cls@20 = 0.0%`）**：
  - `TextBase` 本体排 `#50`，Top-40 内命中 **6 个成员**（`paintEvent`、`setText`、`_update_elided_text` 等）；
  - 注：`List`/`String` 的校验逻辑在基类 `ConfigType._validate_valid_values` 中，成员汇聚天然不覆盖此类继承声明。

#### 原型正负双面实测

| 报告 | 路由 | 仅实验一 `Cls@20` / `Cls F1` | 叠加无保护 Roll-up 原型后 | 暴露的副作用 |
| :--- | :--- | :---: | :---: | :--- |
| **`Py-q4`** | `codegen` | `56.25%` / `40.83%` | **`63.99%`** / **`48.57%`**（`min=2`） | `Fn@10`/`Fn@20` 无损 |
| **`Py-q4`** | `ultra-codegen` | `58.04%` / `43.75%` | **`70.54%`** / **`45.24%`**（`min=3`） | `Cls@20 +12.50pp`，`Fn@20` 稳在 `65.33%` |
| **`Jv-q4`** | `codegen` / `ultra-codegen` | `68.18%` / `63.64%` | **`81.82%`** / **`81.82%`** | `MRR` 同步升 `+6~9pp` |
| **`Py-q3.7`** | `ultra-codegen` | `51.79%` / `36.70%` | `51.79%` / **`30.90%`** | **副作用 1**：无上限硬插导致 `Cls F1 -5.80pp`、`File@20 -3.12pp` |
| **`Jv-q3.7`** | `codegen` | `36.36%` | `+18~27pp` | **副作用 2**：大工具类顶掉首排导致 `MRR -3.41 ~ -4.86pp` |

**核心结论**：宿主类汇聚与主文件聚簇的**召回信号高度成立**，但绝不能无上限、无排位保护地直接硬塞进 Top-20；必须拆分为 **“扩展候选池（`topK + margin`）+ 受保护静态重排（默认） / 可选 LLM Snippet Rerank（`--rerank` 开启）”** 两层解耦架构。

---

## 2. 总体架构与流水线参数契约

```mermaid
flowchart TD
    A["QL 脚本执行结果 Frag"] --> B["基础候选截取<br/>Base Pool = Top-(K + pool_margin)<br/>默认 K=20, pool_margin=15 → 35"]
    B --> C["Stage 1 · 零 LLM 结构扩展池（默认开启，可独立开关消融）<br/>① Owner Class Roll-up 宿主类（限配额 + 大类归一化）<br/>② 主文件聚簇协同成员（contains / calls 限量补入）"]
    C --> D{"rerank 是否开启?<br/>(CLI --rerank / 评估 RERANK=False)"}
    D -- "False（默认，零额外 LLM 成本）" --> E["Stage 2A · 受保护静态算分重排<br/>槽位配额 + 排名上限保护（不抢占 #1）→ 截 Top-K"]
    D -- "True（可选对比实验模式）" --> F["Stage 2B · 轻量静态预筛收口至 Top-(K + pool_margin)<br/>读取候选源码前 15–20 行片段<br/>单次 LLM Listwise Snippet Rerank（保留静态 rank 兜底）→ Top-K"]
```

### 2.1 解耦 `limit`（`topK`）与内部候选池预算

严格遵循“参数走流水线：命令行 → 构造函数注入，不写死常量”原则；同时**不再新增多余的 `rerank_max_candidates` 参数**，Rerank 输入候选上限直接统一复用 `pool_limit = limit + pool_margin`，保持单一事实来源。所有评估脚本顶部参数均附清晰注释标明其控制的流水线阶段，方便后续 review 与对比实验：

| 参数 | CLI 标志 | 评估脚本顶部参数（须带流程注释） | 默认值 | 控制的流水线阶段 |
| :--- | :--- | :--- | :---: | :--- |
| `limit` (`topK`) | `-n / --limit` | `SEARCH_LIMIT = 20  # 最终返回给用户/参与评分的 Top-K 上限（不再锁死 20）` | `20` | 最终输出截断与评分窗口 |
| `pool_margin` | `--pool-margin` | `CANDIDATE_POOL_MARGIN = 15  # 扩展池相对 Top-K 的余量；脚本收口与 Rerank 输入上限统一为 limit + pool_margin` | `15` | `_codegen` 提前截断、Stage 1 扩展池基础窗口与 Stage 2B Rerank 输入上限 |
| `enable_candidate_expansion` | `--no-candidate-expansion` | `ENABLE_CANDIDATE_EXPANSION = True  # Stage 1 零 LLM 结构扩展开关（宿主类 Roll-up + 主文件聚簇）` | `True` | Stage 1 候选扩展池 |
| `rerank` | `--rerank` | `RERANK = False  # Stage 2B 可选 LLM 代码片段重排开关；默认关闭走 Stage 2A 静态重排` | **`False`** | Stage 2A（静态）vs Stage 2B（LLM Snippet Rerank）路由切换 |

### 2.2 架构决策：为何将 Roll-up / 文件聚簇放在流程末尾，而非做成给 LLM 写脚本调用的公开算子？

经过对照 Stage A/B/C 与实验二的历史实测，**明确选择将 Owner Class Roll-up 与主文件聚簇实现为流程末尾的统一后置步骤，暂不暴露进 `OPERATOR_SPEC` 给 LLM 写脚本调用**，理由有四：

1. **依赖运行期后验分布，而非写脚本前的先验猜测**：LLM 在写脚本时并不知道执行后 `TabEventFilter` 会命中 8 个方法、`TextBase` 会命中 6 个方法或 `marc/parse.py` 会有多个高分成员——这些只能在脚本执行完、得到真实打分分布后才能观测。
2. **避免稀释脚本 Prompt 注意力与引入误用风险**：现役已有 `project(..., edge="contains", direction="backward")`，但模型在探索题几乎从不主动写它；相反，早期将 `boost`/`cohere` 暴露给模型时曾引发大面积误解（8/16 题误以为 `cohere` 能新增节点）。减少脚本算子暴露面可稳定生成质量。
3. **四条路线统一受益且与硬 `target` 天然兼容**：放在 `codesense/search.py` 公共流水线末尾，不仅 `codegen`/`ultra-codegen` 受益，`planned`/`lexical` 也可复用同一确定性扩展模块，且可由引擎确定性检查 `effective_target`（例如 `target=("function",)` 时自动跳过类 Roll-up），杜绝脚本自相矛盾。
4. **演进式最小暴露**：底层函数（`expand_owner_classes` / `expand_focus_files`）仍以纯标准库独立函数落在 `codesense/ql/expansion.py`，仅先由 `search.py` 调用；若未来出现专门要求显式组合宿主类汇聚的高难图基准，再零成本开放为脚本算子即可。

**`codegen` 提示词同步改造**：
- 将 `codesense/llm/codegen.py` 中硬编码的 `top(20)` 替换为动态注入的 `candidate_limit`（即 `pool_limit = limit + pool_margin`），避免模型在脚本最后一行提前切死在 20 条而丢掉 `#21–#35` 的优质候选。
- `_enforce_target` 与硬 `target` 契约保持不变：当用户显式要求 `target=("function",)` 时，宿主类 Roll-up 自动跳过（绝不违反硬目标类型）。

---

## 3. Stage 1：零 LLM 扩展候选池设计（Owner Class Roll-up + 主文件聚簇）

输入：经 `_enforce_target` 后、尚未截断到 `limit` 的完整 `Frag`（或其 `Top-(K + pool_margin)` 基础候选集 `base_pool`）。  
复杂度目标：严格 $O(|V_{\text{pool}}| + |E_{\text{local}}|)$，毫秒级完成，零 LLM 调用。

### 3.1 子模块 A：大类归一化 Owner Class Roll-up（解决实验二暴露的 God Class 副作用）

针对实验二遗留的 4 个开放问题给出确定性设计：

1. **触发条件**：仅当最终目标允许类型声明（`effective_target` 为空，或与 `{"class", "interface", "enum", "record", "type"}` 有交集）时执行。
2. **成员归组**：扫描基础候选池前 `rollup_window = min(len(base_pool), limit + pool_margin)` 个元素，通过反向 `contains` 边找到其直接宿主类型 `C`（`C.kind in TYPE_KINDS`）。
3. **大类惩罚（解决 God Class 占优）**：
   - 不只看命中成员绝对数 $m$，同时查询宿主类 `C` 的总声明成员数 $M_C = \max(1, |\text{out\_contains}(C)|)$（单次邻接表长度 $O(1)$）；
   - 汇聚得分采用**成员 Top-3 均值 × 覆盖率次线性增益 × 大类阻尼**：
     $$S_{\text{rollup}}(C) = \text{mean}(\text{top}_3(\{s_i\}_{i \in \text{hits}(C)})) \cdot \min\left(1.0,\ \frac{\ln(1 + m)}{\ln(1 + 4)}\right) \cdot \left(\frac{1}{1 + \max(0,\ M_C - 12) / 24}\right)^{0.5}$$
   - 只有当 $m \ge \text{min\_members}$（默认 `2`）时，`C` 才进入 Roll-up 候选集；若 `C` 已在 `base_pool` 中，则仅补充一条独立的 `rollup` 证据通道（不重复插入）。
4. **严格配额**：单题最多向扩展池补充 **`max_rollup_classes = 5`** 个新增宿主类（按 $S_{\text{rollup}}(C)$ 降序取前 5），且记录 provenance 证据（如 `rollup: 3 members (paintEvent, setText, _update_elided_text)`）。

### 3.2 子模块 B：主文件聚簇成员扩展（提升单文件协同符号召回与文件聚簇度）

1. **主文件锚点识别**：对 `base_pool` 中排名前 `limit` 的候选按文件聚合，选出**满足“命中数 $\ge 2$ 且文件最高分 $\ge 0.7 \times S_{\max}$”的高置信主文件**（至多 `max_focus_files = 3` 个文件）。
2. **协同成员补全**：
   - 对每个主文件，仅收集与主文件内已命中符号存在 **1-hop `calls` / `references` 边**（或同属一个已命中宿主类 via `contains`）的同文件未入选声明（`callable` / `type`）；
   - 给予保守继承分 $S_{\text{cluster}}(u) = 0.72 \times \max_{v \in \text{linked\_seeds}(u)} S(v)$，按分降序限量补入最多 **`max_cluster_additions = 6`** 个同文件协同符号。
3. **扩展池合并**：
   - `expanded_pool = base_pool[:limit + pool_margin] ∪ rollup_classes (≤5) ∪ cluster_members (≤6)`，总量严格有界（默认 $\le 46$，裁剪/保序后送入 Stage 2）。

---

## 4. Stage 2 策略选择：静态算分重排（默认） vs LLM Snippet Rerank（`--rerank`）

### 4.1 关键架构取舍：开启 `--rerank` 时，还要不要做静态算分重排？

> **明确结论：需要“轻量静态预收口”，但不需要再叠加“静态最终重排权重覆盖 LLM 排序”。**

对比两种方案：

| 方案 | 做法 | 优缺点与裁决 |
| :--- | :--- | :--- |
| **纯 LLM 直接吃未筛大池** | 不做静态排序，直接把上百候选送 LLM | 不可行：Token 爆炸、长尾噪声干扰判断、超时风险高。 |
| **静态终排后把静态分强耦合进 LLM 结果** | 静态截完后又强行按 `0.5×静态 + 0.5×LLM` 混排 | 弊端明显：Case 12/Case 2 证明词法静态分本身有偏置（外围同名文件静态分极高），强混会把 LLM 读代码体认出的真正核心重新压下去。 |
| **推荐：轻量静态预收口 → 单次 LLM Snippet Rerank（静态排位作先验与兜底）** | ① 用 Stage B 静态分 + Stage 1 扩展池配额收口为固定大小的高召回候选集 **`Top-(K + 15)`（默认 35 条）**；② 一次性将这 35 条的源码片段 + 静态先验序号/结构来源交给 LLM 做 Listwise 重排并输出最终 `<= K` 条；③ 静态排位仅作同分 tie-breaker、审计基线（`pre_rerank`）与 LLM 失败时的零损降级回退。 | **推荐采纳**：分工最干净——**静态索引 + 图结构负责高召回粗排，LLM 读片段负责精准重排与去噪**。 |

### 4.2 Stage 2A：默认模式（`rerank=False`）——受保护静态算分重排

当关闭 `--rerank` 时，为杜绝实验二观察到的 `MRR` 回撤与 `Cls F1` 稀释，采用**受排位与配额保护的静态收口**：

1. **首排不可抢占保护（保护 `MRR`）**：
   - 仅由 Stage 1 新增引入（原 `base_pool` 未进前 `limit`）的 Roll-up 宿主类与主文件聚簇成员，在静态重排中**禁止进入 `#1–#3` 位置**（最高排在 `#4` 之后，且分值封顶不超过 `score(#3) - 1e-4`），确保绝不顶掉原本已经高置信命中的首排核心答案。
2. **新增名额硬上限（保护函数与文件槽位）**：
   - 在最终输出的 `Top-K` 中，来自 Roll-up 的**纯新增宿主类**最多占 **`min(3, K // 6)`** 个槽位（`K=20` 时最多 3 个）；来自主文件聚簇的**纯新增成员**最多占 **`min(3, K // 6)`** 个槽位；其余 `>= K - 6` 个槽位严格保留给原 `base_pool` 高分命中。
3. **文件离散度轻度收敛（可选消融开关）**：
   - 对尾部 `#(K-4) ~ #K` 槽位，若存在“仅单点命中且分数低于最高分 45% 的孤立外围文件”与“主文件聚簇成员”竞争，优先保留主文件内协同成员。

### 4.3 Stage 2B：开启模式（`rerank=True`）——轻量 LLM Snippet Rerank

1. **输入构造（严格预算控制，单次请求 ~4K–6K tokens，不到 Claude 371K 的 1.5%）**：
   - 取扩展池前 `pool_limit = limit + pool_margin`（默认 `20 + 15 = 35`）个候选（直接复用扩展池上限，不再维护独立的 `rerank_max_candidates`）；
   - 通过只读源码切片器按 `(file, line, end_line)` 读取每个候选的**签名 + docstring + 前 15 行代码体**（每条硬截断 `<= 600` 字符，超长自动省略尾部）；
   - 同时附带 1 行轻量结构元数据：`[id=i | static_rank=#r | kind | file:line | source=base/rollup/cluster | evidence]`。
2. **单次 Strict JSON Schema 调用（1 轮 LLM，复用 `UsageTracker` 记 stage `"rerank"`）**：
   - 要求模型基于**真实代码片段**而非仅凭名字判断相关性，返回有序列表：
     ```json
     {
       "selected": [
         {"id": 7, "relevance": "high", "reason": "Parses QtWebEngine/Chromium strings from ELF .rodata"},
         {"id": 12, "relevance": "medium", "reason": "Dataclass storing extracted version pair"}
       ]
     }
     ```
   - **允许去噪（不必强凑满 K 条）**：明确允许模型剔除阅读代码后确认完全无关的外围噪声（但设置最小保底：若模型过滤过猛导致返回 `< min(5, K)` 条，或有效 id 全部非法，则用原静态排序去重补齐或完整回退 `pre_rerank`）。
3. **可观测与对比审计**：
   - 报告持久化 `rerank` 审计块（`enabled`、`status`、`elapsed`、`input_candidates`、`output_count`、`dropped_count`、`token_usage`）以及 `pre_rerank` 指标快照（复用现有 `primary` 对比思路），方便在 Viewer 里直接一眼看到开启 `--rerank` 前后的逐题净收益与额外 Token 成本。

---

## 5. 改动范围与分步验收计划（待授权实施）

| 阶段 | 改动落点 | 验收目标 |
| :--- | :--- | :--- |
| **Phase 1：解耦 `limit` 与 `pool_margin`** | `codesense/cli.py`、`codesense/search.py`、`codesense/llm/codegen.py`、`scripts/evaluation.py` | 支持任意 `limit`（不锁死 20），`pool_limit = limit + pool_margin` 端到端透传；默认 `pool_margin=0, expansion=False, rerank=False` 时与旧基线零漂移。 |
| **Phase 2：Stage 1 + Stage 2A（零 LLM 离线消融）** | 新增 `codesense/ql/expansion.py`（纯标准库，遵循 `test_ql_isolation.py`）+ `evaluation/script_replay.py` 适配 | 在冻结的 Python (`qwen3.7` / `qwen4`) 与 Java (`qwen3.7` / `qwen4`) 4 份报告上做零 LLM 离线消融，验证 `Cls@20` 显著提升且 `MRR` / `Cls F1` / `File@20` 零显著回撤（红线 `< 1.0pp`）。 |
| **Phase 3：Stage 2B（`--rerank` 可选 Snippet Rerank）** | 新增 `codesense/llm/rerank.py` + `codesense/source/snippets.py` + `codesense/search.py` + `scripts/evaluation.py`（`RERANK = False`） | 固定同一组 Stage C 扩展池，跑 `RERANK=False` vs `RERANK=True` 配对对照，联合汇报 `MRR / File F1 / Fn@20 / Cls@20` 净增益与额外折算 Token 成本（目标 `< 6K tokens/题`）。 |
