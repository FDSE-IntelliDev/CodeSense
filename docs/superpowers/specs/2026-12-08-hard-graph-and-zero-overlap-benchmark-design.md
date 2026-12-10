# 面向图结构、零词面重叠与大规模代码库的高难度 Benchmark 构建方案

> 日期：2026-12-08  
> 状态：方案规划文档，待用户审核确认后分批构建。  
> 关联文档：[两阶段隔离式模糊语义 Query 生成设计](2026-12-04-two-stage-exploratory-query-mining-design.md)、[Claude 基线源码范围对称性设计](2026-12-08-claude-source-scope-symmetry-design.md)

---

## 1. 为什么必须扩充现有 Benchmark？

通过对 TaskFlow Python v3（16 题）上 Claude Code 与 CodeSense 的逐题 Trace 审计，发现现有基准存在明显的**题型分布偏差**：

1. **显式目录/文件名锚点过多**：大多数 query 包含强词面定位词（如 `URI` → `*uri*.py`、`MARC` → `catalog/marc/`、`ELF` → `misc/elf.py`、`statusbar` → `mainwindow/statusbar/`、`affiliate` → `affiliate_server.py`、`Solr` → `solr/`），使纯文本 `Glob` + `Grep` 1–2 步就能锁死 2–3 个文件，随后靠整文件 `Read` 暴力通关。
2. **答案高度局部化**：单题 gold 多数集中在 1–3 个相邻文件内，几乎没有考验**跨模块全量影响面、多层继承/多态实现、或大规模仓库 `Grep` 噪声爆炸**的查询场景。
3. **未能充分检验 CodeSense 的核心壁垒**：CodeSense 的核心优势在于 **静态符号图（`calls` / `references` / `imports` / `extends` / `implements` / `overrides`）+ 全局 ICF 统计 + 低成本确定性探针**；基准集需要覆盖“纯 `Grep + Read` 失效或成本爆炸，而结构化图索引能精准定位”的真实软件工程难题，才能在论文中形成全面、公正、无偏的能力画像。

---

## 2. 四维度高难度 Benchmark 分类体系

新基准划分为 **4 个互补子集**（每个子集均保留严格的 `base_commit` 锁定、生产源码存在性校验与可复现 JSONL 契约）：

| 子集编号 | 名称 | 核心考察能力 | Gold 构造方式 | 预期拉开差距的机制 |
| :---: | :--- | :--- | :--- | :--- |
| **Tier 1** | **零词面重叠对抗探索集**（Zero-Lexical-Overlap） | 领域概念 → 项目私密命名鸿沟、语义扩展、路径/函数体与探针接地 | 基于现有 TaskFlow / Open-SWE 真实轨迹，经硬性词面零重叠闸门改写与人工抽检 | 消除 `Glob("*elf*")` / `Grep("statusbar")` 捷径 |
| **Tier 2** | **跨模块图结构依赖集**（Graph-Structural Queries） | 全量调用方/消费者定位、多层继承与多态覆写、跨模块引用汇聚 | **由静态 AST/图解析器自动精确标注（100% 确定性 Gold，零人工成本）** | `Grep` 易被同名符号/大扇出截断，图 `project()` 完备召回 |
| **Tier 3** | **跨目录多跳流水线集**（Multi-Directory Pipeline） | 跨越 $\ge 4$ 个独立子目录的端到端配置 → 调度 → 执行/存储链路 | 从 SWE-bench Pro / Multi-SWE-bench / Open-SWE 筛选多目录补丁轨迹 | 单文件读盘难以一次性拉全跨子系统协作链 |
| **Tier 4** | **超大规模代码库压力集**（Repo-Scale Stress） | 万级符号 / 千级文件规模下的全局抗噪排序与低成本召回 | 接入 `django`、`pytorch`、`netty`、`spring-framework` 等超大型开源仓库 | 高频概念 `Grep` 返回数百上千条被截断，Agent 轮次与 Token 剧烈恶化 |

---

## 3. 各子集详细构造方法与质量门禁

### 3.1 Tier 1：零词面重叠（Zero-Lexical-Overlap）对抗探索集

#### 1. 核心约束：程序化“零词面重叠”硬闸门

在 `evaluation/query_mining.py` 既有 `forbidden_symbols` 基础上，为 Tier 1 子集构造严格升级版词面禁令集 `zero_overlap_banlist`：

