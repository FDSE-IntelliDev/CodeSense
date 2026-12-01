# planned 搜索策略详解

本文说明当前 `codesense/search.py` 与 `codesense/ql/compile/` 中的 `planned`
实现，按 2026-11-20 的工作区代码核对。它是现役 QL 搜索路由，不是 `legacy/`
里归档的 SemCon → SemQL 流程。整体搜索入口与索引构建见
[当前搜索流程](current-search-pipeline.md)，算子定义见
[QL 算子参考](ql-operator-reference.md)。

`planned` 的核心分工是：**模型提议语义，索引统计校验提议，规划器决定执行步骤。**
模型返回结构化查询，不直接写执行脚本；实际执行的是本地构建的 `Plan`，随后再将
计划渲染成可检查的 Python 脚本。

## 1. 完整调用链

```mermaid
flowchart TD
    A[Project.search: route=planned] --> B[search: 参数与 LLM 检查]
    B --> C[QueryUnderstanding: 结构化语义理解]
    C --> D[转换 terms / groups / relations / target]
    D --> E[build_spec: 接地与统计校验]
    E --> F[QuerySpec]
    F --> G[plan: 估计规模、排序、插入执行步骤]
    G --> H[Plan.run: 执行并记录 trace]
    H --> I[to_script: 渲染等价脚本]
    I --> J[共享收尾: target、可选 intent、排序]
    J --> K[SearchResult]
    B -->|未配置 LLM| L[lexical]
    C -->|失败| L
    E -->|失败| L
    G -->|失败| L
    H -->|失败| L
    I -->|失败| L
    L --> J
```

对应的代码路径是：

```text
Project.search()
  └─ codesense.search.search()
       └─ _planned()
            ├─ _understand_query()
            │    └─ QueryUnderstanding.understand()
            ├─ TermResolver(ctx)
            ├─ build_spec(..., resolver=resolver)
            │    ├─ validate_groups()
            │    ├─ validate_relations()
            │    └─ infer_kinds()
            ├─ plan(spec, ctx, resolver=resolver)
            ├─ execution.run(ctx)
            └─ to_script(execution, spec)
       ├─ _enforce_target()
       ├─ 可选的共享 intent fallback
       └─ _rank() → SearchResult
```

入口、规划和执行的产物不同：

| 产物 | 表达什么 | 是否已查询候选代码 |
|---|---|---|
| `QueryUnderstandingResult` | 模型对概念、术语、关系、返回类型的解释 | 否，只读取 prompt 提供的项目名和代表词表 |
| `QuerySpec` | 校验后的查询单元、图约束、目标类型和判断标准 | 已读取 postings 与图统计，尚未执行完整计划 |
| `Plan` | 有序步骤及选择这些步骤的理由 | 计划生成阶段不调用语义 judge |
| `State` | 运行中的候选 `Frag`、各 unit 结果、图加成标记和 trace | 是 |
| `SearchResult` | 最终 hits、实际 route、script、notes、target、耗时 | 是，已完成共享收尾 |

## 2. 搜索前准备哪些数据

`Project.search()` 将索引生成的 `EvalContext`、项目名、代表词表、LLM 配置以及
调用参数传给公共 `search()`。`Project.context` 和 `Project.vocabulary` 都是首次
访问时构建，随后复用。

`EvalContext` 提供符号表、倒排 postings、图边、术语 expansion、字段权重和 judge。
这些是已有索引的事实；在线 `planned` 不重新扫描源码建立索引，也不现场训练接地模型。

代表词表按 df 从高到低选取，默认最多 1200 个、最低 df 为 2；进入 understanding
prompt 前还会截取到 `VOCAB_FOR_PROMPT = 1200`。每项以 `term:df` 展示，帮助模型使用
项目术语。这个样本不限制检索词范围：模型可以输出样本外的词，后面再用完整索引接地。

公共入口先处理两个重要条件：

- 没有 LLM 配置：直接切换到 `lexical`，不进入 `_planned()`。
- 调用方显式传入 `target`：记录为调用方约束，优先于模型推断；显式空集合也算约束。

## 3. 第一步：结构化语义理解

