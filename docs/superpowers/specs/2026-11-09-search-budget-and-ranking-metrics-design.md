# 固定 Top 20、Lexical 补齐与多 K 评估设计

**状态：2026-11-09 用户已批准并实施。** 实现与验证状态见对应plan；代码尚未commit/push，未运行真实benchmark。保留原设计约束供后续审阅。

**实施计划：** [2026-11-09-search-budget-and-ranking-metrics.md](../plans/2026-11-09-search-budget-and-ranking-metrics.md)

## 1. 目标与背景

用户希望 CodeSense 与 CodeGraph 在一致的结果预算下比较搜索质量，避免 codegen 自行截断答案数量，同时看清返回数量、结果粒度与召回之间的关系。保持现有 Project.search → route → 公共收尾以及共享评估流程，不新增检索架构。

**2026-11-09 用户修订：** 所有搜索入口默认返回上限统一为20；codegen 的生成/修复 prompt 固定要求Top20，调用方K不影响模型候选预算。成功codegen的最终结果不足K时，用lexical按相关性去重补齐；无法补足时直接返回实际结果。用户已确认：`judge=True` 时新增候选也做一次语义判断，过滤后不足K直接返回。下文替代上一版“不补齐”的提案，已获批准。

本次核对基于 dev HEAD `14258d421040f24edcd0ab68a26b3d6d38431fad` 及其当前未提交工作区。后者已包含共享 `evaluation/retrieval_metrics.py`、`retrieval_report.py`、CodeGraph adapter/runner；实施时应在这些现有改动上增量修改，不能还原或重复抽取。

现有实现与实际报告：

- `scripts/evaluation.py` 与 `scripts/evaluate_codegraph.py` 均设置 `SEARCH_LIMIT = 20`。
- `codesense/search.py::_codegen` 接收 `_limit`，但未传给 ScriptGenerator；生成与修复 prompt 都不知道结果预算。
- 公共 `_rank` 只做上限截断，不能找回脚本中 `top(..., 10)` 提前删除的候选。
- 11 月 1 日 CodeSense 报告中，lexical/planned 各条均返回 20 项；codegen 返回数为 `15, 2, 20, 18, 2, 4, 1, 1, 20, 10, 6, 20`。
- 11 月 2 日 CodeGraph 报告中相同 12 条 query 均返回 20 项；其 adapter 协议只要求“不超过 limit”，并不保证任意 query 都恰好返回 K 项。
- 共享文件指标先对原始 Hit 列表按文件去重；原始 20 个元素可能只覆盖 4 个文件，也可能覆盖 20 个文件。

Recall 的分母是有效 gold 数，不能按返回数或 K 重定义。返回较少减少覆盖机会，但错误锚点、错误关系、排序失误和 gold 矛盾仍属于不同问题。

## 2. 方案与范围

本稿落实上一轮提出的两步方案，细节为作者建议，待本轮审批后生效。

| 方案 | 取舍 | 本稿处理 |
|---|---|---|
| 固定 Top 20 + 不足 K 时 lexical 补齐 + 多 K 前缀指标 | 满足统一候选预算；最终是混合结果，需保留原始结果和来源 | 用户已选择，写入实施计划 |
| 只固定预算、不补齐 | 保留原生选择，但不足 K 时没有补偿 | 已由用户修订替代 |
| 按 K 个独立文件重新检索 | 需要双边扩大候选池、规定聚合排名和费用预算 | 后续单独审批 |

### 本轮包含

1. Python API、CLI 与两套评测入口默认上限统一为20；codegen生成/修复prompt固定Top20，公共流程按用户K截取。
2. 成功codegen不足K时，保留全部已有结果，按lexical排名去重追加至K或候选耗尽。
3. 使用同一最终列表的前缀计算 `K = 1, 5, 10, 20` 下的文件/函数/类Recall与文件MRR，同时记录补齐前指标。
4. 报告实际返回数量、不同文件数量、预算使用率及补齐来源；两套evaluator共用实现。
5. 实时/离线viewer展示新增指标，保留原有分数、diff和旧报告兼容。

