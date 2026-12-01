# 逐切片生成语义检索 Query 与前序上下文

> 状态 · 已审核
>
> 日期 · 2026-11-26
>
> 更新 · 事件解析、片外使用取证和 query 邻近上下文已由
> [2026-11-27 设计](2026-11-27-trace-event-evidence-cache-design.md)替换。
> 本文保留为原版本记录；当前脚本无需人工 review 或 decisions。

## 目标

Open-SWE 和 TaskFlow 共用 `mine_task_queries()`。一条成功轨迹先拆成搜索任务，
再为每个切片校验答案，最后逐片生成 query 和供后续切片使用的简短摘要。
每个符合条件的切片直接导出一条正式样本，query 通过原 `task_index` 关联该切片的答案。

Query 应表达 agent 在**当前搜索任务开始时**能够提出的功能、行为或设计问题。
首个切片根据 issue 与初始探索提问。后续切片可接续此前已经获得的信息，
仍应提出用于发现一组候选代码的语义问题。

## 流程

```text
成功轨迹
  → 静态识别搜索调用并配对工具返回
  → 按搜索意图切分并校验事件
  → 抽取候选（普通命令静态解析，复合搜索逐对交给 LLM）
  → 以片内后续证据和基线源码校验答案
  → 批量补标仍缺符号的切片
  → 按首次搜索时间逐片生成 query 和摘要
  → 写出符合条件的 PreparedQuery
```

分段和答案校验沿用现有调用。TaskFlow 从已关联的单文件 `TraceCase` JSONL 读入，
Open-SWE 从原有轨迹 JSONL 读入。每条记录以 `repo` 和 `base_commit` 定位基线。

- 搜索结果提供文件或位置候选，同一切片内的后续使用证据决定哪些文件进入 `answer`。
  函数和类经基线声明校验。缺少后续证据的文件留在 `candidate_answers`。
- 无确认文件的切片记 `no_task_gold`。有确认文件但缺少任何有效函数或类时，
  批量调用现有 LLM 补标，只允许抽取已确认文件中的符号。仍无法验证时记 `no_symbol_gold`。
- 逐片阶段以通过分段校验的原始切片顺序处理。同一 trace 内按首个搜索动作排序，
  并行搜索允许多个切片共享同一个截止点。人为排序只决定调用顺序，已发生的信息由事件编号决定。
- 缺少答案的切片可为后续切片产生摘要。若整条 trace 没有通过答案校验的切片，
  或已经处理完最后一个通过答案校验的切片，停止生成，以节省模型调用。

## 复合搜索结果抽取

程序静态识别未被引用的 shell `&&`，并检查各子命令是否命中白名单。整条工具调用沿用
原始 ID 和工具返回。引号内的 `&&` 不触发逐对抽取。`cd <目录> && grep ...` 中的
`&&` 属于 shell 运算符，按复合调用处理。

分片通过结构校验后，每个参与答案归属的复合搜索配对调用模型一次，同一轨迹内复用抽取结果。
唯一的动态输入是 `tool_call` 和 `tool_output`。模型抽取可从输出确认的搜索命中或文件枚举，
将能够归属的函数和类归到相应文件。独立阅读命令打印的源码不构成搜索命中。

```json
{"results":[{"file":"path/to/source.py","functions":["function_name"],"classes":[]}]}
```

所有字段都以程序验证为准。文件路径须归入基线工作区，通过生产源码与存在性检验，并与
输出中的路径一致。输出省略路径时，使用能在唯一显式搜索目标的基线中匹配的带行号命中。
符号须出现在该条工具输出中并在基线文件声明中存在。候选进入既有的后续使用校验，
同一切片内仍需有证据才能将候选升级为答案。合法空响应提供零个候选。无效响应记录
`invalid_compound_results`，继续处理同轨迹的其他调用。缺少符号的已确认文件仍由现有的切片级补标处理。

## 输入与模型输出