实现位置：[compiler.py](../codesense/llm/compiler.py) 与
[schema.py](../codesense/llm/schema.py)。

`QueryUnderstanding` 向 OpenAI 兼容的 `/chat/completions` 端点发送 query、项目名与
代表词表，使用 `temperature=0` 和 strict JSON Schema。返回后还要经过本地
Pydantic 校验，不能仅凭服务端声称符合 schema 就继续。

### 3.1 模型输出的内容

| 字段 | 含义 | 后续用途 |
|---|---|---|
| `units[].name` | 唯一的语义单元名 | 作为分组名及关系端点标识 |
| `units[].concept` | 单元的概念说明 | 语义解释；当前构建器会用分组校验说明生成执行 unit 的 concept |
| `units[].query_terms` | 单元对应的原始 query 片段 | 保留语义对应关系，不直接参与执行算分 |
| `units[].terms` | 检索术语及来源、权重、原因 | 转换为 QL `Term`，用于接地与匹配 |
| `relations` | 单元之间或单元与结果之间的关系 | 分别转换为软图约束或硬结果端点关系 |
| `targets` | 要返回的元素类型，可以为空 | 转换为硬返回类型契约 |
| `annotations` | 框架注解名称 | 作为独立的注解匹配信号 |
| `criterion` | 具体、可证伪的语义判断标准 | 仅 `judge=True` 时用于路由内 `Intent` |

每个 term 包含 `value`、`source`、`weight`、`related_query_terms`、`reason`。
`source` 是 `literal`、`synonym` 或 `derived`，权重范围为 `[0, 1]`。
转换时保留来源、权重和原因，执行分数由权重等数值决定；`source` 标签本身不附加
一套独立的惩罚系数。`related_query_terms` 不传入 QL `Term`。

支持的关系边包括 `calls`、`contains`、`references`、`imports`、`in_file`、
`extends`、`implements`、`overrides`。模型不负责设定跳数、执行顺序、成本或软 kind 偏好。

### 3.2 本地校验与修复

schema 禁止未知字段，并检查：unit 名不能重复；关系引用的 unit 必须存在；普通关系
不能连接 unit 自身；一个关系不能两端都是 result；最多允许一个带 result 端点的关系。

term 按 `casefold()` 后的值在所有 unit 间去重，先出现的保留；某个 unit 若因此没有
任何独有 term，校验失败。`targets` 也会去重。

默认最多修复一次 schema 校验错误：第二次请求包含原 prompt、上次响应和校验诊断。
网络失败、拒答、空内容直接返回失败，不走这次 schema 修复。`search()` 的
`max_codegen_repairs` 不控制这里；当前公共搜索接口没有 `max_planned_repairs` 参数。

## 4. 第二步：转换为编译器输入

`_planned()` 将模型输出转换为下面几类对象：

1. 所有 term 的值做 `casefold()`，构造 QL `Term`。
2. 每个语义单元构造 `groups[name] = [term, ...]`。
3. 普通 unit → unit 关系变成 `(src, dst, edge_kinds)` 提议。
4. result → unit 或 unit → result 关系变成一个 `ResultRelation`。
5. 调用方未显式指定 target 时，对模型 `targets` 做 `normalise_target()`。
6. `judge=False` 时，将交给 spec 的 `concept` 设为空；否则使用模型 `criterion`。

这里必须区分两种关系：

| 关系形式 | 示例意思 | 执行语义 |
|---|---|---|
| `unit A → unit B` | A 相关代码与 B 相关代码存在调用联系 | 统计校验通过后，作为 `Boost` 加权，保留只命中一侧的候选 |
| `result → unit B` | 找出调用 B 的对象 | 从 B 沿边反向投影，返回源端点，替换当前候选 |
| `unit A → result` | 找出被 A 调用的对象 | 从 A 沿边正向投影，返回目标端点，替换当前候选 |

`ResultRelation.result_side` 为 `source` 时使用 `backward`，为 `target` 时使用
`forward`。当前结果端点投影是一跳关系，不是任意长度的调用链搜索。

## 5. 第三步：术语接地与结构统计校验