### 本轮不包含

- 不承诺恰好 K 个相关答案，不根据 gold 数决定 K；不补无关占位项。
- 不改 lexical/planned 独立路径的召回、统计校验或评分；不混排 codegen 与 lexical 的分数。
- 不增大 LLM 重试次数，不在执行后自动重跑脚本，不重建索引。
- 不改历史函数/类匹配规则、gold 存在性过滤、trace coverage 或失败计分口径。
- 不自动回填旧报告、不覆盖已有报告、不运行真实付费全量 benchmark。
- 不引入新依赖、不将 codesense 反向依赖 evaluation、不把评估业务逻辑新增到 scripts。

## 3. 第一步：固定候选预算与不足补齐

### 3.1 数据流与接口

既有参数名 `Project.search(..., limit=K)` 保持，Python 两层 API 的默认值从30改为20；CLI 与评测入口已是20，保持一致。codegen 支持正整数 `1 <= K <= 20`；显式请求 codegen 的 K>20 在请求LLM前 ValueError，不静默 clamp。保留 limit=0 返回空的历史行为；lexical/planned 的显式大于20请求不因默认值调整而被禁止。

```text
Project.search(limit=K)
  → search(limit=K)
  → _codegen（固定候选预算20）
      → ScriptGenerator.generate（prompt固定Top20）
      → 静态校验失败时 repair（prompt仍为Top20）
      → 执行脚本一次
      → runtime将候选上限限制为20
  → 既有 target / intent / _rank(limit=K) 得到 primary_hits
  → 若实际route=codegen且primary_hits不足K：lexical补齐
  → 保留primary顺序，追加lexical结果，统一更新rank后返回
```

不再给 ScriptGenerator 或 namespace 增加上一稿的动态 `result_limit` 参数；模型生成的普通 QL 脚本可直接重放。固定候选预算在 `codesense/llm/codegen.py` 用单一常量 `CODEGEN_CANDIDATE_LIMIT = 20` 定义，generation/repair prompt 与 search 的 runtime cap 复用它；不新增用户可调配置。

新增的补齐状态与结果保持类型化：

```python
@dataclass(frozen=True, slots=True)
class CodegenSupplementation:
    primary_hits: tuple[Hit, ...]
    attempted: bool
    supplemented_symbol_ids: tuple[int, ...] = ()
    error: str | None = None

# SearchResult 最后新增，旧调用兼容：
supplementation: CodegenSupplementation | None = None
```

正常成功 codegen 总是记录 supplementation，即使没有启动补齐；其他route及codegen失败后整路降级的情况为 None，保持原有降级记录。此字段只记录一次搜索的结果，不引入缓存或跨请求状态。

### 3.2 Prompt 要求

生成与修复 prompt 必须使用相同预算描述：

- `Return the top 20 candidate code elements; if fewer candidates remain, return all available candidates.`
- 默认最终写 `answer = top(candidates, 20)`；不根据调用方K或猜测相关答案数量缩小最终返回数。
- 20是候选预算，不是gold数，也不保证有20个相关候选。关系/属性过滤后不足20时如实返回。
- 内部 seed、探索或 intent 预算仍可使用自己的较小上限，不统一改写内部top调用。
- 仍然不给 codegen 项目词表。

本轮不新增 AST 终端切片改写、top 包装或通用数据流分析。任意脚本都可能减少候选；runtime只限制候选上限20，公共流程只保证 `len(hits) <= K`，不足部分按下节补齐。

### 3.3 失败和可复现性

既有静态修复、执行一次、空 Frag 降级、失败脚本与诊断保留机制不变。generation与repair均固定候选20；用户请求K=5或K=10时prompt的预算部分相同，但不承诺不同LLM请求的输出完全一致。补齐不重新调用模型生成脚本、不占用修复预算、不重放已执行的intent。

### 3.4 Lexical 补齐规则