每个切片的一次调用包含三个区块。Issue 使用实际交付给 agent 的文本。
前序上下文注入通过时间校验的摘要条目。当前切片提供搜索前说明、搜索动作及后续证据，
按 `first_search_event_index` 标注各事件的时间位置。

| 区块 | 使用规则 |
|---|---|
| Issue 和可知上下文 | 用于写 query。包括当前切片搜索前可见的 agent 说明和已经发生的前序摘要。 |
| 当前切片的搜索动作与后续证据 | 帮助识别这次搜索的意图，并整理当前切片的摘要。 |
| 答案 | 静态证据和补标流程已经确定 `answer`。它随正式输出保存。 |

Query 使用简洁英文，表达尚待调查的行为、职责、协作或非功能关注点。Query 本身应足够
独立，能理解「查的是哪项行为」。前序已经获得的信息可作为背景，路径、命令、精确符号和
修复方案继续按现有语义规则处理。Query 的理由需要说明当时为何值得查，程序检查它引用的
事件是否属于前序摘要或当前切片搜索前已呈现的上下文。

模型输出沿用现有 query 字段，并增加下面的结构。示例为虚构的切片。

```json
{
  "task_index": 2,
  "status": "valid",
  "query": "How do direct and batched writes handle failures when sending documents to the search index?",
  "reason": "The issue reports failed writes, and the earlier investigation identified two write paths.",
  "anchor_terms": ["search index", "direct writes", "batched writes"],
  "semantic_constraints": ["failure behavior across both write paths"],
  "query_basis_event_ids": [14],
  "actions": [
    {
      "text": "Compared the two write paths to understand how each handles request failure.",
      "event_ids": [25, 26]
    }
  ],
  "findings": [
    {
      "text": "The investigation confirmed that the batch update path retries some failed requests.",
      "event_ids": [29, 31]
    }
  ],
  "open_questions": []
}
```

| 字段 | 填写规则 |
|---|---|
| `actions` | 必填数组。记录已经发生的搜索、阅读和有意义的调查动作。原轨迹给出动机时一并记录。 |
| `findings` | 必填数组。记录 agent 已确认的观察或结论，保留适用条件和不确定性。需要工具结果支持时引用对应事件。 |
| `open_questions` | 可选数组。记录 agent 当时表达的未决疑问。缺省按空数组处理。 |
| `query_basis_event_ids` | 支持提出当前 query 的事件 ID。只根据 issue 即可提出时可为空。 |

每条摘要只表达一项事实或行动，带至少一个原始事件 ID。所有证据 ID 必须属于
当前切片实际渲染给模型的事件。若一项结论需要两条消息支持，要同时引用这两条消息。
响应中的 `task_index` 须与当前切片一致。
`status="context_only"` 用于缺少有效答案的切片，只要求输出摘要。
`status="invalid trace"` 允许有答案的切片放弃生成 query，仍可输出有效摘要。

摘要取材优先使用 agent 消息。Open-SWE 利用原始轨迹的 `assistant.content`、
`reasoning_content` 和 `think.arguments.thought`，再去掉重复内容。
TaskFlow 使用已规范化到 `TraceEvent.text` 的 `commentary`。相关工具调用用来核对发生了
什么，一小段工具结果可以给 agent 的判断提供证据。提取时保留原始事件 ID 和并行调用归属。

## 时间约束与预算

程序使用分段校验阶段已经配对的搜索动作确定每个切片的 `first_search_event_index`。
处理切片 (T) 时，一条前序摘要只有在**全部证据事件的编号都严格小于**这个截止点时，
才可以进入 (T) 的已知上下文。同一事件中的并行调用彼此看不到对方的返回。

| 时间 | 轨迹内容 | 切片 3 开始时能否使用 |
|---|---|---|
| 20 | 切片 2 发起搜索 | 可以解释前面在查什么 |
| 25 | 切片 3 首次搜索 | 当前截止点 |
| 28 | 切片 2 完成阅读并得到结论 | 该结论在切片 3 的截止点之后 |