- **禁令覆盖范围**：
  1. 本题所有 gold 文件的**非泛化路径段与文件名 stem**（经 `split_identifier` 拆分，如 `elf`、`statusbar`、`textbase`、`configtypes`、`marc`、`solr`、`affiliate`、`play_iterator`、`modeman`）；
  2. 所有 gold **类名、函数名、方法名**拆分出的全部高区分度词元（按仓库索引 ICF 过滤掉纯泛词如 `get`/`set`/`run`/`data`/`init`/`parse`/`error`）；
  3. 常见词形变体（复数、`-ing`/`-ed` 词干匹配）。
- **要求**：生成的英文语义 Query **与 `zero_overlap_banlist` 的词元交集必须为 $\varnothing$（严格 0 重叠）**；同时保留完整语义清晰度，让熟悉领域但不熟悉本仓库命名的工程师能明确理解要找什么机制。

#### 2. 真实改写示例（对照现有 TaskFlow v3）

| 原 Case | 原 TaskFlow v3 Query（含强文件名/组件词） | Tier 1 零词面重叠对抗 Query（仅描述行为与架构职责） |
| :--- | :--- | :--- |
| **Case 12** (`qutebrowser/misc/elf.py`) | *"How are **QtWebEngine** and **Chromium** version strings extracted from **ELF** binaries and handled on parse errors?"* | *"How does the browser inspect native shared-library binary headers to detect the embedded engine runtime version when standard runtime version APIs are unavailable?"* |
| **Case 15** (`statusbar` + `configtypes`) | *"How are **statusbar** **widget** settings validated against predefined values and rendered into **statusbar** **widgets**?"* | *"How are bottom-panel UI item choices checked against allowed option enumerations and painted onto the window layout?"* |
| **Case 1** (`openlibrary/catalog/marc/parse.py`) | *"How are personal-name author entries and subfield 6 alternate-script linkages extracted during **MARC** parsing?"* | *"How does bibliographic catalog ingestion decode personal creator entries and link transliterated non-Latin script variants within structured library records?"* |
| **经典机制题** (`netty`) | （参考 `docs/TODO.md`） | *"Where does the transport layer enforce outbound write backpressure when downstream channels stop draining?"*（目标：`ChannelOutboundBuffer` / `WriteBufferWaterMark`，零词面重叠） |

#### 3. 人工/程序双重防退化校验
- 防止改写过度导致“题意空泛无法唯一对应 gold”：每条 Tier 1 query 必须经**独立语义对齐复核**（确认该 query 仅凭领域语义仍能唯一指向原 gold 模块，而非匹配全仓任意文件）。

---

### 3.2 Tier 2：静态图精确标注的跨模块结构依赖集（零人工标金）

利用 CodeSense / tree-sitter / 编译器前端（Java `javac` 或高精度静态分析）在固定 `base_commit` 上**自动生成 100% 可验证的结构化 Gold**，重点构造 3 类纯文本 `Grep` 的天敌题型：

#### 题型 2A：跨模块全量消费者 / 影响面（Reverse Impact）
- **选点条件**：在代码图上筛选满足以下条件的符号 `T`：
  - 被至少 **5 个不同子目录**中的生产函数/类通过 `calls` 或 `references` 边引用；
  - `T` 具备常见短名（例如 `parse`、`validate`、`encode`、`execute`、`format`、`Client`）或存在同名干扰声明——使得简单 `Grep("def |parse")` 命中大量不相关类的方法，必须依靠**导入绑定 + 接收者类型 + 图引用边**才能精准分流。
- **Query 模板（自然语言化）**：不直接写公式，而是用工程师真实重构提问表达，例如：*"Which production components across the repository invoke the shared HTTP serialization helper when submitting outbound payloads?"*
- **Gold**：该符号经精确静态图验证的全部跨目录生产调用方集合（上限取 20 以内，避免 gold 超过 Top-20 预算天花板）。

#### 题型 2B：多层继承与多态覆写（Polymorphic Implementations）
- **选点条件**：在面向对象大仓（Java：`Hipparchus`、`Netty`、`Spring`、`EpubCheck`；Python：`Ansible` 插件体系、`Qutebrowser` `ConfigType` / `Command` 体系）中选取抽象基类/接口 `B` 及其方法 `m`，满足：
  - 存在 $\ge 4$ 个分布在不同文件的具体子类（含 **2 跳间接继承 `GrandChild -> Child -> Base`**），且子类文件里**不直接出现基类名 `B` 的字符串**（纯 `Grep("BaseName")` 必然漏掉间接子类！）。
- **Query 示例**：*"Which concrete configuration value types override base validation or serialization hooks to handle multi-element or constrained values?"*
- **Gold**：经完整继承图闭合推导出的所有满足语义条件的具体子类/覆写方法。