1. 在既有codegen主结果完成公共target/intent和排序后得到 primary_hits，保留其相对顺序。仅当实际route仍是codegen且 `len(primary_hits) < K` 时启动补齐；已有K项则不运行lexical。K=0不补齐。
2. 使用同一query、同一EvalContext运行一次已有 `_lexical`，复用词表接地和coherence；不递归调用Project.search，不触发新的脚本生成，不一次次扩大limit重跑。
3. lexical复用已解析的 `effective_target`，不重新从query猜target。默认target仍排除文件节点；显式file/function/class等硬类型约束不能放宽。用户脚本中的任意语义关系或where表达式无法自动重演，因此补齐项明确标为lexical近似结果，不宣称已通过原脚本关系验证。
4. 取满足硬target的lexical候选按其原有score降序、symbol_id升序排序，跳过已有结果并向后扫描，最多选K减primary数项。不要先取lexical Top4再去重：前4若都是已有结果，应继续扫描更后面的候选。
5. 普通代码元素按同一索引内 `symbol_id` 去重，不能把同文件不同函数合并。file节点额外按规范化相对文件路径去重；显式混合target下，文件与其成员仍是不同元素。lexical内部重复同样跳过。
6. 保留已有6项时只追加4项，不对两个来源的score混排，不替换primary。合并后rank按1..N重新编号，保留各来源原score/why及Hit字段；script仍为本次codegen脚本。
7. lexical无结果、有效候选耗尽、补齐分支失败或补齐后仍不足K，直接返回当前结果；补齐失败只写diagnostic，不将已成功的codegen主结果降级或丢弃。
8. 成功codegen的 `SearchResult.route` 仍是codegen；补齐是其显式子阶段，与“codegen失败整路降级lexical”区别记录。按来源记录primary和补齐项，避免将混合结果报告成纯codegen检索。

**用户已确认的语义判断规则：** 当 `judge=True` 且配置真实judge时，去重选出的新增lexical候选也做一次语义判断；将原始完整query作为criterion，沿用intent默认threshold=0.5，最多送审K减primary数项，复用当前query的judge/cache。判定后的候选按送审前lexical顺序追加，不按judge分数重排；被过滤后不足K直接返回，不重判primary、不继续从尾部取新候选。NullJudge时沿用既有“无语义judge可用”的行为并记录skip；默认judge=False不新增LLM调用。允许新增这一批付费判断是用户显式开启judge的行为，不计入代码生成修复次数。

示例：用户K=10、primary有6项；lexical最前3项与primary重复，继续向后选4个新元素，最终返回原6项+补齐4项。若只有2个新元素则返回8项；lexical失败返回原6项。补齐前后指标都必须可观察。

## 4. 第二步：统一多 K 评估

### 4.1 参数和调用次数

两套现有手动入口增加：

```python
SEARCH_LIMIT = 20
METRIC_CUTOFFS = (1, 5, 10, 20)
```

沿用用户已确认的手动调参方式，不增加配置文件或 CLI。shared helpers 的 `metric_cutoffs` 默认 `()`，保证既有直接调用不增加返回键。

- `SEARCH_LIMIT` 是单次搜索请求的最大结果数；`METRIC_CUTOFFS` 只用于评估该次结果列表的前缀。
- 新报告同时记录 `codegen_candidate_limit=20`。codegen评测的 `SEARCH_LIMIT` 不能超过20；显式较大的lexical/planned或CodeGraph预算不受codegen专属限制，但不能与预算20的实验直接混称相同预算。
- cutoffs 规范化为升序、去重后的正整数 tuple；拒绝 bool、非整数、零、负数。
- 空 tuple 表示禁用新增多 K 指标，原有指标仍计算。
- 非空时要求 `max(METRIC_CUTOFFS) <= SEARCH_LIMIT`；配置错误在 LLM、viewer、索引、子进程或报告写入前失败，不静默扩大搜索预算。
- 每个query/route仍只调用一次公开搜索。codegen内部最多执行一次lexical补齐；judge=True时最多再判一次补齐批次。`R@5` 是请求最大预算返回最终列表的前5项，不是重新请求limit=5的独立实验；不同K的计分不触发额外检索或付费调用。
- `SEARCH_LIMIT` 和规范化的 `metric_cutoffs` 同步写入 config、实时 meta 与离线 meta。