实现位置：[term_resolution.py](../codesense/ql/term_resolution.py)、
[build.py](../codesense/ql/compile/build.py)、
[validate.py](../codesense/ql/compile/validate.py)。

### 5.1 从语义词找到真实索引词

模型负责第一段语义扩展，例如由性能问题提议 `buffer`；`TermResolver` 负责第二段
项目拼写接地，例如将 `buffer` 映射到项目中的 `buf`。

对每个词，resolver 先检查 casefold 后的精确词及 expansion，再保留原始拼写作为兼容
回退；只接受 `term_info()` 确认可查的索引 surface。精确命中的 surface 权重为 1.0，
同一个 surface 重复出现时优先保留先找到的映射。

resolver 缓存三层结果：surface 列表、按 `(symbol_id, field)` 去重的 postings，以及
符号 ID 集合。`_planned()` 创建同一个 resolver 交给 `build_spec()` 和 `plan()`，
避免校验和估计反复查同一词。执行 satisfier 时另建自己的 resolver，并非跨请求全局缓存。

没有任何 surface 的 term 被忽略，并写入 `ignored ungrounded term ...`。
如果所有 term 都无法接地，`build_spec()` 抛出异常，进入 lexical 降级。仅有注解可查
不能绕过这条检查。

### 5.2 检查模型分组是否具有共同落点

多组情况下，`validate_groups()` 对每个组内 term 的符号集合计算平均两两 Jaccard：

```text
J(A, B) = |A ∩ B| / |A ∪ B|
cohesion(group) = 组内所有 term 对的 Jaccard 平均值
```

当前默认阈值 `OVERLAP_FLOOR = 0.08`。具体处理顺序是：

- 先移除无法接地的词和空组；只剩不到两个组时，直接保留可用组。
- 多组时，至少两个词且 cohesion 达标的组保留。
- 不达标组的词折回到保留组中词数最多的一组。
- 没有任何组达标时，将全部可用词合并成一个名为 `q` 的 unit。

分组被折回不等于词被删除。这样可以撤回没有项目落点支持的语义拆分，避免因为
模型分得过细而分散检索信号。校验记录写入 notes。

`build_spec()` 未收到 groups 时，也支持按 postings 重合做 `partition()`；正常
`planned` 已有模型 groups，走的是上面的分组校验路径。

### 5.3 检查普通关系是否有图证据

`validate_relations()` 使用校验后的组名。关系任一端已因分组合并而消失，或者两端
相同，就拒绝该提议；普通关系不会自动改名接到折回后的组。

对于可用关系，`relation_lift()` 比较两组实际跨边数量和随机基线的预期跨边数量，
`lift >= LIFT_FLOOR` 才保留。当前阈值为 `1.2`。

纯 `calls/contains` 的声明端点路径实际采用下式：

```text
A、B = 两组词接地后的声明 ID 集合
S = 按 ID 排序的 A 的前至多 400 个节点
scale = |A| / |S|
crossing = scale × S 中指向 B 的指定种类边数
E_sample = scale × S 的指定种类出边度数之和
expected = |A| × |B| × E_sample / N²
lift = crossing / expected
```

这里 `N` 是声明总体，`E_sample` 是上述源集合抽样的度数估计，不能直接理解成
完整图的总边数。它是启发式密度指标；预期为零时返回 lift 0，不是统计显著性证明。

对于含文件端点的 typed/mixed 关系，校验按边种类及物理端点类型分层：`imports`
使用源声明的 owner file，`in_file` 使用目标声明的 owner file，`references` 分别
检查声明源和文件源。每层最多抽取 400 个源节点，分别计算总体和预期再汇总，避免
声明节点耗尽采样预算。校验与 `Boost` 执行共用这套端点映射契约。

**结果端点关系不经过普通关系的 lift 门槛。** `build_spec()` 检查其 anchor 组存在且
能接地，并在分组折回后按词落点重新映射 anchor。它表达“要返回哪一端”，最终由
`ResolveResultRelation` 执行真实图投影。

### 5.4 组装 QuerySpec

每个保留组成为一个 `QueryUnit`，默认放入权重为 `0.5` 的 `LexicalSatisfier`。
如果有 annotations，只在第一个 unit 增加 `AnnotationSatisfier`，避免重复累计证据。

