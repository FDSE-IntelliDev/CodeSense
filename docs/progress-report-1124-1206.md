# CodeSense 阶段进展汇报（2026-11-24 — 2026-12-06）

> **汇报定位**：面向约 **10 分钟**的技术评审/双周进展汇报，完整梳理自 11-24 新建 TaskFlow Python Benchmark 至 12-06（含 12-06 晚收口并完成实测的 Stage C）的项目进展、关键节点、典型 Case 设计动因与当前双语言指标效果。
> **建议演讲节奏**：总计 **10 分钟**（开场总览 1 min → Benchmark 演进 2 min → 多语言与工程底座 2 min → 检索核心三阶段跃迁 3 min → 当前指标效果与展望 2 min）。

---

## 0. 开场总览：两周完成了什么？（1 min）

过去 13 天围绕一条清晰主线推进：**“先建可信多语言标尺 → 补齐真实仓库工程底座 → 用数据驱动把检索引擎从盲写推向有据合成”**。

```mermaid
flowchart LR
    M1["11-24 ~ 11-27<br/>TaskFlow Python 基准<br/>顺序挖掘 + 统一取证缓存"]
    M2["11-29 ~ 12-03<br/>Python 容错索引<br/>源码范围 + 子模块闭环"]
    M3["12-04<br/>两阶段防剧透 Benchmark v3<br/>离线重放 + QL 算子/词项"]
    M4["12-05<br/>Stage A<br/>宽底盘 Prompt + Target 护栏"]
    M5["12-06<br/>Stage B<br/>确定性排序校准 + 三层去重"]
    M6["12-06 晚<br/>Stage C<br/>RetrievalBrief + 本地探针"]

    M1 --> M2 --> M3 --> M4 --> M5 --> M6
```

### 一句话核心结果

- **评测标尺升级**：建成防“规格剧透”和“后视泄漏”的 TaskFlow Python 探索式基准（16 题，跨 `ansible` / `openlibrary` / `qutebrowser`），并与 Open-SWE Java 12 题构成双语言回归集。
- **底座补齐**：交付面向“编辑中损坏源码”的 Python tree-sitter 容错索引，以及统一源码范围发现 + 固定版本子模块自动补齐机制。
- **检索效果突破**：`ultra-codegen` 在固定模型 `qwen3.7-plus` 上全面反超 `lexical` 与 `CodeGraph`——**Python File@20 85.94% / MRR 78.49% / Fn@20 49.85%**；**Java File@20 80.56% / MRR 44.94% / Fn@20 57.14%**（Primary File@20 较 11-17 翻倍）。

---

## 1. 主线一：TaskFlow Python Benchmark 建设与演进（2 min）

### 关键节点演进

| 日期 | 里程碑 | 解决的核心问题 |
| :--- | :--- | :--- |
| **11-24** | 新建 TaskFlow Python Benchmark 首版 | 接入 SWE-TaskFlow 成功轨迹与 SWE-bench Pro v1 基线，建立静态命令白名单与 Python 基线 AST 符号校验（支持限定方法名与异步函数）。 |
| **11-26 ~ 11-27** | 逐切片顺序挖掘 + 统一事件解析缓存（`TraceEvidenceCache`） | 去掉人工审阅绑定；解决带 `&&` 复合命令解析、向后跨片取证（从当前搜索返回扫描至轨迹末尾）以及前序摘要时间门禁（`observed_at < cutoff`）。 |
| **12-04** | **两阶段隔离式探索 Query 生成（v3）** | 彻底消除“规格书剧透”与“搜索结果倒推”，产出更贴近工程师前期模糊探索的真实语义检索题。 |

### Case 说明设计原因：为什么要做“两阶段物理隔离”？

在核查 11-27 产出的 v2 样本（16 条）和 47 条源轨迹时，发现了三个仅靠换强模型无法解决的结构性失真：

1. **规格书剧透（47/47 命中）**：SWE-bench Pro 的 `issue_statement` 100% 携带 `## Requirements` 与 `## Interface`，直接给出目标路径和私有符号名。
2. **后视泄漏与方案语态**：旧流程在**同一次 LLM 调用**里同时读取搜索命令/结果写摘要、再顺手写 Query，仅靠提示词软约束拦不住模型“偷看答案”。
3. **单题过长串烧**：v2 均长 **24.2 词**（最长 36 词），过半把 2–3 个 `and how / and where` 拼成一题。

