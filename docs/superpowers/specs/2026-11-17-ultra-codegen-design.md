# Ultra-codegen 独立搜索策略

状态：用户已批准，已按配套 plan 实现并完成离线验证及独立审查；尚未运行真实模型/benchmark。日期：2026-11-17。

## 目标与已确认决策

- 新增独立 route `ultra-codegen`，不是改变 codegen 行为的开关。
- lexical、planned、codegen、ultra-codegen 可在同一轮评估中分别调用、分别保存结果。
- ultra-codegen 在生成脚本前，额外调用一次现有 QueryUnderstanding；将结构化结果与原始 query 一起输入脚本生成模型。
- understanding 在现有有限修复后仍失败，退回普通 codegen；普通 codegen 再失败时，沿用现有 lexical 降级。
- 原三条策略的默认行为、prompt 与搜索算法不变；不改索引、算子、统计规划架构。

## 方案选择

推荐采用独立 route + 共用 runner：`codegen` 和 `ultra-codegen` 都调用现有 `_codegen`；由 search 的分发准备阶段，仅为 ultra-codegen 获取 understanding 并注入。独立策略不要求复制执行器，也不要求新增 `_ultra_codegen` 函数。

用户已确认此复用边界、四个公开 route，以及 understanding 失败退回普通 codegen。

不采用“codegen 开关切换”：无法清晰并列评估四条策略，违背用户要求。
不采用完整复制 codegen：容易导致修复、intent、Top20 和补齐语义漂移。
不执行 planned 的 build_spec / plan 后再生成脚本：本次只评估结构化理解对脚本生成的增益，不混入第二种规划器。

另一种可行方案是新增很薄的 `_ultra_codegen` 包装 `_codegen`。但现有 runner 只返回 `(Frag, script, notes, route_target)`，没有 actual_route；包装内部退回 codegen 时，还需要额外结果类型、控制异常或修改返回协议才能准确告知上层。当前只增加一个前置阶段，无须为此扩大所有 runner 的接口。

## 具体复用边界

| 现有实现 | 设计处理 | 不做的事情 |
| --- | --- | --- |
| Project.vocabulary / representative_vocabulary | 原样复用重复词过滤、DF 排序、数量上限和缓存 | 不重新扫描索引、不构建另一份词表 |
| `_planned` 开头的 understanding 片段 | 提取私有 `_understand_query` helper，供 planned 与 ultra 共用 | 不调用完整 `_planned`，不执行其检索 |
| QueryUnderstanding / QueryUnderstandingResult | 原样复用 prompt、schema、Pydantic 校验及有界纠错 | 不新增抽取 schema，不复制 LLM 请求代码 |
| `_planned` 的 build_spec / plan / execution.run | 保持只属于 planned | 不把统计计划强加给 ultra 的脚本生成 |
| `_codegen` | 增加可选 understanding 入参，整个执行链共享 | 不新增第二份 normalization、validate、repair、run_script |
| ScriptGenerator.generate / repair | 共用 prompt 组装 helper，按需附加同一份结构化 JSON | 不创建 UltraScriptGenerator 或复制算子 prompt |
| search 公共收尾 / `_backfill_codegen` | 将 codegen 家族判断扩展至两个 route | 不新增另一套 target、judge、排名或补齐 |
| evaluator 的 routes 循环 / viewer 动态 routes | 增加第四个 route 配置并沿用循环 | 不单独运行另一套 evaluator，不重算一套评分 |

### Understanding helper

`_understand_query(query, project, vocabulary, llm, progress, *, route)` 只封装现有词表截取、QueryUnderstanding 调用和阶段日志/耗时。可返回 understanding 与该次阶段元数据；这不是新的执行计划。

planned 用它替换当前开头的重复片段，之后的 target 解析、build_spec、plan、执行、失败处理全部保持原逻辑。helper 要保留现有 `planned.understand.*` 事件；ultra 使用自己的阶段身份。实际 LLM 调用、schema 修复仍在 QueryUnderstanding 内部。

### 分发准备而非新执行器

以下仅描述控制流，不是实施代码：

```text
search(requested_route)
  保留现有 started / target / judge 初始化
  无 LLM：按现有规则直接 lexical，不尝试额外请求
  若 requested_route == ultra-codegen：
    outcome = 共用 understanding helper
    成功：actual_route = ultra-codegen，保留结构化结果和 target hint
    失败：actual_route = codegen，保留阶段耗时与降级说明
  分发 runner：
    lexical      → _lexical
    planned      → _planned
    codegen      → _codegen(不附加 understanding)
    ultra-codegen→ _codegen(附加有效 understanding)
  共用异常处理、公共收尾和 SearchResult 构造
```

准备阶段只为 ultra 增加一次理解；不是暴露 `enable_ultra` 参数。understanding 已失败时不再调用理解 helper，直接进入普通 codegen 的一次生成/有限静态修复流程。理解调用本身抛错也在这一阶段转为 codegen 降级，不能意外被外层通用异常直接送到 lexical。

### 最小接口调整