`infer_kinds()` 按接地 postings 对应的元素种类计数，占比至少 `0.25` 的 kind
成为软偏好。这里按 posting 计数，同一符号落在多个字段可以贡献多次。

当前模块虽然提供 `infer_fields()`，**`build_spec()` 并未调用它**；生成的 lexical
satisfier 没有据此收窄字段，使用默认字段范围。不要把“字段推断工具存在”理解成
“planned 已执行字段选择”。

最终 `QuerySpec` 保存 query、units、保留的普通图约束、可选的 result relation、
criterion、kind 偏好、硬 target 以及 limit。

## 6. 第四步：从 QuerySpec 生成 Plan

实现位置：[cost.py](../codesense/ql/compile/cost.py) 与
[planner.py](../codesense/ql/compile/planner.py)。

### 6.1 估计每个 unit 的规模

当前 `estimate_unit()` 实际读取接地后去重的符号 ID 数与 postings，而不只是查询
prompt 中展示的 df。多个 term 按独立性假设估计并集：

```text
estimated_rows = round(N × (1 - ∏(1 - min(|symbols(term_i)| / N, 1))))
estimated_cost = 各 term 接地后的去重 postings 数之和
```

这是一种规模近似。近义词落点高度重合时会高估；它不是对任意相关性的严格上界。
执行器也可能因 ICF、最小命中分数和字段条件得到更少候选。估计主要用于区分宽窄，
不是承诺最终返回多少结果。

### 6.2 排序、舍弃过宽 unit、缩放权重

规划器按 `estimated_rows` 从小到大排序；当前并不枚举所有算子组合寻找全局最低成本。
`estimated_cost` 用于解释和估算，unit 顺序的实际排序键是 rows。

通常保留预计命中大于零且不超过总体 `90%` 的 unit。若全部不满足，仍保留排序后的
第一个 unit，避免生成没有检索步骤的计划。硬结果关系的 anchor 即使原本被划掉，
也会重新加入，以保证返回端点可以解析。

每个保留 unit 的 satisfier 权重还要乘以：

```text
specificity = max(0.15, 1 - estimated_rows / N)
```

宽 unit 因此贡献较小，窄 unit 贡献较大。第一步 `EvalUnit(seed=True)` 初始化候选，
后续 unit 与当前候选**取并集**。多概念经常落在不同声明，强行取交集会删除只命中
某一概念的有效候选；关系证据另外处理。

### 6.3 插入后续步骤

默认步骤顺序如下，括号中的步骤按条件出现：

```text
EvalUnit × 保留的 unit 数
  → [Boost × 保留的普通关系数]
  → [ResolveResultRelation]
  → Cohere
  → [Narrow(top 60, kind 偏好) → Intent]
  → [ProjectTarget → Narrow(公开 limit)]
```

关闭 judge 且没有硬 target 时，`Cohere` 后直接 `Narrow`，使用统计 kind 偏好和
请求 limit；无 kind 偏好时使用 `spec.limit or 100`。有硬 target 时先投影到请求类型，
再应用公开 limit，避免先截断声明导致文件去重后不足量。

几个步骤的职责需要分开理解：

| 步骤 | 实际行为 |
|---|---|
| `Boost` | 标记与关系结构相符的已有候选；普通图约束不硬过滤候选 |
| `ResolveResultRelation` | 从指定 anchor 一跳投影到结果端点，替换当前候选；可得到未词法命中的调用方或被调用方 |
| `Cohere` | 取当前分数最高的至多 20 个候选为种子，沿 `calls/contains` 双向走 1–2 跳，将仍在候选内的邻近节点标记为 boosted |
| `Narrow` | 按证据分及可选图/kind 加成选择有限个候选 |
| `Intent` | 依据 criterion 对候选作语义判断，默认阈值 0.5；输入最多 60 个 |
| `ProjectTarget` | 硬过滤元素类型；包含 file 时通过 `in_file` 增加 owner file |