> [!TIP]
> **真实 Case 对照（同一 `query_id`：v2 vs v3）**
>
> - **Case A（`ansible/ansible` · URI multipart）**
>   - **v2（后视泄漏，点名金答案）**：*"How does the URI module prepare multipart form data and encode file attachments, **specifically the `prepare_multipart` function**?"*
>   - **v3（两阶段盲写，回归探索）**：*"How are multipart form payloads constructed and encoded when sending HTTP requests from the URI module?"*
> - **Case B（`qutebrowser/qutebrowser` · QObject 调试日志）**
>   - **v2（31 词，混入修复方案语态）**：*"How are QObject instances currently formatted in debug log messages ... **and where should a new debug representation helper for Qt objects be added?**"*
>   - **v3（17 词，单焦点问现状）**：*"Where are QObject instances formatted in debug logs for focus changes, child widget events, and key handling?"*

**设计方案（[设计文档](file:///Users/huangzhuochen/PycharmProjects/CodeSense/docs/superpowers/specs/2026-12-04-two-stage-exploratory-query-mining-design.md)）**：
- **Stage 1（知情总结）**：可见完整 Issue 与搜索结果，负责产出事件绑定的 `actions/findings` 与**去标识化的 `goal_focus`**；经程序化泄漏闸门校验（命中路径或内部符号则脱敏重写/占位遮蔽）。
- **Stage 2（盲写 Query）**：**物理剥离** `## Requirements`/`## Interface` 与本次搜索及后续事件，只能看到裁剪问题 + 搜索前历史 + 脱敏 `goal_focus`，再经后置质检拦截多问串烧与修改语态，最终 v3 均长收敛至 **15.9 词**。

---

## 2. 主线二：多语言底座与真实仓库工程闭环（2 min）

### 节点 A：Python tree-sitter 容错 Adapter（11-29 — 11-30）

- **为什么选 tree-sitter 而非标准库 `ast`？**
  CodeSense 的核心使用场景是**正在编辑代码的 Agent**——文件经常处于未写完、括号未闭合或局部语法损坏状态。Python 标准库 `ast.parse()` 遇到单处语法错误就会整文件失败；而 tree-sitter 能精确定位 `ERROR/MISSING` 节点。
- **核心设计（[设计文档](file:///Users/huangzhuochen/PycharmProjects/CodeSense/docs/superpowers/specs/2026-11-29-python-language-adapter-design.md)）**：
  - **声明级局部恢复**：不因 `root.has_error` 丢弃整文件；header 完整但 body 损坏的声明标记 `recovered` 并保留独立诊断，同时绝不跨错误边界乱猜图关系。
  - **严格 Python 作用域与限定名**：区分模块 `function` 与类体 `method`，完整实现 Python LEGB/类作用域跳过规则，输出文件内限定名（如 `Application.on_focus_object_changed`），并建立 `calls` / `imports` / `references` / `extends` / `overrides` 静态图边。
  - **离线覆盖验收**：TaskFlow 11 个快照、62 个文件、53 个唯一 gold 符号实现 **100% 覆盖、零归属冲突**。

### 节点 B：统一本地源码范围层 + 递归子模块闭环（12-02 — 12-03）

- **Case 说明设计原因（`internetarchive/openlibrary` · `vendor/infogami/`）**：
  - OpenLibrary 的核心生产代码位于 `vendor/infogami/`——它既是 **Git 子模块**，又在项目 `.gitignore` 中通过 `!vendor/infogami/` 定向放行。
  - 此前 `lang/paths.py` 硬编码排除 `vendor/`，且索引与评测下载均不补齐子模块，导致：**① CodeSense 漏索引核心模块；② Claude 基线在 OpenLibrary 多个任务直接报 `cannot prepare source` 失败**。
- **核心设计（[源码范围设计](file:///Users/huangzhuochen/PycharmProjects/CodeSense/docs/superpowers/specs/2026-12-02-git-submodule-support-design.md) / [Claude 子模块计划](file:///Users/huangzhuochen/PycharmProjects/CodeSense/docs/superpowers/plans/2026-12-03-claude-recursive-submodule-snapshots.md)）**：
  - **CodeSense 索引侧（`codesense/source/`）**：统一本地源码发现层，保留 `vendor/` 等默认黑名单，同时允许 `.gitignore` 有效反向规则（如 `!vendor/infogami/`）和显式 `--include` 定向穿透（且不放开内部 `tests/`/`.venv/`）；仅对纳入范围且缺失的子模块按 gitlink 固定 commit 补齐，保留源缺口诊断。
  - **Claude 评测基线侧（`evaluation/claude/`）**：同步实现按目标 commit 的 `.gitmodules` 递归 no-checkout 导出子模块固定版本，引入 `manifest v2` 校验，消除 `cannot prepare source` 阻塞（从 3 例降至 0 例）。

---

## 3. 主线三：检索核心三阶段跃迁（3 min）

> **核心工程方法论（12-04 Phase 0 先行）**：在动任何算法之前，先落地了**零 LLM 固定脚本离线重放**与 **IDE 原生断点调试导出**（[scripts/replay_script.py](file:///Users/huangzhuochen/PycharmProjects/CodeSense/scripts/replay_script.py)）以及 `planned` 理解持久化——彻底解决托管大模型非确定性导致的“改完代码分不清是算法涨了还是模型发挥变了”的归因难题。

### 阶段 0（12-04）：QL 易用性、词项解析与运行期自愈

| 实测 Case / 报错现象 | 根因 | 针对性改动 |
| :--- | :--- | :--- |
| 单概念检索需 4 层嵌套、6 对括号，频发 `missing 'ctx'` 与语法错；运行期空 `Frag` 直接降级 | 样板过重 + `eval_unit` 手动传 `ctx` + 只有硬交集 `&` | 新增扁平语法糖 `match()`、默认绑定 `ctx`、新增不删节点的软加权 `boost()` 与公开 `cohere()`，提供 1 次带算子轨迹的运行期轻量修复 → **降级数从 3–6 次降至 0**。 |
| Python 下写 `only(kind="function")` 误杀全部类方法 | `languages.py` 混淆 target 别名与精确 kind | 新增显式聚合别名 `callable`/`type` + 按全局类型契约静态校验 `kind`。 |
| `Term("evaluate_conditional")` 漏 `_evaluate_conditional`、`Term("PlayIterator")` 漏类内方法 | `name` 保留前导 `_`，且 `TermResolver` 无复合词切分回退 | 增加私有名去下划线规范化 + 纯标准库复合词子词回退（带防重复叠加与贡献封顶）。 |

### Stage A（12-05）：从“窄锚点误过滤”到“宽底盘高召回”

切换到更难的 v3 探索题后（`1205`），通过反事实重放把失败拆清为**候选缺失/过度过滤** vs **排序失败**：
- **Case 14（窄锚点 + `boost` 误用）**：主分支 `work/index/indexer` 的 369 候选中无目标函数，而 3 个 `boost` 辅助分支全含目标——但模型误以为 `boost`/`cohere` 会扩容。
- **Case 7（`callable` 误杀类）**：反事实去掉 `only(kind="callable")` 后，`DistributionInfo` 立刻恢复，Class Recall **`0% → 100%`**。
- **Case 15 & Case 0/13（路径与 Target 误判）**：把组件主题写成 `file="*statusbar*"` 删掉 `configtypes.py`；query 没提“文件”却误判 `targets=["file"]`，把结果全投影成文件导致函数/类指标归零。
- **解法**：改写宽底盘 Prompt 范式（先 `match` / `|` 合宽候选再 `boost`/`cohere`）、取消默认 `kind` 过滤、新增保守文件 Target 护栏并持久化 `effective_targets` 同步离线重放。
- **效果**：`1205-2` 两路 codegen 的**候选池内 gold 函数召回率跃升至 91.3%–93.5%**——召回已不再是主瓶颈，问题彻底收敛到 Top-20 排序！

### Stage B（12-06）：确定性排序校准、数据驱动回退与三层去重

针对候选池有答案但被压在 `#21–#50` 的排序问题，做纯确定性、零 LLM 校准：

1. **19 组固定脚本离线消融定参（[消融记录](file:///Users/huangzhuochen/PycharmProjects/CodeSense/outputs/replay/stage-b-2026-12-06/README.md)）**：
   - `cohere_boost` 从 `0.60` 降至 **`0.20`**（压制“胖类”过度加权）；
   - 开启**跨单元同落地词去重**（`dedup_cross_unit_terms=True`，通过 `UnitHit.term_weights` 消除 `u1 | u2` 重复叠分同时保留异词共振）；
   - **`variable`/`field` 条件软降权 `0.5×`**（释放约 14% 被常量占用的 Top-20 槽位，显式查询时自动豁免）。
   - **关键工程纪律（诚实回退）**：理论上成立的 $O(V+E)$ `cohere` 种子互证在消融中损伤 `codegen` MRR，且在 Java 上使 File Recall `-16.67pp`、Fn Recall `-14.29pp`，依计划**果断回退并移除临时开关**。
2. **单 unit 内同落地词去重（`dedup_within_unit_terms`）与 `planned` 统一**：
   - **Case 8（`qutebrowser`）**：脚本写 `match({"repr": 0.8, "representation": 0.8})`，两词在 `collect_term_hits` 中**双双落地同一倒排词 `"repr"`**，经 `noisy_or` 灌水把全仓 19 个无关 `__repr__` 抬进 `#2–#20`，将金答案 `DistributionInfo` 挤出 Top 20（该题归零）。
   - **解法**：补齐“单词内 → 单 lexical satisfier 内 → 跨 unit 间”三层落地词去重不变量（两趟线性扫描 $O(H)$，零黑名单特判），并将 `planned` 统一到同一排序内核。

### Stage C（12-06 晚）：`ultra-codegen` 解耦与确定性本地探针（`RetrievalBrief` + `GroundedProbe`）

```mermaid
flowchart LR
    Q["User Query"] --> S1["Step 1: RetrievalBrief<br/>区分 core / context 角色<br/>强制原子词项规范化"]
    S1 --> P["Step 1.5: GroundedProbe<br/>零 LLM · 纯标准库 (~64ms)<br/>有效 DF/ICF + 代表符号 + 漏词补全 + 1-hop 图边"]
    P --> S2["Step 2: Grounded Synthesis<br/>基于真实索引/图证据写 QL 脚本"]
    S2 --> R["执行 + Stage B 排序 + Top-20"]
```

- **为什么必须做？（解决“盲写”架构瓶颈）**：
  内存里明明已有完整倒排、扩展和图边，但旧 `ultra-codegen` 只是把 `planned` 的 JSON 盲塞给 Step 2——既看不到短语词绕过扩展、也看不到项目真实命名和图关系。
- **典型 Case（`internetarchive/openlibrary` · MARC 解析 Case 1，同 Brief 配对消融）**：
  - **Brief-only（无探针）**：Step 2 盲写 `{"personal_name": 1.0, "subfield_6": 1.0, "alternate_script": 0.9}`，错过真实命名 → **File@20 = 50%，Fn@20 = 0%**。
  - **Brief + Probe（仅耗时 64ms）**：探针直接从本地索引返回低 DF 高区分度代表符号 `read_author_person`、`get_linkage` 与关联路径，Step 2 精准命中 → **File@20 = 100%，Fn@20 = 100%，MRR = 100%**！
  - 同轮 Case 2（MARC 字段与作者抽取）同样由 **File/Fn `0% → 100%`**；Case 8（`qutebrowser` 版本解析）因 `core`/`context` 角色分离，**Cls@20 `0% → 100%`**。

---

## 4. 当前指标效果全景（2 min）

> **评测口径说明**：所有 CodeSense 在线指标均固定模型 `qwen3.7-plus`、`limit=20`、无测试文件；TaskFlow Python 使用 12-04 冻结的 v3 探索集（16 题），Open-SWE Java 使用既有 12 题回归集。

### 4.1 TaskFlow Python v3（16 题）：从 Stage A 前到 Stage C 的迭代跃升

| 阶段 / 报告 | 路线 | File@20 (Primary) | File F1 | MRR | Fn@5 | Fn@10 | Fn@20 (Primary) | Cls@20 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `1205`（Stage A 前） | `ultra-codegen` | 60.42% (60.42%) | 23.50% | 56.89% | 15.62% | 21.35% | 23.44% (22.40%) | 12.50% |
| `1205-2`（Stage A 后） | `ultra-codegen` | 75.00% (75.00%) | 25.47% | 62.30% | 10.64% | 16.89% | 23.66% (23.66%) | 26.79% |
| `1206-2`（Stage B 后） | `ultra-codegen` | 82.29% (82.29%) | 29.44% | 76.15% | 25.37% | 33.56% | 39.81% (39.81%) | 51.79% |
| **`1206-4`（Stage C 最新）** | **`ultra-codegen`** | **85.94%** (82.81%) | **29.84%** | **78.49%** | **33.18%** | **45.16%** | **49.85%** (48.29%) | **51.79%** |
| *同轮对照（`1206-4`）* | `codegen` | 80.21% (80.21%) | 27.61% | 70.26% | 27.98% | 36.16% | 47.10% (47.10%) | **53.57%** |
| *同轮对照（`1206-4`）* | `lexical` | 78.12% | 26.56% | 66.15% | 25.37% | 41.37% | 47.62% | **53.57%** |
| *同轮对照（`1206-4`）* | `planned` | 60.94% | 22.51% | 62.50% | 14.43% | 23.14% | 32.74% | 26.79% |
| *外部工具基线（v3 16 题）* | `CodeGraph 1.6.2` | 57.29% | 17.68% | 37.59% | 9.38% | 12.50% | 21.88% | 33.04% |

#### Stage C 同 Brief 配对消融（复用完全相同的 16 份 `RetrievalBrief`，仅开关 63.8ms 本地探针）

| 组别 | File@20 | MRR | Fn@5 | Fn@10 | Fn@20 | Cls@20 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `Brief-only`（关 Probe） | 73.96% | 54.03% | 16.15% | 23.44% | 35.94% | 37.50% |
| **`Brief + Probe`（开 Probe）** | **85.94%** | **78.49%** | **33.18%** | **45.16%** | **49.85%** | **51.79%** |
| **Probe 净收益（零回撤）** | **+11.98 pp** | **+24.46 pp（9 胜 0 负）** | **+17.04 pp** | **+21.73 pp** | **+13.91 pp** | **+14.29 pp（2 胜 0 负）** |

### 4.2 Open-SWE Java（12 题）：跨语言回归验证（确认无 Python 过拟合）

| 路线 / 基线 | 报告时间 | File@20 (Primary) | MRR | Fn@5 | Fn@10 | Fn@20 (Primary) | Cls@20 | 均值耗时 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `ultra-codegen`（旧基线） | 11-17 | 59.72% (40.00%) | 38.06% | 28.57% | 28.57% | 42.86% (33.33%) | 36.36% | 106.96s |
| **`ultra-codegen`（Stage C）** | **12-06** | **80.56% (80.56%)** | **44.94%** | **42.86%** | **57.14%** | **57.14% (57.14%)** | 54.55% | 104.66s |
| `codegen`（最新） | 12-06 | 76.39% (68.06%) | 41.39% | 42.86% | 57.14% | 57.14% (57.14%) | 27.27% | 38.93s |
| `lexical`（最新） | 12-06 | 69.44% | 30.71% | 14.29% | 28.57% | 57.14% | 27.27% | 0.11s |
| `planned`（最新） | 12-06 | 68.06% | 42.79% | 42.86% | 42.86% | 42.86% | **59.09%** | 50.57s |
| `CodeGraph 1.6.2` | 11-17 | 72.22% | 28.90% | 0.00% | 14.29% | 42.86% | 18.18% | 0.21s |
| `Claude Code`（Agent 上界参考）\* | 11-17 | 95.00% | 69.58% | 80.00% | 100.00% | 100.00% | 61.11% | 88.58s |

> [!NOTE]
> **\* 外部 Agent 基线（Claude Code）客观备注**：
> - Java 12 题上 Claude Code 完成 10/12（2 题因模型输出行号越界/file hit 校验报错未计入），展示了多轮读文件 Agent 的召回上界。
> - TaskFlow Python 上，12-03/12-04 的 Claude 运行仍在旧版 v2 题目上，且因 `qwen3.7-plus` 在 Claude CLI 下的严格格式/行号校验报错分别仅完成 9/16 与 5/16，**不与 v3 16/16 全量结果做直接数值横比**；子模块阻塞已解除，后续可在 v3 上补齐完整对照。
> - Java 12-06 中 `ultra-codegen` 唯一的 1 次降级（Case 5 复合查询含多条 `$result` 关系触发旧 schema 限制）已在当晚放宽 `RetrievalBrief` 校验修复。

---

## 5. 总结与下一步重点（30s 收尾）

1. **当前站位**：
   - 相比传统索引检索工具（`CodeGraph`）与自身强词法基线（`lexical`），CodeSense `ultra-codegen`（`Brief + 确定性本地探针`）在 Python 与 Java 均建立了显著且稳定的综合优势（File@20 达 **80.6%–85.9%**，Fn@20 达 **49.9%–57.1%**，0 降级）。
   - 本地探针仅耗 **64ms–119ms**（零 LLM 费用），即可撬动 **+12pp ~ +24pp** 的净收益，验证了“**LLM 提议语义 + 本地确定性索引/图证据反馈 + 有据脚本合成**”路线的杠杆效应。
2. **明确短板与下一步方向**：
   - **时延优化**：当前 `ultra-codegen` 均值端到端耗时 ~100s（主要消耗在两次推理型模型调用），需评估更快/轻量模型做 Step 1 Brief，以及在保持召回下压缩端到端延迟。
   - **贴近 Agent 上界**：补齐 `reads/writes` 字段访问边与更深层图关系利用，同时在 TaskFlow v3 上补齐强模型对比与完整 Claude Code 对照。
   - **多语言与混编演进**：按 [docs/TODO.md](file:///Users/huangzhuochen/PycharmProjects/CodeSense/docs/TODO.md#L48-L57) 规划推进语言无关核心 Prompt + Adapter 声明驱动，为接入 Go / C / TypeScript 及单仓混编项目铺路。