### 4.2 排名单位与公式

**K 的单位固定为原始返回列表中的代码元素（Hit）。** 按已有返回顺序取 `hits[:K]`，不依 score 字段跨引擎重新排序，不先按文件去重，不跳过不匹配类型或测试文件的 Hit 来补位。

设 `H_K` 是前 K 个 Hit；`G_f/G_fn/G_c` 为现有规则得到的有效文件/函数/类 gold：

```text
file_recall@K     = |unique_files(H_K) ∩ G_f| / |G_f|
function_recall@K = |matched_functions(H_K)| / |G_fn|
class_recall@K    = |matched_classes(H_K)| / |G_c|
mrr@K            = 1 / r，若前 K 项内首个命中 gold 文件的原始位置为 r；否则 0
```

- 每个前缀内同一文件、函数和类沿用现有去重及匹配规则；同文件多项仍占原始排名位置。
- 缺少函数/类 gold 时其 Recall 为 `None`，宏平均时不参与对应维度的分母。
- 成功但零 hits：有 gold 的维度为 `0.0`，无 gold 的维度为 `None`。
- 返回N<K时按补齐后的N项计算；计分层不再补元素、改变gold分母或将该点标成缺测。`R@10` 与 `R@20` 可能相等，这是如实反映补齐后仍underfill。
- 根级旧指标和 `query_plus_trace_answer` 旧指标继续对最终实际返回集合计分；成功codegen另外保存primary结果的同口径指标，便于分离lexical补齐的贡献，不额外运行旧代码。
- `trace_answer` 细项和跨 query 的 `trace_coverage` 不新增多 K 口径；候选答案仍不进入主 gold。

### 4.3 输出结构

每个成功 route 新增 `retrieval_stats`；该字段不依赖是否启用多 K 指标：

```json
{
  "retrieval_stats": {
    "budget_unit": "code_element",
    "requested_limit": 20,
    "primary_returned_count": 1,
    "backfill_count": 1,
    "returned_count": 2,
    "unique_file_count": 2,
    "fill_ratio": 0.1,
    "underfilled": true
  },
  "metrics": {
    "file_recall": 0.5,
    "at_k": {
      "1": {"file_recall": 0.5, "function_recall": null, "class_recall": null, "mrr": 1.0},
      "5": {"file_recall": 0.5, "function_recall": null, "class_recall": null, "mrr": 1.0},
      "10": {"file_recall": 0.5, "function_recall": null, "class_recall": null, "mrr": 1.0},
      "20": {"file_recall": 0.5, "function_recall": null, "class_recall": null, "mrr": 1.0}
    },
    "query_plus_trace_answer": {
      "at_k": {
        "1": {"file_recall": 0.5, "function_recall": null, "class_recall": null, "mrr": 1.0},
        "5": {"file_recall": 0.5, "function_recall": null, "class_recall": null, "mrr": 1.0},
        "10": {"file_recall": 0.5, "function_recall": null, "class_recall": null, "mrr": 1.0},
        "20": {"file_recall": 0.5, "function_recall": null, "class_recall": null, "mrr": 1.0}
      }
    }
  }
}
```

例中假设 trace 未增加 gold，因此 `query_plus_trace_answer.at_k` 与主组相同；实际始终按 `answer ∪ trace_answer` 独立计算。无额外 gold 时不凭空创造匹配。

`underfilled` 只表示补齐后 `returned_count < requested_limit`；不推测模型或索引错误。`primary_returned_count + backfill_count = returned_count`。lexical/planned/CodeGraph和整路降级结果的primary_count就是返回数，backfill_count为0。codegen的补齐来源来自typed supplementation，不通过分数或文件名反推。

每个成功codegen route另外保存以下字段（JSON只是格式示意，实际primary对象保留完整hits/metrics）：