纯 `calls/contains` 普通约束执行时沿双向邻域走，默认 1–2 跳；若目标侧预计规模的
3 倍仍小于源侧，规划器交换起点，以减少遍历。typed/mixed 关系保留 `src → dst`
方向，并按前述物理端点分层处理。这里的历史双向语义不能当成严格的有向调用条件。

`Boost` 与 `Cohere` 写入同一个 `State.boosted` 集合，多次标记不会叠乘。
`Narrow` 选择候选时使用：

```text
selection_score = score_of(candidate)
                × (1.6 if boosted else 1)
                × (1.3 if preferred_kind else 1)
```

**这些系数影响截断时谁被保留，并不写回 Frag 的证据分数。** 共享 `_rank()` 最终
仍按 `score_of()` 排序，因此最终展示分数和次序不能直接当成上述 selection score。
没有 limit 的 `Narrow` 也不会单独持久化一次加权重排。

## 7. 第五步：执行计划与生成脚本

实现位置：[plan.py](../codesense/ql/compile/plan.py)、
[operators/unit.py](../codesense/ql/operators/unit.py)、
[satisfiers/base.py](../codesense/ql/satisfiers/base.py)、
[emit.py](../codesense/ql/compile/emit.py)。

### 7.1 词法命中如何变成带证据的 Frag

执行 `EvalUnit` 时，每个 satisfier 沿 term → surface → posting 查找命中。
单条证据分数为：

```text
satisfier.weight × term.weight × surface.score
× field_weight × surface.icf_ratio
```

精确 surface 不因 ICF floor 被直接丢弃，但 ICF 仍参与降权；扩展 surface 的 ICF
过低会被排除。任何证据低于 `ctx.min_hit_score` 也会被排除，所以“可以接地”只
代表有索引落点，不保证执行时留下命中。

同一 satisfier 的多条命中以 `noisy_or` 聚合，再按 unit 的 combine 方式合并信号，
默认也是 `noisy_or`。`Frag` 保留原始 `UnitHit` 和 combined 分数，便于解释命中了
哪个术语、哪个字段、用了什么 expansion。

### 7.2 执行状态与提前停止

`Plan.run()` 依次调用每步 `estimate()` 和 `apply()`，在 `State` 中维护：

- `units`：每个已执行 unit 的独立 Frag。
- `current`：当前候选 Frag。
- `boosted`：结构加成的符号 ID；投影时同步转换到新的 ID 域。
- `trace`：每步预计规模、实际规模、耗时及跳过原因。

运行中的 estimate 使用前面步骤的实际规模；`Plan.explain()` 则把预测规模传给
下一步，因此静态 explain 和运行 trace 的预计列可能不同。

当前实现只要已经有 unit 执行且 `current` 为空，就跳过后续所有步骤，**包括后续
尚未执行的 `EvalUnit`**。这能减少无效操作，但也意味着某个 unit 的估计非零、实际
为空时，不能指望后续并集 unit 自动恢复候选。

### 7.3 脚本是什么时候生成的

`_planned()` 先执行 `Plan.run()`，成功后调用 `to_script()`，把等价 QL Python
保存到返回值的 `script`。在线主路径不是“生成脚本 → AST 校验 → 执行脚本”；
后者是 codegen 路由的机制。

脚本包含查询单元、执行编排、规划理由，并以 `answer = frag` 输出结果。手工重放
时需要提供相同语义的 `ctx`。脚本等价性有专门测试，但产物不是自带索引的独立程序；
当前 `_planned()` 未传 `index` 参数，头部索引标记仍是 `<unrecorded>`。
复现实验还应另外记录真实索引和源码版本。

## 8. 第六步：共享收尾与语义判断

### 8.1 target 的优先级和含义

优先级为：调用方显式 target → planned 的结构化 targets → 只有尚未作出 target
决定时才使用 query 文本启发式。模型返回 `targets=[]` 是明确决定，会保留为空，
不再让文本中的 “file” 等词重新触发类型推断。

常见归一化如下：

| 请求 target | 实际 kind |
|---|---|
| `class` | 仅 `class` |
| `type` | `class/interface/enum/record/annotation_type` |
| `function` 或 `method` | `method/constructor` |
| `file` | 文件节点，通过 `in_file` 投影得到 |
| 空 target | 默认声明结果，共享收尾排除 file 节点 |