#### 题型 2C：跨文件条件组合结构题（Graph + Semantic Conjunction）
- **设计思路**：结合“结构关系”与“局部行为条件”——例如 *"Find concrete strategy plugins that both inherit from the base execution strategy and inspect host failure states during task dispatch"*，要求同时命中继承边 + 调用/字段引用 + 语义条件，天然对应 QL 组合算子（`project` + `match` + `boost` / `cohere`）。

---

### 3.3 Tier 3：跨目录多跳流水线集（从现有与外部 SWE 轨迹深挖）

在已有数据源（SWE-TaskFlow / SWE-bench Pro / Open-SWE-Traces）及新增多语言轨迹（**Multi-SWE-bench**、**SWE-bench Multilingual**、**LocBench**）中，施加更严格的**跨模块复杂度筛选门禁**：

1. **目录跨度门槛**：`len({Path(f).parent for f in gold_files}) >= 3`（优先 $\ge 4$ 个不同目录），淘汰单文件/同目录局部修改题；
2. **文件与函数规模门槛**：每题有效 gold 文件数 `3..8`、有效函数/类数 `4..15`（既非单点简单题，又不超过 Top-20 预算上限，保证可区分度）；
3. **两阶段盲写 + 禁规格剧透**：沿用 `2026-12-04` 两阶段隔离生成流水线，确保无 `Requirements`/`Interface` 剧透与后视泄漏。

---

### 3.4 Tier 4：超大规模仓库压力集与公开基准对接

| 来源类别 | 推荐具体仓库 / 基准 | 规模特征 | 重点测试维度 |
| :--- | :--- | :--- | :--- |
| **超大规模 Python 仓** | `django/django`、`scikit-learn/scikit-learn`、`pytorch/pytorch`（Python 核心子域） | 3,000–10,000+ 文件，大量同名方法与多层抽象 | 高频词 `Grep` 爆炸截断、ICF 抗噪、Token 成本扩展性 |
| **超大规模 Java 仓** | `netty/netty`、`spring-projects/spring-framework`、`apache/kafka` | 4,000–15,000+ 文件，深度接口/抽象类继承树 | 多跳 `implements`/`extends`/`overrides`、零词面重叠架构机制题（如 backpressure、zero-copy、rebalance） |
| **公开跨文件检索基准** | **RepoBench-R**（跨文件检索子集）、**CrossCodeEval**（Python/Java 跨文件依赖）、**LocBench**（真实仓库故障定位） | 学术界公认公开基准，审稿人熟悉度高 | 消除“仅在自建小集上评测”的审稿质疑，验证泛化性 |

---

## 4. 论文评测矩阵规划（防止审稿人质疑“挑软柿子”）

最终论文建议呈现 **“双轴 × 四层”完整评测体系**，而不是只放单一 16 题分数表：

1. **基础探索回归集（保持连贯性）**：
   - TaskFlow Python v3（16 题）+ Open-SWE Java（12 题）——确保与前期所有消融实验（Stage A/B/C、实验一 Hub 阻尼、实验二 Roll-up）完全可比。
2. **新构建高难度挑战集（主亮点，建议总规模 60–100 题，覆盖 Python + Java）**：
   - **Tier 1 零词面重叠集**（20–25 题）
   - **Tier 2 跨模块图结构依赖集**（20–30 题：全量消费者 + 多跳继承覆写 + 组合结构）
   - **Tier 3/4 多目录流水线 & 超大仓压力集**（20–30 题：覆盖 `django` / `netty` / `Multi-SWE-bench` / `LocBench`）
3. **严格公平对比设置**：
   - 统一 `limit=20`（全部类型合计）、统一 `include_test_files=False` 生产源码集合（Claude 侧已对齐排除测试文件）；
   - 统一报告 **检索质量（File/Fn/Cls Recall、F1、MRR） × 成本效率（折算 Token、Tokens/Gold Hit、LLM 轮次、延迟）** 与 **Quality @ Budget Pareto 曲线**（含受控 `Claude max_turns = 3 / 5 / 10 / 100`）。

---

## 5. 分阶段实施顺序建议

1. **第一批（立即可启动，零外部下载）**：
   - 在现有 `ansible` / `openlibrary` / `qutebrowser` 与 Open-SWE Java 仓库上，先落 **Tier 1（16 题零词面重叠对抗版）** 与 **Tier 2（静态图自动构造 20 题跨模块消费者 + 多跳继承题）**，快速验证 CodeSense vs Claude（无测试文件 + 受控预算）的真实格局变化。
2. **第二批（扩展论文规模与外部公信力）**：
   - 引入 **LocBench / Multi-SWE-bench** 的跨目录多文件子集，以及 `django`、`netty` 等超大仓库的机制与图查询样本，形成 80–100 题的正式多语言、多难度评测基准。