所有有效摘要保存在当前 trace 的内存状态中。切片 3 尚不能使用的事件 28，
仍可在更晚的切片中使用。前序信息过长时先去重，再按配置的总字符预算优先保留
邻近的关键发现、未决疑问及其关联动作，最终按原时间顺序渲染。证据编号和丢弃数量写入日志，
可检查实际进入 prompt 的信息。

前序摘要和 `query_basis_event_ids` 都有程序可检查的时间门禁。同一次调用仍会看到
当前切片的后续观察，以便生成摘要。当前 query 是否从这些观察中推断了答案，
需要通过 prompt 约束和生成质量验收来检查。若将「模型不可见当前搜索的后续信息」设为
硬要求，可另行评估分开调用摘要和 query 的方案。

## 失败处理与产物

- 模型响应整体无法解析时，记该切片的失败原因，后续切片沿用此前有效摘要。
- 单独一条摘要的文字或证据编号无效时，只丢弃该条。Query 的来源引用或语义校验失败时，
  跳过该 query，仍保存同一响应中校验通过的摘要。
- 每个切片最多写一条正式记录。只有 `answer` 包含至少一个已验证函数或类且 query 有效时，
  才能写入 `PreparedQuery`。保留 `trace_answer`、`candidate_answers` 和 `usage_evidence`。
- 正式记录在 `provenance` 中保存此次生成的 cutoff、实际送入的前序摘要及其证据 ID、
  当前切片摘要、`query_basis_event_ids`、模型与 prompt 版本，以及原有答案来源。
  未产出正式记录的切片仍在运行统计中保留失败原因。
- Open-SWE 和 TaskFlow 共用逐片路径，自动校验，并在一批运行成功后发布正式 JSONL。
  脚本顶部继续分别手填两个数据源的输入、数量和输出。试跑时使用独立的输出文件。

按每条 trace 计算，分段调用一次，每个参与校验的复合搜索调用与返回单独抽取一次，
LLM 补标按需批量调用一次，query 与摘要阶段每个处理的切片调用一次。同一 trace 内按顺序执行，
独立 trace 可以在外部并行。验收记录各阶段调用数、通过校验的切片数、样本产出和失败分布。

## 代码改动位置

| 位置 | 拟改内容 |
|---|---|
| `evaluation/task_segmentation.py` | 直接保留已校验切片的首个搜索事件编号，供生成和审计使用。 |
| `evaluation/query_mining.py` | 复用分段、监督和批量补标，为每条 trace 按序组装上下文、校验模型结果，并构造正式样本。 |
| `evaluation/trace_adapters/open_swe_traces.py` | 按原事件编号提供已记录的 agent 消息。TaskFlow 复用已准备 JSONL 中的可见说明。 |
| `scripts/mine_trace_queries.py` | 两个数据源走同一生成路径，继续通过顶部参数配置并直接写正式 JSONL。 |

## 验收

1. 构造三个交叠切片。切片 3 能看到事件 20 的操作，事件 28 的结论到更晚的切片才能出现。
   两个切片在同一助手事件并行搜索时，交叉返回不能进入对方的已知上下文。
2. 答案不足的前序切片可以影响后来问题，但只产生摘要。畸形响应、越界证据或无效 query
   不影响后续有效切片，也不产生错误的正式样本。
3. 核对两个数据源的 agent 消息输入。Open-SWE 的 `reasoning_content` 与 `think` 能保留，
   TaskFlow 的 `commentary` 可用。重复或过长的前序信息按预算处理，并保留原事件 ID。
4. 实际跑两个来源的小样本。抽查逐片 prompt、先前已知信息、query 与基线符号的一致性，
   至少展示一个能利用前序发现提出的大颗粒度 query。正式 JSONL 可用现有 viewer 打开。
5. 在 `codesearch` 环境执行 Ruff 和 pytest。记录每阶段模型调用数、输出样本数及跳过原因。