多个 target 按并集处理。target 与统计得到的 `spec.kinds` 不同：前者是硬契约，
后者只参与有限候选选择的偏好。公共 `_enforce_target()` 会再次执行契约检查，使
正常结果和降级结果遵守同一返回类型规则。

### 8.2 judge 有两处入口

`judge=False` 是默认值，仍会调用理解 query 的 LLM，但不会运行语义 judge。
`judge=True` 时可能发生两轮判断：

1. **planned 内部判断**：使用模型 criterion，在 target 投影前对最多 60 个候选
   执行 `Intent`。因此 `target=file` 时，这轮通常判断的是投影前的声明。
2. **共享低置信度兜底**：target 收尾后，根据最终候选分数决定是否用原始 query
   再作一次有界判断；没有可用 judge 时跳过。

共享兜底的默认触发条件是：候选数大于 20，公开返回窗口至少有 5 个，且窗口末尾
5 个候选的分数与最高分之比全部小于 `0.25`。触发后最多判断头部 60 个，预算之外
的候选保留。这里比较的是相对分数，不是概率。

一次 search 内的 `_CachingJudge` 复用相同概念、相同判断输入的结果；criterion 与
原 query 不同，或声明已投影成文件时，不保证命中同一缓存。不能将 `--judge`
理解成整次搜索必定只产生一次模型请求。

`intent` 默认按每批 5 个候选请求 judge。某批请求失败或某个候选没有可用判断时，
默认 `fallback="keep"` 保留该候选并写入 fallback 判定；有明确判定时，只保留
`yes` 且置信度不低于阈值的结果。judge 服务失败因此不一定触发整个 planned 路由降级。

### 8.3 最终 SearchResult

共享 `_rank()` 按证据分降序、符号 ID 升序排序，再截取公开 limit，构造 `Hit`。
`why` 选取最强的几条非 combined 命中证据和判定原因。

`notes` 包含接地/分组/关系校验记录与规划 reasoning。完整的 `State.trace` 在计划
执行时记录，进度事件可输出每步预计和实际数量；当前 `SearchResult` 没有直接保存
完整 State 或 Plan 对象。虽然 `_understand_query()` 会构造结构化理解记录，
`_planned()` 当前丢弃该记录，`SearchResult.understanding` 不保存这份 planned
理解结果。

## 9. 贯穿示例：找出调用磁盘写入逻辑的方法

下面是一个**构造索引上的确定性演示**，不是 benchmark，也不是实际 LLM 响应。
示例已运行 schema 校验、`build_spec()`、`plan()`、`Plan.run()` 和编译脚本，
核对了返回符号集合一致；不需要付费模型调用。

### 9.1 输入和结构化理解

构造索引有 1000 个 method 声明，`disk` 与 `write` 都命中 `{3, 4}`，图边为
`1 --calls--> 4`、`2 --calls--> 4`。其余声明是背景总体。

query 为“找出调用磁盘写入逻辑的方法”，示例理解结果为：

```json
{
  "units": [{
    "name": "disk_write",
    "concept": "磁盘写入逻辑",
    "query_terms": ["磁盘写入"],
    "terms": [
      {"value": "disk", "source": "literal", "weight": 1.0,
       "related_query_terms": ["磁盘写入"], "reason": "查询中的写入概念"},
      {"value": "write", "source": "literal", "weight": 1.0,
       "related_query_terms": ["磁盘写入"], "reason": "查询中的写入概念"}
    ]
  }],
  "relations": [{
    "source": {"kind": "result", "unit": null},
    "target": {"kind": "unit", "unit": "disk_write"},
    "edges": ["calls"]
  }],
  "targets": ["method"],
  "annotations": [],
  "criterion": "该方法直接调用磁盘写入逻辑。"
}
```

本例 `judge=False`，criterion 不进入执行计划。只有一个可用组，分组校验直接保留。
硬结果关系 anchor 是 `disk_write`，返回端点是 `source`，硬 target 归一化为
`method/constructor`。

### 9.2 估计、执行和结果

两个 term 各命中 2 个声明；独立性估计为：

