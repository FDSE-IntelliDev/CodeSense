# Open-SWE Java Trace 搜索任务分片 Benchmark 设计

> 状态：已实现首版；真实 trace 的任务边界与 query/gold 质量待扩大样本审核
>
> 日期：2026-10-15
>
> 范围：把一个搜索命令对应一条 query，改为一个独立搜索任务对应一条 query；复用已有的搜索结果监督和 Java AST 函数接地。

## 1. 目标与判断标准

现有 pipeline 在每个 `find/grep/rg` 搜索 episode 后生成一条 query。同一调查目标可能被拆成若干容易通过关键词或代码图完成的小问题；单条 query 的耗时和答案也无法代表完成整个搜索任务的成本。这个设计把一次 trace 中的多个**独立语义搜索任务**作为 benchmark 单元。

成功的结果应满足：

1. 一条 resolved 的 Java trace 可产生零到多条任务，每个任务只产生一条简短的英文语义 query。
2. 同一任务内的多次搜索、工具结果、精确读取和后续分析能共同支持文件级及函数级答案；不同任务不互借使用证据。
3. LLM 负责选取任务相关 event 和改写 query；程序从工具结果、后续使用、base-commit Java AST 确定 `answer` 与 `candidate_answers`。
4. 一条 benchmark 记录代表一个完整搜索任务。对 CodeSense 的直接评测只调用一次 `Project.search`，保留该调用的准确率与耗时。
5. 旧命令级 JSONL 仍可由 evaluator 读取，任务级 JSONL 增加可审计的分片元数据。

这里只改变 benchmark 的构造与报告，不改变 CodeSense 的索引或搜索实现。任务级 benchmark 与既有命令级 benchmark 应使用不同输出文件及 `strategy`，避免混合后误读平均分。

## 2. 已确定的输入和产物

输入沿用 `Open-SWE-Traces` adapter：只处理 `resolved == 1` 的 Java trace；`TraceCase` 保留原始 issue、`TraceEvent.index`、`base_commit` 和最终 trace 答案。只使用生产 Java 文件作为主 gold；测试文件和 patch 新增文件不进入主 gold。`reference_patch` 不进入两次 LLM prompt，也不作为过程搜索的 gold。

产物保持一行一个 `PreparedQuery` 的 JSONL。每行继续包含 `query`、`answer`、`candidate_answers`、`trace_answer`、`usage_evidence`、`source_events` 和 `base_commit`；新增：

```json
{
  "query_id": "trajectory-123:task:0",
  "strategy": "trace-task-generated",
  "segment_event_indices": [10, 11, 14, 15, 18],
  "segment_summary": "定位连接池配置如何影响连接复用顺序"
}
```

`segment_event_indices` 是原始 `TraceEvent.index`，按时间升序、去重；可以是稀疏列表，不要求连续。`source_event_indices` 记录该组中非 tool 的 event，`result_event_indices` 记录该组中的 tool event；viewer 用新字段展示完整片段。`source_events` 继续保存完整原 trace，供审计，但第二次 LLM 只能看到所选 event。`trace_answer` 继续是整条 trace 共享的辅助答案，不混入片段的主 gold。

## 3. 两次 LLM 调用

### 3.1 第一次：完整 trace 的任务抽取

每条 trace 调用一次 LLM。prompt 包含 issue 和按原始顺序呈现的全部 assistant/tool event，明确标出 event ID、role、工具调用及对应输出；system/user event 不进入 prompt。沿用现有每段文本最多 4000 字符的裁剪方式，但**不得丢弃整条 event 或改动 ID**。程序仍保留未经裁剪的原始 event 用于答案构造。首次 demo 将 prompt 总长度上限设为 200000 字符，由入口传入；超限时记录 `trace_too_large`，不静默取前半段生成任务。

第一次只返回任务集合，不输出 query、文件或函数答案：

```json
{
  "tasks": [
    {
      "event_ids": [10, 11, 14, 15, 18],
      "summary": "定位连接池配置如何影响连接复用顺序"
    },
    {
      "event_ids": [25, 26, 29, 30],
      "summary": "定位负载均衡选择逻辑及其调用位置"
    }
  ]
}
```

`summary` 是一句任务概括，用于界定片段和人工 review；它不是最终 query。一个任务应覆盖能够共同回答一个代码搜索目标的动作及证据，不能仅因工具调用次数增加而拆分。不同目标可以来自同一 issue。与搜索无关的构建、测试和日志事件无需入组，最终 `finish` 回答不入组。

同一搜索调用及其关联工具结果属于同一个任务；同一搜索调用不能被分配给多个任务。读取或分析 event 只有在确实服务于多个任务时才允许共享。多个工具调用落在同一 assistant event 时，先用现有 `tool_call_id` 与被选 tool 结果确定调用归属；无法区分时跳过歧义任务，不猜测。任务输出按组内第一条搜索动作的原始顺序排序；稳定 `query_id` 用排序后的零起始任务序号。

### 3.2 第二次：逐任务生成 query

对每个通过结构与答案门禁的任务分别调用一次 LLM。prompt 输入是**原始 issue + 该任务所选 event 的内容**；不得重新传入整条 trace、其他任务的 event、`reference_patch` 或独立存储的 `trace_answer`。可以附上该任务 `summary` 帮助说明分片边界，但 query 必须根据 issue 和实际所选 event 生成，不能简单复制 summary。

输出复用现有 `GeneratedQuery` 契约：`status`、`query`、`reason`、`anchor_terms`、`semantic_constraints`。沿用当前的简短英文、行为/状态/故障/性能约束、允许精确代码锚点、拒绝纯文件名查找和 shell 命令等规则。所选片段可能包含搜索结果与后续读取，因此 prompt 要给 event 标明“搜索动作 / 工具结果 / 后续使用”，要求 query 表达任务目标，不复述后来找到的答案路径、函数声明、补丁或测试结果。若模型返回无效或非语义 query，只跳过该任务。