- `retrieval_mode`：没有追加时为 `codegen`，有lexical追加时为 `codegen_with_lexical_backfill`。
- `supplementation`：`attempted`、`accepted_count`、`error`，以及 `relation_verified=false` 说明补齐是lexical近似。没有attempt时relation_verified为null；不宣称执行了原脚本关系。
- `primary`：含补齐前的 `hits`、相同口径的 `metrics`（包括主/augmented.at_k）。原始rank和score保留。无补齐时可复用已计算指标，不重复计算。
- 最终每个Hit保存 `source` 为 `codegen` 或 `lexical_backfill`。该字段只加在评估JSON中，运行期通过supplemented_symbol_ids判定，不改Hit公开字段。

`route_fidelity=true` 仍表示原请求codegen成功运行；混合使用需同时看retrieval_mode与补齐数量，不能只凭route_fidelity称为纯codegen表现。

`retrieval_stats` 的 `requested_limit` 必须为非 bool 的正整数；如果输入 hits 超过该上限则抛出 `ValueError`，交由现有 route 异常流程记录，不能静默截断或输出大于 1 的 fill_ratio。这里不重新定义公开 search 的零预算行为。

成功空列表记录 stats；异常 route 不伪造一次成功的零命中评测，不新增 metrics/stats；skipped query 仍跳过。CodeSense 降级的 stats 对应实际返回 hits，继续保留 `actual_route`、`route_fidelity` 和诊断。

### 4.4 共享接口与汇总

在 `evaluation/retrieval_metrics.py` 增量扩展并复用：

```python
normalise_metric_cutoffs(cutoffs: Sequence[int], *, limit: int) -> tuple[int, ...]
retrieval_stats(hits: Sequence[object], *, requested_limit: int,
                primary_count: int | None = None) -> dict[str, object]
score_query(hits, answers, candidate_answers, *, trace_answers=(),
            include_test_files: bool,
            metric_cutoffs: Sequence[int] = ()) -> tuple[dict[str, object], list[str]]
```

保留现有 `_score` 别名兼容和标签返回顺序。每组 gold 用递增前缀集合计算新增指标，避免为每个 K 重跑搜索；目标复杂度 `O(N + M log M)`（N 为返回项数，M 为 cutoffs 数；gold 归一化单独线性），不建立仓库级缓存。

`CodeGraphRunner(..., metric_cutoffs: Sequence[int] = ())` 构造函数接收参数；CodeSense 的 `_evaluate_query(..., metric_cutoffs: Sequence[int] = ())` 接收注入，入口只透传。

`primary_count=None` 表示没有补齐元数据、取最终返回数；非None时校验 `0 <= primary_count <= len(hits)`。补齐元数据只归CodeSense search/evaluator所有，共享计分函数不能调用搜索或LLM。

`evaluation/retrieval_report.py::summarize` 从成功结果中已有 `at_k` 聚合同名 K，不重算或修改旧报告：

```json
{
  "at_k": {
    "20": {
      "queries": 12, "function_queries": 7, "class_queries": 9,
      "file_recall": 0.6, "function_recall": 0.4, "class_recall": 0.5, "mrr": 0.3
    }
  },
  "retrieval_stats": {
    "queries": 12,
    "mean_returned_count": 12.0,
    "mean_primary_returned_count": 8.0,
    "mean_backfill_count": 4.0,
    "mean_unique_file_count": 8.0,
    "mean_fill_ratio": 0.6,
    "underfilled_queries": 7,
    "backfilled_queries": 4,
    "zero_hit_queries": 0
  }
}
```

数值仅演示字段；主组与 augmented 组分别宏平均，报告有效样本数。旧结果缺少新字段时不当作零参与新指标均值；完全无新字段时省略对应汇总块。异常仍计入既有 errors，降级结果继续进入既有端到端计分，不因策略不同而悄悄改变样本口径。不同报告比较须同时检查 query IDs、repo/base_commit、预算、cutoffs、有效样本与错误数。