```text
round(1000 × (1 - (1 - 2/1000)²)) = 4
specificity = 1 - 4/1000 = 0.996
lexical satisfier weight = 0.5 × 0.996 = 0.498
```

词落点实际上完全重合，因此实际只得到 2 个 anchor。这正好说明估计和执行规模
为什么可能不同。

| 步骤 | 运行时预计规模 | 实际规模 | 当前候选 |
|---|---:|---:|---|
| `EvalUnit(disk_write)` | 4 | 2 | `{3, 4}`，磁盘写入逻辑 |
| `ResolveResultRelation(source, calls)` | 2 | 2 | `{1, 2}`，沿 calls 反向找到调用方 |
| `Cohere` | 2 | 2 | `{1, 2}` |
| `ProjectTarget(method/constructor)` | 2 | 2 | `{1, 2}` |
| `Narrow(top 20)` | 2 | 2 | `{1, 2}` |

这个例子中，答案 `{1, 2}` 本身不含 `disk/write` postings，仍能通过硬结果关系
返回。如果换成普通 unit 间的 `Boost`，只会对已有候选作结构加成，不能实现这次
“从被调用方切换为调用方”。

## 10. 失败、空结果与降级

| 情况 | 当前处理 |
|---|---|
| 未配置 LLM | 搜索入口直接选择 lexical |
| understanding 网络/响应/schema 修复后仍失败 | 通用异常降级到 lexical；尚无结构化 target 时只能依赖调用方约束或文本启发式 |
| 所有 term 无法接地 | `build_spec()` 失败，进入 lexical |
| 分组不凝聚、普通关系 lift 不足 | 记录 notes、合并组或拒绝关系，继续 planned |
| 结构化 target 已解析，后续构建/规划/执行/脚本渲染失败 | `_PlannedFailure` 携带 target，lexical 兜底继续使用该约束，包括空 target |
| 正常执行返回空 Frag 或结果少于 limit | 保持 planned；不因空结果或不足量自动 lexical 补齐 |

发生降级时，`SearchResult.route` 为实际产出候选的 `lexical`，notes 记录
`planned failed (...); fell back to lexical`。保留下来的 target 仅保证返回类型；
lexical 不再保证原 query 的关系语义，目标非空时会附上这一近似说明。

## 11. 运行和排查

在已有索引的仓库中使用：

```bash
conda activate codesearch
# 预先通过环境变量配置 CODESENSE_API_KEY，以及相应模型和端点。
codesense query "找出调用磁盘写入逻辑的方法" --route planned -n 20 --script
```

`--script` 输出的是执行完成后的解释和编译脚本，不是暂停在执行前审批计划。
`--judge` 可开启语义判断；`--vocab-size` 和 `--vocab-min-df` 控制代表词表选择。
当前 CLI 没有 `--target` 参数，显式 target 可通过 Python `Project.search()` 传入。

常用进度事件包括 `planned.understand.start/done/failed`、`planned.spec.start`、
`planned.plan.ready`、`planned.execute.start/done`、每步的
`operator.start/done/skip/failed`，以及 `route.fallback` 和 `target.enforce.done`。
Python 调用可传 `trace=False` 关闭标准输出中的进度信息。

排查时先确认实际 route，再看 notes 中无法接地的词、折回的组和被拒绝的关系。
如果仍为 planned，就结合 operator 的预计/实际数量判断问题发生在词法命中、结果
关系投影、target 过滤还是截断。脚本和 reasoning 用于核对执行结构；准确复现还需
相同索引、参数与 judge 条件。

相关验证入口：

- [理解 schema 与修复](../tests/unit/llm/test_compiler.py)、[schema 契约](../tests/unit/llm/test_schema.py)。
- [接地与 spec 构建](../tests/unit/ql/compile/test_build.py)、[关系校验](../tests/unit/ql/compile/test_relations.py)。
- [代价估计](../tests/unit/ql/compile/test_cost.py)、[规划与执行步骤](../tests/unit/ql/compile/test_planner.py)。
- [计划与编译脚本等价性](../tests/unit/ql/compile/test_emit.py)。
- [搜索入口、target、judge 与降级](../tests/unit/test_search.py)。