现有 `build_prompt()` 仅使用搜索前推理和当次搜索动作；任务版另建 prompt 入口，保留旧接口与旧行为，避免让命令级评测悄然改变。

## 4. 确定性校验与片段级答案

第一阶段结果先做结构校验：JSON 形状、非空 `event_ids`、ID 唯一且存在、角色仅为 assistant/tool、至少一个可识别的搜索调用、被选搜索调用及其结果可绑定、任务不含最终 `finish` event。每项失败记录明确原因；一个任务失败不丢弃其他任务。LLM 的 `summary` 不参与 gold 判断。

搜索识别与结果解析仍使用 `find_search_episodes()`、`parse_episode_candidates()`。每个任务的候选集是其所属搜索调用返回的生产 Java 文件的并集；同一路径去重，函数名仅来自已确认的函数证据。主答案门禁沿用现有规则：文件必须在搜索之后被 Agent 确实使用；函数必须满足“搜索返回文件 → 片段内后续精确读取 → base-commit AST callable → 片段内更晚的独立使用确认 → base-commit 函数存在”。单函数读取也不能自证。无足够函数证据时保留文件级答案。

证据归属必须同时满足：

- 搜索 producer 属于当前任务；读取、确认或编辑 event 也被选入当前任务；两者保持真实时间顺序。
- 在**完整原始 trace** 上判断同一文件的最近搜索 producer；即使较新的 producer 不属于当前任务，也不能把它之后的使用回填给旧任务。
- 一个函数的精确读取和更晚的确认 event 都在任务内。其他任务的读取、搜索和最终 `finish` 回答不能确认该任务的函数 gold。
- 没有主 gold 的任务不调用第二次 LLM，也不输出可评分记录；未使用的搜索结果保留为 `candidate_answers`，不视作负例。

实现时可复用 `FunctionGrounder` 和现有 `UsageEvidence` 规则；片段监督需要接收允许的 event ID 集，同时仍扫描完整 trace 以保留 producer 顺序。不可简单把原始 `case.events` 过滤为所选 event 后再调用旧 supervision：那会漏掉片段外的新 producer，错误奖励旧搜索。

## 5. 评测与耗时口径

一行任务级记录由 evaluator 对每个 route 执行一次 `Project.search(query, limit=20)`。主指标沿用 `file_recall@20`、`observed_file_precision@20`、有函数 gold 时的 `function_recall@20` / `function_precision@20`；`trace_answer` 继续单列统计。`candidate_answers` 命中仍只标记，不加入主 Recall 分母。

每条任务、每个 route 记录：请求的 route、实际 route、`result.elapsed`、围绕完整 `Project.search` 调用的 wall-clock 耗时，以及成功/错误；抛异常的调用也记录 wall-clock 耗时但不进入完成任务的分布。报告按请求 route 汇总有效任务的耗时分布和准确率，同时给出仅包含 faithful route 的耗时分布；fallback 单独计数，不把降级到 lexical 的结果说成原 route 的性能。耗时分布采用均值、中位数和 nearest-rank P95，空样本为 `null`。索引下载、构建和首次项目打开不计入在线任务耗时，另记离线成本；运行前应预热/复用同一索引并固定 repo revision、模型与环境。

未来若比较关键词搜索或 CodeGraph：直接检索轨道给所有系统同一条语义 query、每系统一次搜索；完整任务轨道允许各系统拆解，但必须累计同任务的所有检索调用次数和端到端耗时，并使用相同的答案与预算。当前实现计划只覆盖 CodeSense 的一次查询轨道；不根据未实现的 baseline 宣称速度优势。

## 6. 失败、审计与质量验收

- 首次 LLM 无响应、JSON 无法解析或无有效任务：该 trace 不产出记录，汇总原因；不自动修复或无限重试。
- 单任务事件不完整、调用结果歧义、无候选/无 gold、第二次 LLM 输出无效：只跳过该任务。
- base commit 缺失或仓库不可用：保留现有文件级监督的退化策略，但不伪造函数 gold；输出中标注原因。
- provenance 记录两次 prompt 版本、模型、分片原始输出、任务 summary、选择的 event ID 和 query 生成原因；不保存密钥。
- viewer 按 trace 展开多个任务，展示 summary、所选 event、query、gold、candidate 和 usage evidence；每条记录仍可回看完整原 trace。

人工质量审核至少抽查：同一目标是否合并、不同目标是否分开；query 与片段 gold 是否语义一致；函数 gold 是否有完整证据链；片段外事件是否误入 query 或 gold；任务级耗时是否只覆盖一次在线搜索。记录有效 trace/任务数、平均每任务搜索调用数、文件/函数 gold 覆盖率及跳过原因，与现有命令级样本并列展示，不直接混算两种 benchmark 的分数。

## 7. 实现边界

现有 `evaluation/` 是 benchmark 的实现包；新的分片解析与校验放在该包内，入口 `scripts/mine_trace_queries.py` 只负责参数与流水线调用。`evaluation/query_mining.py` 保留旧命令级 API，新增任务级编排；`evaluation/trace_search.py` 增加片段证据约束；`evaluation/models.py` 扩展 JSONL 字段；viewer 和 evaluator 只适配新记录，不改变 CodeSense 搜索算法。

本阶段不做 LLM 对答案的二次判分、语义相似度去重、query 人工筛选、agentic baseline 控制器或 trace 中 shell 命令执行。