- `_codegen(..., *, max_repairs=1, understanding=None)`：增加内部上下文参数，保留四元组返回协议和现有执行顺序。
- `ScriptGenerator.generate(..., understanding=None)` / `repair(..., understanding=None)`：支持同一类型的上下文；抽出私有 prompt builder 消除当前 generate/repair 内的格式化重复。
- 未传 understanding 时，应产生与现有普通 codegen 相同的 prompt，不增加空 JSON、额外指令或改变原有约束。
- SearchResult 可增加一个默认 None 的可选 understanding 阶段记录，保存 status、elapsed、成功时的结构化 result 和失败说明；旧调用方/旧报告不需要提供该字段。本轮不引入通用 workflow、策略注册框架或新的 LLM 配置层。
- 公共入口仍只通过 `route="ultra-codegen"` 选择策略。`Project.search` 已透传 route，无需复制它。

## 执行链

1. QueryUnderstanding 使用与 planned 相同的代表性项目词表、Pydantic schema 和有界修复机制；本策略独立调用，不直接复用本轮 planned 的抽取结果。
2. 成功后将 QueryUnderstandingResult 序列化为 JSON，以附加上下文传给 ScriptGenerator；同时保留原始 query、算子契约和已有生成约束，不额外把项目词表放进脚本生成 prompt。
3. units / terms / relations / annotations / criterion 是搜索提议，不变成强制命中或强制硬交集；脚本仍负责决定检索和组合方式。沿用现有运行期接地，不新增“抽取词必须在词表”的硬限制。
4. target 继续由公共流程执行硬约束：调用方显式 target 优先，否则使用 understanding.targets，包括明确的空列表语义。脚本失败后的 lexical 降级也应保留已解析的有效 target。
5. 脚本生成与静态修复使用同一份 understanding；执行前保留 AST normalization 和签名检查，执行开始后不盲目重试。
6. 复用公共 target、可选 intent 兜底、排名与补齐：候选预算 Top20，调用方 limit ≤ 20，不足 K 按相同 target 用 lexical 去重追加；judge 开启时判断新增候选一次，过滤后不循环补齐。

understanding 的 target hint 与调用方 requested_target 分开保存，不能把模型判断冒充调用方显式参数。脚本抛错时，复用外层 codegen 失败处理，但 fallback target 在未显式指定时读取该 hint；成功的空 targets 也必须保留，而不是重新触发 query 文本猜测。

普通 codegen 不传 understanding，保持原 prompt 和正常的一轮生成请求。默认复用当前 LlmConfig，不为本次新建第二套模型配置源。

## 四策略评估与降级身份

评估入口可设置 `ROUTES = ("lexical", "planned", "codegen", "ultra-codegen")`，同一 query 产生四个独立条目；ultra-codegen 失败不覆盖本轮独立 codegen 条目，也不借用其已生成脚本或结果。

- 完整成功：请求键 ultra-codegen，actual_route 为 ultra-codegen，route_fidelity 为 true。
- understanding 失败、普通 codegen 成功：请求键仍是 ultra-codegen，actual_route 为 codegen，route_fidelity 为 false。
- 最终 lexical 降级：actual_route 为 lexical，route_fidelity 为 false。

沿用当前 evaluator 的行为：降级结果仍计算检索指标，检索质量与 route fidelity 分开，不把退回 codegen 算成 ultra-codegen 完整执行成功。

成功/失败记录保留 script、notes、understanding 状态与成功时的结构化内容、分阶段耗时及降级原因；elapsed 包含本请求全部理解、修复、生成和搜索耗时。viewer 在第四条 route 下展示这些信息；原补齐前 primary 与最终指标均需保留。

当前 evaluator 已始终计算降级结果指标，并用 actual_route / route_fidelity 分开表达身份，直接复用此语义。需要同步的代码不是评分公式，而是现有 `result.route == "codegen"` 下的 primary / supplementation / source 序列化，以及只检查 codegen 的预算前置校验。viewer 的 route 展示本身是动态的，只需增加可选 understanding 详情，不写死四个面板。

## 需要同步但不能复制的边界

- ROUTES 注册、CLI choices/help；API 默认 route 仍是 codegen，评估脚本可默认并列运行四条。
- 对两个脚本型 route 使用同一组判断：limit 校验、max_codegen_repairs、lexical 补齐，以及 evaluator 的 primary / supplementation 记录；避免仅新增 route 名却漏掉公共行为。
- 生成/修复均携带同一份 understanding；脚本执行后失败只走既有降级，不再额外调用普通 codegen 重试一轮。
- 单条 ultra 请求的阶段记录在降级后仍保留，普通 codegen 的独立评估记录不受影响。
- ultra 正常为两次 LLM 阶段（修复会额外调用），普通 codegen 正常仍只有生成一次；不能把 ultra 已执行过的 understanding 时间从 elapsed 扣除。

## 范围与验收

- route 注册、Project/CLI 可选项和帮助、生成及修复上下文、搜索公共 codegen 家族逻辑、评估四策略与 viewer 记录、相关文档和测试。
- 不修改既有三条策略输出语义；不增加新算子、模型配置文件或索引变更。
- 覆盖：四条独立结果；普通 codegen prompt 不变；ultra 两阶段上下文；修复保留 understanding；理解失败到 codegen、再到 lexical；target 优先级及空 target；预算、intent、补齐、诊断和耗时；旧报告兼容。
- 只用 stub / fake 模型做默认回归；未另获授权不调用付费模型或完整 benchmark。离线测试不能证明召回提升。
- 不确定的实现细节留待审批后 plan 细化；不自动 commit/push。
