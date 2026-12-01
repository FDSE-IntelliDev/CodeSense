# 统一事件解析缓存与向后取证开发计划

> 状态 · 已审核并实施。已完成独立审查修复、离线回放和回归检查；
> 完整 pytest 中既有 CodeGraph 极短超时用例的环境波动单独记录于下文。
>
> 实施时使用 superpowers:executing-plans，按任务推进并核对验收结果。

**目标** 搜索候选与后续使用共享 trace 内事件缓存，从当前分片开始向后取证并自动生成正式样本。

**架构** 由 trace 级解析缓存保存与调用 ID 绑定的代码操作。搜索阶段和取证阶段调用同一入口，
通过候选来源、时间和符号关联形成答案。普通调用优先静态解析，复合搜索一次提取全部操作，
其他无法完整解析的使用调用由 LLM 单对兜底。

**技术栈** Python、现有 shell 静态解析、Java/Python 基线声明校验、现有模型接口、pytest 和 Ruff。

**Spec** [统一事件解析缓存与向后使用取证](../specs/2026-11-27-trace-event-evidence-cache-design.md)

## 全局约束

- 运行检查前激活 conda 的 codesearch 环境，密钥从环境变量读取。
- 参数由脚本顶部注入，共用现有 evaluation 包的实验流水线。
- 当前工作区存在其他改动，按文件和功能核对增量。测试调用 main 时显式设置 SOURCE，
  所有测试输入、输出和试跑产物使用临时目录或新的独立路径。
- 正式 JSONL 原子发布。只在完整功能实现后更新 CHANGELOG。
- 本阶段已获用户批准实施，不增加人工 review/decisions 环节。

## 代码职责与接口

| 文件 | 改动 |
|---|---|
| `evaluation/trace_evidence.py`，新增 | 统一记录、调用配对索引、trace 内缓存、单对操作抽取和按文件操作索引 |
| `evaluation/trace_commands.py` | 复用并扩展静态读取、搜索和编辑识别，返回已确认操作及解析完整性 |
| `evaluation/trace_search.py` | 搜索候选和使用匹配读取统一记录，基线校验及时间归属 |
| `evaluation/task_supervision.py` | 从当前片起向后取证，关联属于该片的搜索候选 |
| `evaluation/task_segmentation.py` | 分片输入输出聚焦已识别的搜索配对，移除返回后续使用事件的要求 |
| `evaluation/task_context.py` | 分别记录搜索分组和生成上下文，按审核确定的窗口补入邻近 assistant 说明 |
| `evaluation/query_mining.py` | 创建并注入每条 trace 的缓存，使用统一解析入口，补标纳入已匹配片外证据 |
| `scripts/mine_trace_queries.py` | 透传参数，汇总缓存、抽取和逐片失败原因 |
| `evaluation/README.md` 及旧 spec | 实施后说明现行流程和新文档，标明已被替换的取证规则 |

现行接口如下，模型记录与缓存定义集中在新增模块。

```python
class TraceEvidenceCache:
    def get(self, event_id: int) -> ParsedTraceEvent: ...
    def usages_after(self, file: str, event_id: int) -> tuple[CodeOperation, ...]: ...
```

`get` 的依赖由构造函数注入，包含 case、grounder、generator 和抽取 prompt 版本。
输出 `ParsedTraceEvent` 与 `ParsedCallEvidence`、`CodeOperation` 字段按 spec 定义。
`usages_after` 包含实际操作来源及时间信息，调用方继续核对搜索返回与并行顺序。

## 审查重点

- 同事件的多个并行调用与反序返回可能串配，必须逐调用保存来源。
- 缓存被片内筛选结果污染可能使另一个切片丢失证据，缓存只保存事件事实。
- 同一文件的较晚搜索覆盖较早来源会丢失答案，匹配保留多来源和符号范围。
- 编辑后的行号与基线不一致时可能误标，降为可验证的文件操作并按已有补标确认符号。
- 扫描片外证据后可能让 query 看到未来内容，标注输入与 query 已知事件继续分别校验。

## 任务 1 · 统一记录与缓存

**文件** 新增 `evaluation/trace_evidence.py`、
`tests/unit/evaluation/test_trace_evidence.py`，复用 `evaluation/models.py` 的基本类型。

- [x] 编写失败用例 `test_search_and_usage_share_one_cached_event`。搜索阶段 get 一次，
  三个片取证再次 get，断言抽取计数为 1，返回同一解析记录。
- [x] 增加空响应、失败响应、不同 trace 的同 event_id、并行反序返回及重复 ID 用例，
  明确断言每个配对至多调用模型一次，兄弟输出不进入彼此 prompt。
- [x] 运行 `pytest tests/unit/evaluation/test_trace_evidence.py`，确认新增行为尚未实现。
- [x] 定义三个记录类型，建立配对索引，落实 get 的命中、缺失、空与失败缓存。
- [x] 重跑同文件测试，确认通过。

## 任务 2 · 统一静态与 LLM 操作抽取