成功codegen的summary另外提供 `primary` 指标块，复用既有主/augmented宏平均和at_k的口径，只统计实际保存primary的成功查询并写明有效样本数。不能把整路降级的lexical分数填成primary codegen分数。最终混合指标仍按原有端到端规则包含降级结果，便于同时观察可用性与原生搜索能力。

## 5. Viewer 与向后兼容

- `evaluation/live_results.py` 每条 route 展示“返回 N / 请求 K · 不同文件 F”，underfill 为中性状态说明。
- codegen卡片还显示“原始P项 + lexical补齐L项”，区分补齐与整路降级；最终Hit按source标明来源，保持原有gold/trace颜色语义。
- codegen增加可折叠的补齐前primary分数/结果，与最终主/augmented指标并列，不混入trace_answer的加分集合。
- 新增简表：K、File Recall、Function Recall、Class Recall、MRR。主答案与 augmented 分开，均标注“K 按代码元素计数”。
- route 汇总显示同样的均值与有效样本数，并显示返回数量、不同文件数量和 underfilled query 数。
- `evaluation/evaluation_viewer.py` 继续复用实时页面，只增量透传存在的 search_limit/metric_cutoffs；不得改用户当前 INPUT/PORT。
- 旧报告没有新块时不报错、不自动回算，隐藏该块或显示“旧报告未记录”；保留既有红绿 diff、F1、trace coverage。
- 未经过实际浏览器验证时，不把“HTML 含有字段”表述成“页面渲染已验证”。

## 6. 验收样例与边界

构造原始顺序：`A.java.run(method)`、`A.java.A(class)`、`B.java.work(method)`；文件 gold 为 A/B，函数 gold 为 B.work，类 gold 为 A.A。

| K | File Recall | Function Recall | Class Recall | MRR |
|---|---:|---:|---:|---:|
| 1 | 0.5 | 0.0 | 0.0 | 1.0 |
| 2 | 0.5 | 0.0 | 1.0 | 1.0 |
| 3 | 1.0 | 1.0 | 1.0 | 1.0 |
| 5 | 1.0 | 1.0 | 1.0 | 1.0 |

请求 5 返回 3 项：`returned_count=3`、`unique_file_count=2`、`fill_ratio=0.6`、`underfilled=true`。第二项不是第二个独立文件；重复文件不提前移除。另用首个 gold 位于 rank 3 的 fixture 验证 `MRR@2=0`、`MRR@3=1/3`。

codegen fixture要验证：generation和repair对K=5/K=10都固定预算20；脚本错误返回30项时runtime cap20；K=10、primary6项且lexical足够时保留原6顺序并追加4项；lexical重复项不占新增名额；只有2个新候选时返回8项；补齐失败保留6项。judge拒绝2个新增候选时返回8项，不再次取候选、不重判primary；默认judge=False不增加LLM调用。两套evaluator输入相同最终Hit/gold时新增指标块一致。

检查项：未知 K、空 cutoffs、缺失函数/类 gold、零 hits、旧报告、异常、降级、显式文件 target、重复文件、query+trace 去重、配置最大 K 超出请求预算、返回顺序与 rank 字段不一致时仍以原列表位置为准。

## 7. 审批事项与后续停点

本次审批覆盖：默认值统一20；codegen固定候选Top20；1..20的调用方K；按lexical顺序去重补齐；judge开启时仅判断新增候选一次；保留primary与最终指标；元素前缀而非独立文件TopK；默认四档cutoffs；旧指标与新字段/UI；暂不追溯重算旧报告。

实施中若需要改变以上任一项，或发现公共target/排序必须重写、共享未提交模块被其他任务改动而无法安全合并、CodeGraph协议与预期不一致，立即停下说明具体证据并讨论。尤其不能为了达到K项扩大hard target、伪造通过了脚本关系、重排挤掉primary、循环付费判断或隐去lexical来源。

完整实现后按仓库规范执行 ruff、格式检查、pytest；检索行为变化另执行 slow 测试并报告 skips。真实 benchmark 运行需在用户单独授权费用和输出路径后进行。文档审批本身不授权实现或 Git 提交。