**文件** `evaluation/trace_evidence.py`、`evaluation/trace_commands.py`、
`evaluation/trace_search.py` 和对应单测。

- [x] 编写混合 grep、sed、Python 写文件的 fixture，返回同时包含 search、read、edit。
  断言搜索候选只选 search/enumerate，取证能复用 read/edit，整个配对只调用模型一次。
- [x] 用例覆盖静态完整解析、合法空结果、部分解析兜底、截断输出、失败后保留前段结果、
  引号中 &&、重复文件名、编辑后行号以及无效证据行范围。
- [x] 先运行新增用例确认失败，再实现 spec 中的单对 prompt、operations schema 与合并校验。
- [x] 将现有复合搜索候选解析接到 get，普通静态搜索结果也进入同一字典。
  保留文件、函数和类的基线核验。
- [x] 重跑 `pytest tests/unit/evaluation/test_trace_evidence.py tests/unit/evaluation/test_trace_search.py`。

## 任务 3 · 从当前片向后确认答案

**文件** `evaluation/task_supervision.py`、`evaluation/trace_search.py`、
`evaluation/query_mining.py` 与任务监督、query mining 单测。

- [x] 分片 prompt 只请求搜索配对的语义分组，增加只返回搜索调用和结果也可通过分片的用例。
- [x] 审核确定 query 邻近说明的窗口与预算后，覆盖搜索之间和搜索之后的 assistant 说明，
  分别记录 context_event_ids 与搜索来源事件，验证搜索后说明不进入搜索前事实依据。
- [x] 按 spec 的“Query 抽取 Prompt 构造”表组装七个区块，并逐项核对来源和时间约束。
- [x] 新增上下文只提取明确 agent 角色消息的文本。增加夹杂 tool/user/system 消息及
  assistant 同时携带工具调用的用例，断言扩充只带入 agent 文本，并按原事件编号去重。
- [x] 将现有“片外证据被排除”和“只归最近搜索”的测试按新契约改写，
  增加片外使用可确认、搜索前使用不能确认、并行兄弟不能确认、同文件不同函数分别确认用例。
- [x] 加入同一复合调用先搜索后读取的有序证据用例，以及顺序不明等待独立后续事件的用例。
- [x] 运行相关新用例确认失败，再移除 task 层对使用范围的 selected 截断，
  以每个候选返回时间向后查询 usages_after。候选来源仍由完整入片的搜索配对确定。
- [x] 用按文件的操作索引匹配多个搜索来源，保留每个任务的来源映射和使用事件。
  消除以最后片事件为上限的解析截断。
- [x] 切片级补标加入已匹配的片外证据。生成 query 与摘要使用搜索分组、独立组装的说明上下文、
  原 cutoff 和已发生前序摘要，断言片外标注证据不进入搜索前已知区。
- [x] 运行 `pytest tests/unit/evaluation/test_task_supervision.py tests/unit/evaluation/test_query_mining.py tests/unit/evaluation/test_semantic_trace_pipeline.py`。

## 任务 4 · 统计、文档与验收

**文件** `scripts/mine_trace_queries.py`、`evaluation/README.md`、旧 spec、
`CHANGELOG.md`、`tests/unit/test_mine_trace_queries_script.py`。

- [x] 增加入口回归，断言每对模型抽取只计一次，合法空、抽取失败、无候选和无后续使用可区分。
  断言 Open-SWE 和 TaskFlow 都直接写正式 JSONL，异常时保留既有输出。
- [x] 运行上述用例确认失败，实现运行汇总与 provenance。
- [x] 用 Open Library 事件 15 → 16 和后续使用做真实轨迹的离线回放，
  断言可生成基线符号答案且 query cutoff 合规。
- [x] 用现有 12 条 trace 和 85 个 episode 逐项对照，记录各阶段计数、缓存复用与样本去向。
  真实模型试跑使用独立输出路径，并与 fixture 回放分别记录。
- [x] 更新现行 README、旧 spec 的适用状态与 CHANGELOG，说明缓存、取证范围和当前限制。
- [x] 在 codesearch 环境执行 `ruff check .`、`ruff format --check .` 和 `pytest`。
  检查输出文件校验和及 git diff，记录实际失败、环境限制和未验证项。

## 交付审核材料

实现完成后提供实际 pipeline、各阶段调用数与逐片去向，展示一个通过片外证据恢复的样本，
以及一个因时间或证据不足被保留为候选的样本。模型费用和产出变化以实际试跑为准。


## 实施结果

已完成四项开发任务。验证计数、12 条轨迹的逐项去向、独立审查修复与未验证项见
[实施与验证记录](2026-11-27-trace-event-evidence-cache-validation.md)。

- [ ] 可选真实模型试跑：本次未执行，未发送轨迹到外部模型服务。回放响应不作为实际 query 质量结论。

验证命令已执行；完整 pytest 的既有 CodeGraph 0.3 秒超时失败保留并单独报告，没有将其视为通过。
