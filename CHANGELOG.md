# CodeSense Changelog

## 2026-12-14 — 候选池审计加固、五桶损失分解与固定文件槽位同文件函数选池实验

- **G0 核验加固与线上/离线 A0 统一**：`codesense/search.py` 抽离共享 `collect_pool_suffix()` 供线上 `_build_v2_rerank_pool_ids` 与离线实验共用；`evaluation/candidate_pool_experiment.py` 增加 `validate_sample_keys` 强校验（上游/冻结 S6 缺失、冗余、重复、跳过、不支持或无法恢复样本均直接阻断 G0），输出目录改为独占新建（保护历史产物只读），并拆分 `suffix_enum_ms`、`selection_elapsed_ms`、`materialise_ms`、`snippet_render_ms` 四段计时。
- **五桶损失分解与同文件上界诊断**：新增 `evaluation/pool_opportunity.py` 实现互斥五桶归因（`in_s5`、`pool_added`、`in_u_not_pool`、`in_s0_not_u`、`missed_everywhere`）与锁死 S5/文件槽位/已有命中的同文件函数召回理论上界，并定位 Open-SWE Java `2273191b-e4da-409c-8297-52d6655662e4:task:0` 为查询要类、标注记 17 个 getter/setter 的标注粒度差异（索引完整）。
- **固定文件槽位同文件重选实验（864 组池，零 LLM）**：新增 `evaluation/within_file_selection.py`（`A0` / `Name` / `NameGraph`）并接入 `experiment_mode="within_file"`，同步导出冻结池 `frozen_pools_for_rerank.json`。G0 144/144 S5、88/88 LocBench 冻结 S6、288/288 线上 A0 一致、0 不变量违规；`NameGraph` 在 TaskFlow Python 全部 4 格获 +1.56~+6.25pp 零损提升，但在主基准 LocBench 上 `Name`（-0.28~-1.08pp）与 `NameGraph`（-0.19~-0.83pp）全部 4 格均为净负，原因为词法直名或 1-hop S5 边按字典序压过了更高综合 QL 静态分的目标函数。严格门槛判定全员未过，确认继续保持 `A0` 为线上默认选池策略。

## 2026-12-13 — V2 候选流水线预算解耦与证据自适应选池离线实验（P0 + P1）

- **P0 候选流水线解耦（V2）**：`codesense/search.py` 拆出独立 `resolve_candidate_budgets`（统一 `Project.search` / `search` / CLI `--expansion-margin` & `--rerank-pool-limit` / 评估脚本与回放），分离 Stage 1 扩展窗口 `W = K + expansion_margin` 与 Stage 2B 重排池绝对上限 `B = rerank_pool_limit`（保留 `pool_margin` 独立旧别名并拒绝混传）。`codesense/llm/codegen.py` 改为引导 `answer = candidates` 且提示词不随 `B` 变化；`_codegen` 在 V2 取消二次截断并记录末尾 `top()`；公共 `Intent` 明确淘汰的 ID 在扩展、补齐与选池中统一排除。
- **共享只读候选视图与运行时证据溯源**：`CandidatePoolView` 统一 S5、完整合法集 S 与扩展 S3 的读取、物化与片段生成，保证 S5 在改变重排开关 / `B` / 选池策略时逐项不变，且重排选中窗口外 `S − S3` 符号后完整保留 Hit、解释与分数。`UnitHit` 增加向后兼容的匹配来源字段，`ExpandedPool` 区分 `cluster_neighbor_ids` 与 `cluster_sibling_ids`，保持 V1 打分与回放一致。
- **回放三模式与 G0/G1/G2 离线实验**：`evaluation/script_replay.py` 支持 `v1_faithful`、`v2_faithful`、`v2_counterfactual` 与单遍 `TrailingTopCapture`；新增 `evaluation/pool_selection.py`（朴素参照 + 惰性堆 `A0`–`A5`）与 `evaluation/candidate_pool_experiment.py` / `scripts/run_candidate_pool_experiment.py`（零 LLM 调用）。G0 在 LocBench（88/88 S5 + 88/88 冻结 S6）、TaskFlow Python（32/32）与 Open-SWE Java（24/24）全部一致，144/144 脚本运行时证实末尾 `top()`。G2 1,728 组池实测无策略同时通过 LocBench 双档与提示词字节门槛，按设计契约继续保留 `A0` 为线上默认。

## 2026-12-13 — 重排后的检索计数与历史复算

- 评估按最终保留的符号 ID 识别词法补齐结果，分别记录重排前后的主结果数与补齐数。重排删除主结果或提升池内其他符号时，计数与最终命中保持一致。
- 离线复算共用相同的计数逻辑，兼容旧报告中缺少来源标记的重排前记录。原始补齐接受数保留在 `supplementation` 中，搜索与重排策略保持不变。

## 2026-12-12 — LocBench 评分校准与候选漏斗诊断

- Claude 和 CodeGraph 共用 Python 命中身份解析。按指定提交、文件、声明名和定义行或装饰器行唯一匹配限定名，保留原始命中顺序与解析依据。`scripts/rescore_report.py` 离线复算历史报告，校验基准身份，输出四个切片和共同成功集。
- CodeGraph 支持独立的 `native` 和 `aligned` 源码、索引元数据与输出目录。对齐模式排除测试源码，支持放大检索窗口后按类型过滤。
- 在线搜索与固定脚本回放共用候选扩展、静态选择、词法补齐及重排池构造。`scripts/analyze_oracle_funnel.py` 核验 S5 后输出算子轨迹、分阶段覆盖率、损失归因和冻结的 S6 候选池。LocBench 原始查询 44 题的两条生成路线共 88 次回放全部一致。

## 2026-12-11 — LocBench 原始数据下载与确定性过滤

- 新增 `evaluation/trace_adapters/locbench.py` 与薄手动入口 `scripts/prepare_locbench.py`：标准库分页下载、原子 raw 缓存、多格式本地加载、SHA-256 追溯、七级基础过滤、可选仓库限制及软诊断。过滤结果完整保留上游原始字段，可选导出首个拒绝原因清单；不接入 LLM、仓库克隆、索引或答案转换。
- 真实 `czlll/Loc-Bench_V1` 560 条验收漏斗：`560 → 289 → 81 → 72 → 70 → 65 → 54 → 53`，保留 45 个仓库的 43 条 Performance Issue 与 10 条 Feature Request；重复运行验证零网络缓存复用及 raw 字节不变。产物位于已忽略的 `outputs/locbench/`。
- 64 项纯离线配置、下载/加载、规则、漏斗、导出与入口参数透传测试以及 4 项 QL 隔离检查通过；全仓 Ruff 检查通过。全仓 pytest 另有 4 项已有文件的失败（CodeGraph 超时及三项手动入口默认路径断言），未改动这些文件或调试参数。

## 2026-12-10 — 饥饿池先补齐再重排修复与 `brief`/`codegen` 提示词语义收口

- **修复饥饿候选池被 Rerank 过早屏蔽补全的顺序缺陷**：在 `codesense/search.py` 中将 `CODEGEN_ROUTES` 的 `_backfill_codegen` 调整至可选 Stage 2B `_rerank_snippets` 之前——当脚本自身命中数不足 `limit` 时，先用词法补齐填充候选池并标记 `source="backfill"`（通过 `ctx.symbols.get_many()` 单次批量补齐元数据、在 `_materialise_ordered()` 中保真回落），再交由 Rerank 统一提权与去噪；非饥饿池（`len(hits) >= limit`）零开销跳过并保持 `supplementation=None` 兼容，重排成功后不二次补齐。同步加固 `scripts/evaluation.py` 中 `primary_hits` 评分保护。
- **收口 `brief.py` 与 `codegen.py` 提示词契约（方向 A）**：`RetrievalBrief` 改为按返回语义原则区分 `core`/`context`（不因流程次要而降级明确请求的主体，也不把依赖/锚点自动升级为 `core`）；`codegen.py` 明确泛化动作词在存在领域锚点时优先用于辅助打分（显式标识符与唯一查询概念豁免），移除可机械照抄的 `boost(base, reach(context, ...))` 模板并禁止将独立返回主体仅放入 `boost` 分支。
- **阶段验收与验证**：补齐饥饿池先补齐再重排、评估审计组合及提示词契约单测；QL 隔离、`tests/unit/llm/`、`test_expansion_and_rerank.py`、`test_search.py`、`test_cli.py`、`test_evaluation_script.py` 与 `test_file_target_queries.py` 共 `460` 项全部通过，修改文件 `ruff check` / `ruff format --check` 全绿。Python（16 题）与 Java Open-SWE（12 题）跨语言评测均达到阶段性收口标准。

## 2026-12-09 — 分阶段 Thinking 控制与分层保留 Snippet Rerank

- `LlmConfig` 与 brief/codegen/compiler/judge/rerank 五个客户端支持独立 `enable_thinking`：默认 `None` 不发字段；构造器用 `INHERIT_THINKING` 区分继承与显式 `None` 覆盖，三处校验拒绝字符串/整数隐式转换。各模块修复调用继承所属阶段设置；CLI `--{stage}-thinking auto/on/off` 与评估顶部参数、报告 config / Viewer meta 同步透传。
- Rerank Prompt 改为 high/medium/low 分层保留，明确截断或缺失片段不作为删除依据；合法条目全量解析去重、稳定按层排序后再截断，避免后段 high 被提前丢弃。`rerank_min_keep` 默认 `10`，可通过 CLI / 评估参数调整（`0` 关闭），仅保数量、不保文件覆盖；静态补入不伪造 LLM 层级。
- 沿用 `SearchResult.rerank → route_result.rerank`，补充 LLM 选中数、静态补入数、有效底线、层级计数及文件保留/删除清单，fallback 同结构记录；评估透传仅向支持关键字的适配器发送可选参数，兼容 positional-only 同名参数。相关测试及 QL 隔离共 `457` 项通过，Ruff / 格式检查通过，QL 源码未改动。真实质量、延迟与 token 收益尚待冻结完整候选池后的正交消融验证。
- 最终全仓 `2121` 项通过，保留 `4` 项既有失败（CodeGraph 启动超时及三项手动脚本路径断言），`118` 项 slow 测试按默认配置排除；未执行真实模型调用。

## 2026-12-08 — Claude 源码范围对称性、`PATH`/`BODY` 索引字段与扩展候选池/可选 Snippet Rerank

- **Claude 基线源码范围对称性**：`ClaudeProjectManager` 新增 `include_test_files`（默认 `False`），生产模式导出至独立 `__prod` 快照目录并复用 `codesense/source/scope.py`（支持 `.gitignore` 反向放行如 `!vendor/infogami/`）与 `is_test_source` 裁剪测试与默认忽略目录，安全清理因裁剪悬空的仓内符号链接（保留越界链接拦截）；Manifest 升级至 v3 记录 `source_scope_policy` 与 `excluded_file_counts`，`ClaudeRunner` 强校验范围一致性，多报告对比页新增 `source_scope_policy` 不一致告警。离线核验 11 份真实 TaskFlow 快照全部生产 gold 100% 保留。
- **索引字段 `IndexField.PATH` 与有界 `IndexField.BODY`**：`codesense/ql/fields.py` 新增低权重 `path=0.25` 与 `body=0.18`（可通过 `FieldWeights` 独立消融）；Python/Java 扫描器在单遍 AST 中提取不跨嵌套声明的 `body_identifiers` 与 `body_literals`，`postings.py` 实现四步确定性字面量过滤与 `BODY_TERM_LIMIT=48` 硬配额；索引格式升级至 `FORMAT_VERSION=4` 并保持对 v3 离线只读兼容（在线评估自动升级重建）。
- **扩展候选池与可选 Snippet Rerank**：解耦 `limit`（`topK`）与 `pool_margin`（默认 15，不再锁死 20），`codegen` 提示词与收口及 Rerank 候选窗口统一复用 `limit + pool_margin`；新增纯标准库 `codesense/ql/expansion.py` 实现 Stage 1 零 LLM 大类归一化 Owner Class Roll-up + 主文件聚簇与 Stage 2A Top-3 MRR 护盾/槽位配额保护静态重排；新增 `codesense/source/snippets.py` 与 `codesense/llm/rerank.py` 实现默认关闭（CLI `--rerank` / `scripts/evaluation.py` `RERANK = False`）的单次 LLM Listwise 片段重排，接入 `UsageTracker`（stage `"rerank"`）与 `pre_rerank` 审计快照。
- **验证**：新增 `test_path_and_body_fields.py`、`test_expansion_and_rerank.py` 及 Claude 生产范围回归单测；`ruff check .`、`ruff format --check .`、`tests/contract/test_ql_isolation.py` 全通过；全仓 `tests/contract/` + `tests/unit/` 仅保留原有 3 项手动脚本默认路径断言失败。

## 2026-12-08 — 统一 Token 消耗统计与 Viewer 展示

- 增量同步设计 §5.3：报告新增与完整上报子集一致的 `matched_gold_counts`；Viewer 展示文件/函数单位命中成本与唯一输入召回效率。历史 normalized summary 校验成本子集一致后仅补缺失计数，不覆盖已有统计或写回原文件。实时、单报告和对比总表接入共享原生 SVG Pareto 图，支持质量/成本/刻度切换、家族轨迹、非支配前沿、悬停/聚焦明细及不可比提示；折算权重仍只用于展示。
- 增量验收补充质量/计时实际样本数与逐结果计时范围证据，修复部分上报误判零 LLM、不同维度分母混用及 wall/search 来源混用；亚秒延迟显示实际秒值。11 项新增测试与 59 项相关回归通过，Ruff/格式/QL 隔离通过；全仓 `2047` 项通过，仅保留 `3` 项既有手动路径断言失败（CodeGraph 超时测试本轮通过）。
- 新增 `token-usage:1`，将 OpenAI / Anthropic 的未缓存输入、缓存写入、缓存读取及输出归一化为互斥桶；思考 token 不重复累加。CodeSense 按 query 隔离记录 brief、understanding、codegen、repair、judge 的实际请求，失败或 lexical 降级前的消耗仍保留；缺失上报与真实零消耗分开。
- Claude 优先按 session 中去重的 API message ID 计数，兼容 `num_turns` 回退；CodeGraph 及无 judge 的 lexical 显式记录零消耗。评估报告新增有效 query 的消耗分布、上报覆盖数和包括失败 query 的已知累计；轮次与 token 均值各自标明有效覆盖范围。
- 实时、离线及对比 viewer 新增可展开的折算 Token 与 LLM 轮次，支持缓存、输出及阶段明细；折算仅用于展示，不作为价格或写入原始报告。旧 Claude 数据在内存中补算，已有统计及磁盘文件保持不变，旧 CodeSense 缺失 runtime 时显示未知。
- 离线核验历史 Claude 报告 16/16 条记录，折算均值约 `70,777`；64 条旧 CodeSense 路由记录保持缺失 runtime。独立审查后补齐搜索、评分和产物归档异常的已知成本保留。Ruff、格式和 QL 隔离门禁通过；全仓 `2035` 项通过，仍有原有 `4` 项 CodeGraph 超时 / 手动脚本路径配置失败。检索算子、排序及索引格式不变。

## 2026-12-07 — Claude 基线协议 v2（起始行校验与可审计规范化）

- `evaluation/claude/protocol.py` 升级为 `claude-search-v2`：Schema 与 Prompt 改为仅要求 1-based 起始行 `line`，移除必填 `end_line`（消除 Claude `Read` 工具尾换行 `+1` 口径差异及未读至声明末尾导致的 `end_line` 倒挂/超界误杀）；`kind` 枚举补齐 `variable` 与 `field` 以对齐 CodeSense 声明类型。
- 守住硬边界：路径越界、缺失文件、非法类型及起始行 `line` 超出文件行数（空文件允许 `line=1`）仍整题判 `protocol_error`；对兼容输入的异常可选 `end_line`（尾换行 `+1` 钳位、倒挂/超界丢弃）、`file` 命中非空 `name` 置空及重复元素保序去重，改为可审计规范化并写入 `protocol_warnings` 与 `notes`。
- 验证：98 项 Claude 单测、`ruff check .`、`ruff format --check .` 通过；使用新解析器离线复测 4 份历史 Claude 报告全部 27 例 `protocol_error` 原始 `stdout.bin`，27/27 均通过校验并输出对应审计告警。全仓 `pytest` 仅保留 4 项修改前既有失败（1 项 CodeGraph 0.3s 超时与 3 项手动脚本默认路径变更）。

## 2026-12-07 — 反向依赖投影衰减与 Hub 阻尼

- `project()` 的反向 `calls/references/imports` 默认按 `0.85` 衰减，并按每种边的去重调用方数在 `pivot=5.0` 后施加平方根阻尼；缓存同源同边类型的缩放证据，不增加图查询。正向、归属和继承投影不变，脚本签名与索引格式不变。
- 结构见证按 `(unit, signal, detail, field)` 保留最强贡献，避免衰减分支汇合重复计分；该签名不区分真实来源，同签名的不同成员/分支也取最大值，不同签名仍累加。`EvalContext`、批量 replay 和 IDE 导出统一校验新参数，可用 `1.0 / 0.0` 回退投影权重，结构见证修复仍保留。
- 正式产品代码离线验收覆盖四份报告 × 四条路由，两组共 57 项必过检查通过，lexical/planned 九项指标零漂移。Python qwen4 ultra-codegen File@20 / Fn@20 / Cls@20 提升 `7.81 / 12.50 / 25.00pp`；Java qwen4 召回不降，File / Func / Class MRR 波动在设计容忍范围内。额外诊断为旧参数下 `223/224` 组命中顺序及分数一致，Java qwen4 codegen 首题因结构见证修复改变部分排序但 gold 指标不变。产物见 `outputs/replay/project-damping-2026-12-07/`，未调用外部模型。

## 2026-12-07 — 分类型 MRR

- 离线 viewer 自动用保存的 hits 和有效 gold 补算缺失的三种 MRR，覆盖 final、primary、query + trace、多 K 及汇总；保留已有值（包括 `null`），不重新搜索、不改写报告，数据不足时仍显示 `—`。
- 共享评估评分和汇总新增 `file_mrr`、`function_mrr`、`class_mrr`，按原始代码元素排名分别计算首个正确文件、函数、类的倒数排名；覆盖 final、primary、query + trace answer 和多 K 前缀。没有对应函数/类 gold 时不参与该类型平均。
- 实时、离线和对比 viewer 的单 query、整体汇总及多 K 表展示 File / Func / Cls MRR；旧 `mrr` 保留文件口径兼容，旧报告未记录的函数/类 MRR 显示 `—`。

## 2026-12-07 — 评估 Viewer 总体对比

- 对比模式顶部新增跨报告、跨策略的所有 query 汇总表，展示 File / Function / Class 的 P/R/F1、MRR、总 query / 有效 query / 失败数；支持展开 primary、query + trace answer 和多 K 汇总。
- 沿用各报告保存的汇总指标与样本数，缺失值显示 `—`，不同覆盖范围不标记胜负；保留逐 query 对比与原报告详情。

## 2026-12-07 — Stage C：ultra-codegen 检索简报与本地索引探针

- `ultra-codegen` 解耦为独立的 `RetrievalBrief`（语义角色抽取，含 `intent_kind`、`core`/`context` 角色与明确 `targets: []` 默认规则）+ 纯标准库确定性 `GroundedProbe`（共享 `TermResolver`，分别记录 `raw_df` 与 `eligible_df`/`eligible_icf`，按有效覆盖率计算区分度，补漏 `unlisted_query_terms`，提供 `base_preview` 与带方向/置信度/完整相对路径的 1 跳图关系证据）+ 第二轮有据脚本合成；普通 `codegen` 与 `planned` 保持隔离。
- `codesense.search.search` 新增 `enable_probe`、`probe_config`、`precomputed_brief`，支持复用相同 `RetrievalBrief` 的配对消融；独立审计字段记录 `schema="retrieval_brief:1"`、`brief_attempts`、`probe_status`/`probe_elapsed`/`probe_truncated`/`probe_error`/`probe` 及 `core_zero_hits`/`all_concepts_zero_hits`。Brief 失败回退普通 `codegen`，Probe 异常回退 Brief-only，零命中作为探测事实保留；评估 viewer 新增探针证据折叠展示。
- 放宽 `RetrievalBrief` 对多条 `result` 相关关系的校验限制（以支持“实现某接口且在某阶段实例化”等复合查询，避免误降级），同时保留 `QueryUnderstandingResult`（`planned` 编译器）的单关系约束。
- 在线实测验证（固定模型 `qwen3.7-plus`，`limit=20`）：
  - **Python 16 题**（`outputs/taskflow_python/codesense-evaluation-1206-4.json`）：`ultra-codegen` 达到 File@20 `85.94%`（Primary `82.81%`）、MRR `78.49%`、Fn@5 `33.18%`、Fn@10 `45.16%`、Fn@20 `49.85%`（Primary `48.29%`）、Cls@20 `51.79%`、Cls F1 `36.70%`，0 降级、1 题补全（2 hits）、Probe 均值 `63.8ms`；较旧版 `ultra-codegen`（`1206-2`）在 Fn@20（`+10.04pp`）、Fn@10（`+11.61pp`）、File@20（`+3.65pp`）、MRR（`+2.34pp`）全面达标，且核心召回指标均超过 `lexical`。
  - **同 Brief 配对消融**（`outputs/replay/stage-c-brief-only-1206-4.json`，复用 16 份相同 `RetrievalBrief`，关闭 Probe）：`Brief + Probe` 较 `Brief-only` 带来净收益 File@20 `+11.98pp`、MRR `+24.46pp`（9 胜 0 负）、Fn@5 `+17.04pp`、Fn@10 `+21.73pp`、Fn@20 `+13.91pp`、Cls@20 `+14.29pp`（2 胜 0 负），`primary` 与 `final` 全维度零回撤。
  - **Java 12 题跨语言回归**（`outputs/open_swe_traces/codesense-evaluation-1206.json`）：`ultra-codegen` 达到 File@20 `80.56%`（Primary `80.56%`）、MRR `44.94%`、Fn@10/Fn@20 `57.14%`、Cls@20 `54.55%`（较同轮 `codegen` 分别高 `+4.17pp` / `+3.55pp` / `+0.00pp` / `+27.27pp`），Probe 均值 `119.1ms`；唯一降级（Case 5 复合关系校验失败）已由本轮 schema 修复覆盖。

## 2026-12-06 — 单 satisfier 去重与 planned 排序统一（效果验收未通过）

- 新增 `EvalContext.dedup_within_unit_terms`（默认开启），单 lexical-style satisfier 内按符号、字段与落地词选择最强贡献；复合词部分裁剪同步更新权重和明细，保持独立字段及原始命中顺序，关闭开关恢复旧行为。
- planned 的 Cohere、全部 Narrow、脚本发射及公共搜索排序复用 Stage B 内核；显式 variable/field 目标在语义判断前截断时同样豁免软降权，显式关系 Boost 保持独立。
- 修复结构证据与同名查询单元的冲突，按 signal 区分基础分和增量；补齐脚本发射的 combine、fields、完整词项及浮点精度，验证合并、投影和脚本执行等价性。
- 零 LLM 固定产物回放：Python 关闭开关 32/32 零漂移；开启后 ultra-codegen File@20 / Fn@20 / Cls@20 分别提升 6.25 / 7.81 / 12.50pp，但 Fn@5 下降 1.04pp，超过 1pp 红线。Java 两条脚本路线召回稳定。
- planned 回放：Python Fn@20 / Cls@20 提升 6.10 / 20.54pp、File@20 下降 6.77pp；Java Cls@20 / MRR 下降 9.09 / 5.69pp。按用户确认保留实现与新默认，明确效果验收未通过，不调整阈值；明细位于 `outputs/replay/within-unit-2026-12-06/`。

## 2026-12-06 — Stage B 排序校准与可复现重放

- 跨单元排序按落地索引词和字段去重，记录封顶后的 term_weights，覆盖复合词部分重叠；保留异词累加和原始单通道读分，coherence 不重复扣分。
- codegen、ultra-codegen、lexical 的脚本截断、公共截断、最终排序及语义判断窗口统一口径；变量/字段默认软权重 0.5，明确请求这些类型时豁免。planned 执行器及最终排序保持隔离。
- 批量重放、独立调试导出支持统一的排序参数校验与恢复，保留 effective_targets（含空列表）及历史报告回退。
- 19 组固定脚本离线消融后选定 cohere 默认强度 0.20、去重开启、变量/字段权重 0.5；显式 boost 保持优先。Python codegen/ultra-codegen Function Recall 分别为 42.41%/45.76%（基线 31.99%/23.66%），MRR 为 64.72%/70.90%；Java 通过预设回撤门槛（codegen MRR -1.32 pp，其余 File/Function/Class Recall 持平）。
- 种子互证在实验中损伤 codegen MRR，依计划回退该算法并移除临时开关。实验来源为 dirty HEAD `f8438bf`；精确复现需使用 `outputs/replay/stage-b-2026-12-06/provenance.json` 及清理前 `phase2-source.tar.gz`，仅切换 HEAD 不足以还原未提交代码。
- 索引格式与 benchmark 不变，重新计算同口径 lexical；验证基于固定脚本和本地索引，未运行真实模型在线确认。

## 2026-12-05 — Codegen 候选语义与 Target 重放契约

- codegen/ultra-codegen 提示明确 boost、cohere 只调分；多概念先加权召回或合并候选，避免默认 callable 过滤、将组件主题当路径及用 `|` 拼接 glob。
- planned/ultra-codegen 仅在 query 完全没有文件字样时剥离模型推断的 file 目标，显式调用参数保持优先；保存原始 understanding、effective_targets 与调整原因，并向 ultra-codegen 传校正副本。
- 固定脚本批量重放及独立调试导出优先采用 effective_targets（含空列表），兼容旧报告原始 targets；新增在线、降级与离线契约回归测试。QL 内核、索引及 benchmark 不变，真实模型消融另行手工验收。

## 2026-12-05 — 评估汇总区分 final 与 primary

- 顶部整体效果表将 codegen、ultra-codegen 的 final / primary 指标分行展示，包含各自有效 query 数及文件、函数、类和 MRR 指标。
- 实时、已保存报告和多报告对比共用渲染逻辑，保留动态策略发现；缺失 primary 明确标注，不复制 final 或补零，不改报告评分。

## 2026-12-04 — 两阶段探索式 Benchmark Query 生成

- 修正普通 gold 名称被误当作泄漏符号的问题：禁止表只保留限定名、下划线标识符和多词 CamelCase，保留领域词豁免；普通英文及裸写的单词模块名放行，文件路径继续独立检查，补齐 query/focus 回归测试。
- sequential 模式分离知情摘要与盲写 query：前者维护事件绑定的历史及抽象调查意图，后者只接收去规格问题和搜索前合法上下文。非探索任务保留摘要，不生成 query。
- 增加意图泄漏重写/遮蔽，以及 query 的路径、内部符号、修改方案、多问/词长与证据引用检查；首次质检违规最多重写一次，保存两阶段输入输出、重写过程及分项调用统计。
- 搜索前文本按适配器时序处理，TaskFlow 内联后置说明及原生命令回退文本不进入 before 区块。搜索识别、事件证据缓存、切片、答案监督和清洗模块保持不变。
- 模型请求增加可注入的指数退避重试，保留挖掘专用密钥环境变量与手动入口参数，TaskFlow 默认写独立 v3 文件。使用固定响应测试和 47 条输入裁剪检查验证机制，未调用真实模型或覆盖既有 JSONL。

## 2026-12-04 — QL 检索、Codegen 修复与离线重放

- 审核修正：子词贡献封顶纳入有效子词最大 ICF；cohere 支持整数跳数及零加权，拒绝非法加权系数；生成提示优先 match 并统一语言名；重放导出兼容单路线报告，补齐字段及集合字面量 kind 校验与在线契约对齐。

- planned 成功或降级均保存 query understanding，与 ultra-codegen 沿用同一展示记录。
- 新增零 LLM 固定脚本重放及原生 IDE 调试文件导出；复用 target、排序、补齐和评分，分别保存 primary/最终结果、原报告身份、诊断与索引指纹，不自动 clone 或重建索引。
- 新增扁平 `match`、不改变候选集合的有界 `boost` 及公开 `cohere`；已知构造器支持单元素/list，脚本算子默认绑定 ctx，原显式调用保持兼容。
- `callable`/`type` 提供聚合 kind，精确 function/class 语义保留，非法字面量提前校验；文件过滤支持 glob、目录及路径段。
- 词项解析增加可独立关闭的下划线规范化与复合词回退，保留入口标识符边界，限制同源重复计分和子词贡献；索引格式不变，未启用 PATH 索引。
- codegen/ultra-codegen 共用静态与运行期修复预算；仅 judge=False 的非预算错误或空 Frag 可进行最多一次运行期修复，附有界算子轨迹，失败保留产物并降级。语言提示按 adapter 声明的能力裁剪，保留 Python overrides。
- 增加离线契约与回归测试；真实模型生成质量与完整在线 benchmark 收益仍需单独验收。

## 2026-12-03 — Claude 递归固定版本子模块快照

- Claude 准备阶段不再因普通 Git 子模块拒绝项目；按目标版本 .gitmodules 地址与 gitlink pin 递归下载并导出，支持多层相对地址和同 URL/commit 的本轮下载复用。
- 沿用 no-checkout blob 导出、只读快照和边界校验，不运行项目 checkout filters/hooks，不放宽 Claude 模型、工具、记忆或网络权限。
- 新 manifest v2 和报告记录子模块身份，旧 v1 快照仍校验复用；任何必要模块准备失败不发布半成品，runner 的 gold 存在性检查和评分规则保留。
- 增加固定旧 pin、嵌套模块、地址版本、失败/超时、缓存复用及 gold 可达性的本地离线回归，不调用真实 Claude。

## 2026-12-03 — 源码范围审核修复

- 复用公开 GitIgnoreSpec 匹配接口，区分仓库规则域；修复文件白名单及父仓库放行覆盖子仓库目录排除的问题，不依赖内部正则标记。
- 目录 include 解除实际阻挡规则，覆盖 `*` 与 `vendor/**` 场景；保留兄弟剪枝、后代新规则和默认过滤，缓存屏蔽视图及稳定规则身份。
- 嵌套 Git 所属先校验再读取规则；所属异常先暂存，再按模块身份与本地内容生成一次最终诊断，普通无 Git 目录照常索引。
- 两类子模块声明共用路径校验；策略排除按逻辑子树生效并统一失效缓存，用户根恰为合法子模块时不误排除或初始化根。
- 解析失败清空不可用 URL，传输预检先于预算；初始化结果保留真实尝试信息，锁内已填充不占名额，重试只计一次。读取失败不再逸出诊断收尾。
- 新报告使用 `source-scope:2`，旧索引可读且不自动重标，需重建才能应用范围修正；解析、构图、检索、评分、评估下载及 Index 格式不变。

## 2026-12-02 — 本地源码范围与子模块准备

- 新增统一源码发现层：项目级默认黑名单可由有效反向规则定向放行，目录 include 不取消内部环境/测试/产物过滤；无 Git 正常扫描。
- 通路目录不读取内部 .gitignore，通用叶反向模式不触发全局下钻；支持 Git 子目录祖先规则与原匹配锚点。
- 仅对范围内缺失或完全空的子模块按固定 pin 准备，支持 local/ignore；保留已有源码、HEAD 和修改，补全失败仍索引已有内容并保存诊断。
- 现有 init/Python API 注入范围策略，info/查询沿用 payload/notes 展示缺口；解析、图、词项、路由、评分、评估下载与索引格式保持原实现。
- 增加本地 Git、两级模块、预算、并发、路径及兼容测试；OpenLibrary 只读范围核验符合预期，未重跑付费模型或完整 benchmark。

## 2026-11-30 — Python tree-sitter adapter 首版

- 默认索引支持 Java/Python；Python 保留局部损坏源码中的可确认声明、诊断、限定身份与恢复状态，不运行目标代码。
- 增加作用域/导入绑定和 Python 关系派生；calls/imports 同步产生 references，通用 pipeline 可跳过 GraphBuilder。
- 框架 expansion 按目标语言隔离；接通 Python function/variable targets、imports/references 文件端点与语言提示，保持 Plan/脚本一致。
- Hit 元数据经实际报告 serializer 保留；Python 总指标与 at_k 共用限定名，按所选 repo/commit 批前聚合语言并校验缓存能力版本。
- 提供只读离线验收 API/薄入口：当前 TaskFlow 覆盖 11 个快照、62 个文件、53 个唯一 gold 符号，无缺失或归属/范围冲突；保留 2 条解析诊断。此为脏工作区开发覆盖核验，不代表真实模型检索效果。

## 2026-11-29 — Python language adapter 设计与实施计划

- 确认采用 tree-sitter，定义编辑中 Python 源码的局部恢复、诊断、声明身份和静态关系边界。
- 明确共享 satisfier 与语言专属 decorator 解析的分工，以及 framework expansion 的语言隔离要求。
- 编写 11 项实施任务，覆盖通用扫描接口、索引兼容、Python targets、限定名评分和 TaskFlow 离线验收；本次只完成设计与计划，尚未实现产品代码。

## 2026-11-27 — Trace 内统一解析缓存与向后取证

- sequential 流程按 assistant 事件缓存所有调用的代码操作，保留调用 ID、位置、返回及证据行；搜索候选和后续使用共用解析结果，空结果和失败也缓存。复合搜索单对抽取全部操作，其他使用静态优先、LLM 兜底。
- 从候选搜索返回后取证至轨迹末尾，保留多次搜索来源；并行调用、全仓重复命中、不同符号和失败读写分别校验。Java/Python 读取均验证基线文本，编辑后行号不直接提升旧符号。
- 分片模型只选择搜索配对；query prompt 新增组内调查说明和搜索后邻近总结，仅取 assistant 文本，单独预算与事件编号。搜索前事实仍受 cutoff 限制。
- 逐片日志细分候选、使用、符号补标和生成去向；正式样本关联搜索与使用的调用及返回。保留手动数据源参数和原子 JSONL 发布。
- 以临时基线回归和真实 TaskFlow 12 条轨迹、85 个 episode 的固定响应回放验证机制；回放计数不代表真实模型的 query 质量或召回提升。

## 2026-11-26 — 逐切片生成语义检索 query

- Open-SWE 和 TaskFlow 共用逐切片流程。白名单静态识别复合搜索命令，带 `&&` 的调用逐对抽取文件和符号，其余命令沿用静态结果解析。候选使用固定基线和片内后续证据校验。
- 每片同时生成检索 query、调查动作和发现。前序摘要按当前首次搜索事件裁剪，保留原事件编号、实际注入的上下文及逐片生成日志。
- 移除人工审阅和绑定入口。逐片模式写入独立 JSONL 路径，便于对比历史样本。
- 搜索结果抽取单独记录调用数和成功数。整批运行成功后发布 JSONL，异常退出保留原输出。

## 2026-11-24 — 搜索轨迹的早期语义 query

- TaskFlow 入口将成功 Python 运行关联到固定版本的 Pro v1 与提示表，按 issue 去重并从精确基线验证源码。并行工具结果按调用 ID 关联，试验产物沿用早期模式的审阅与导出流程。

- 搜索任务流水线支持静态解析源码搜索、文件枚举和定向阅读，在 Python 基线用 AST 核验限定方法名、异步函数和类。文件级切片按原任务编号批量补标。
- 新增早期 query 生成模式。每条轨迹共用首次源码操作前的上下文，人工用候选 ID 和任务编号绑定，并从已校验答案中选取相关符号后导出正式 JSONL。

## 2026-11-17 — Ultra-codegen 独立搜索策略

- 新增 `ultra-codegen` route，与 lexical、planned、codegen 并列；复用 planned 的有界词表抽取、Pydantic schema 和纠错，再将结构化理解与原始 query 输入现有脚本生成器。普通 codegen prompt 不变，不增加开关、第二套执行器或词表输入。
- 共用脚本 normalization、校验、有限修复、执行、target/intent、Top20 与 lexical 去重补齐；生成及修复携带同一理解上下文。理解失败退回普通 codegen，脚本路径失败最终 lexical；保留显式/空 target 及失败脚本。
- 评估默认并列四条策略，保留独立 actual_route/route_fidelity、primary 与来源，新增可选 understanding 阶段记录和两种 viewer 的安全折叠详情。总耗时包含理解与失败/修复，不重新计算另一套指标。
- 补齐综合 viewer 的策略发现：目录和报告加载合并配置顺序与实际 query routes，实时页面也不会因旧元数据漏掉 `ultra-codegen`；兼容新旧报告及对比模式，不伪造缺失策略结果或重算指标。
- 本轮使用 fake/stub 模型验证，不运行真实付费模型或完整 benchmark，不宣称召回提升；原有 CodeGraph 极短超时测试单独报告。

## 2026-11-16 — Claude 每 query agent trace

- 增加顶部 `SAVE_AGENT_TRACE` 开关，默认保存每 query 独立 UUID 的原生 session JSONL 到 raw，报告关联 query、session ID、归档路径与捕获状态。
- 搜索成功、协议失败、超时和取消均在临时目录清理前保留已写出的 session；明确区分文件不可用与关闭归档，不复制整个 Claude 配置或认证文件。
- 自动记忆仍关闭，每 query 使用新配置且不恢复历史会话；原始 JSON 输出、累计 usage 和搜索计时边界保持。真实 CLI 本地 stub 验证工具调用/结果、session ID 及跨 query 隔离。

## 2026-11-16 — Viewer 包结构整理

- 将报告适配、对比、目录、页面、runtime、HTTP 与实时 SSE 集中至 `evaluation/viewer/`，公共接口从 `evaluation.viewer` 导出；综合评估仅保留 `evaluation/evaluation_viewer.py` 入口。
- 移除被统一入口覆盖的旧对比启动包装、废弃的 INPUT/REPORTS 配置与根目录分散模块，同步评估脚本导入、测试与文档。按用户要求，JSONL 审阅仍独立保留为 `evaluation/query_viewer.py`，启动命令不变。

## 2026-11-16 — 综合评估 Viewer

- 离线入口统一为 `evaluation/evaluation_viewer.py`（默认 8767），自动发现 Claude、CodeGraph 与 `outputs` 下的评估 JSON；页面可搜索选取单份报告或切换多报告对比，手动刷新目录，无需重启或自动打开浏览器。
- 复用单双报告渲染、query_id 对齐与不可比保护，保留摘要、trace coverage、gold diff、script、primary；共享 runtime 表直接展示已记录的模型、tokens、耗时及 CLI 费用估计，缺失不补零，总量和价格不推算。
- 只按发现的 ID 读取稳定普通文件，拒绝路径/符号链接访问；旧请求不覆盖新选择，加载或渲染失败保留上次成功视图。旧启动命令、预载 API 及实时评估接口保持兼容，不改搜索、评分或报告产物。

## 2026-11-16 — Claude 评测入口手动参数

- `scripts/evaluate_claude.py` 参考其他 evaluate 入口，改为顶部集中手动设置输入、网关、预算和输出参数，直接运行或在 IDE 调试；移除 argparse，main() 继续向业务对象注入参数。
- 密钥继续只读 `CODESENSE_API_KEY`；同步运行说明与参数传递、非法配置测试。

## 2026-11-11 — Claude Code search baseline

- 新增独立 `evaluation/claude` 与 `scripts/evaluate_claude.py`，以 Claude Code 非交互模式调用 `qwen3.7-plus`，返回最多 20 个代码元素，复用公共检索评分及报告 viewer。
- 按 repo＋commit 下载并校验专属只读源码快照，缺失才下载；每 query 使用独立临时配置和会话，关闭自动记忆与会话持久化，按指定黑名单禁用联网搜索、命令执行、子 agent、MCP 和写入工具，并限制文件工具访问当前快照。
- JSON 保存 CLI 累计 usage/cache、模型信息、CLI 与搜索耗时、预算错误及取消状态；raw 分代留存、报告原子发布，缺失用量不补零。密钥仅由环境注入。
- 58 项功能单测和 2 项真实 CLI 本地协议测试通过；真实百炼 Anthropic 网关两 query 成功，验证只读快照复用与结构化结果。完整 benchmark 尚未运行；全仓检查保留原有 CodeGraph 极短超时测试失败记录。

## 2026-11-09 — 离线多报告对比 Viewer

- 新增 evaluation/evaluation_compare_viewer.py，通过顶部REPORTS和PORT手动配置多个报告，按query_id并集对齐每个报告的各route，在同一query下对比已有指标、加分组、多K指标、耗时与返回数量。
- 折叠展示gold diff、搜索命中、primary、补齐来源和脚本；缺失/失败/跳过与零命中分别显示，缺字段不补零，不重算分数或执行搜索。
- 仓库、版本、query、gold与预算条件不一致时提示并禁用优劣高亮；不同计时范围不高亮快慢。兼容接口仅新增metadata保留与可信静态page注入，原viewer默认行为不变。

## 2026-11-09 — 固定候选预算、Lexical 补齐与多 K 评估

- 所有搜索入口默认上限统一为20；codegen生成/修复prompt和运行期候选池固定Top20，公共limit负责截取，codegen请求超过20时明确报错。
- 成功codegen不足K时保留原结果，用一次lexical检索遵守相同target去重追加；不混排来源分数，候选耗尽或补齐失败时返回现有结果。judge开启时仅判断新增批次一次，过滤后不循环补齐。
- 保留补齐前primary结果、来源和诊断；两套evaluator共用多K前缀Recall/MRR及返回数量统计，分别汇总原始与最终指标，不改变gold、旧指标或trace coverage口径。
- 实时与离线viewer展示预算使用、lexical来源、多K简表和折叠primary结果，兼容旧报告；未运行真实付费benchmark，不宣称召回提升。

## 2026-11-02 — CodeGraph 共用项目源码缓存

- CodeGraph 默认复用 evaluation/projects/ 中按 repo/完整 commit 缓存的源码，缺失时通过现有 repo_cache clone；已有目录不切换 HEAD，继续拒绝源码变更或版本失配。
- 用户确认允许原生索引独立存于共享项目 .codegraph/；CodeSense .indexes 不改写。准备记录移至 evaluation/codegraph/.metadata/，输出和搜索计时边界保持原样。
- 保留旧 CodeGraph 源码缓存，不自动迁移或删除；同步文档并补充共享源码、缺失 clone、HEAD 校验和索引独立性测试。

## 2026-11-01 — CodeGraph search baseline

- 新增原生 CLI adapter、独立索引管理与批量 runner，实验标识为 `codegraph-search`；只调用 query，不接 Agent/MCP 或 explore。
- 新增 `scripts/evaluate_codegraph.py`，按用户要求集中编辑顶部参数，由 main() 注入构造函数，便于 IDE 调试。
- 目标 checkout、init 索引和报告/raw 分别隔离在 `evaluation/codegraph/projects/` 与 `outputs/`，均已忽略；核对源码 HEAD、版本与索引身份后复用。
- 搜索计时在命令退出并收齐原始输出时停止，解析、转换、评分、落盘与 viewer 排除。提取共享评分/汇总，保留现有 evaluator 兼容入口和计时语义。
- 保存正常零命中、错误和取消后的部分报告；补充 subprocess 超时/取消回收、路径隔离、协议校验及 viewer 兼容测试。
- 用户安装的 CodeGraph 1.6.2 已通过真实 Java 小样本与跨运行索引复用验证；按用户确认使用 `init ROOT --yes`。完整 benchmark 尚未执行。
- 更新 README、spec、plan 和相关项目文档。

## 2026-10-24 — Trace 搜索任务答案兜底

- 分片已有文件级 gold、但缺少函数或类时，每条 trace 批量调用一次 LLM，从该分片事件中提议符号；仅接受原 gold 文件中经 base-commit Java AST 确认的函数与类，无有效符号仍跳过该分片。
- 保持原有 query 批量生成顺序和文件级证据门禁；新 query 的 provenance 记录答案来源，以及兜底调用的 prompt 和原始响应，便于复核。

## 2026-10-15 — Evaluation F1 指标

- query 自身答案和 `query_plus_trace_answer` 同时新增 `file_f1` 与 `function_f1`；前者基于
  observed file precision/recall，后者在存在函数 gold 时基于 function precision/recall。
- Precision 与 Recall 同为零时 F1 为 `0.0`；没有函数 gold 时 `function_f1` 保持 `None`。
  route 汇总采用各有效 query F1 的宏平均，不改变仅统计 Recall 的 trace coverage。
- 实时和离线 evaluation viewer 同步展示文件级与函数级 F1。

## 2026-10-09 — Trace benchmark 函数级 AST 接地

- Open-SWE trace 的文件级 gold / candidate 规则保持不变；函数 gold 改为严格要求“搜索返回
  文件 → 后续精确范围读取 → base-commit Java AST 映射 → 更后续独立使用确认”，搜索结果
  自带的行号、声明文本和单次读取均不能直接产生函数答案。
- 精确读取支持结构化 `view_range` 与直接 `sed -n 'N[,M]p' FILE`；范围内函数先作为内部
  pending 候选，只有后续搜索、再次精确读取、限定文件的引用、编辑或正向最终回答确实使用
  时才提升，且再次校验函数存在于 base commit。新搜索再次返回同一文件后，旧 producer
  的 pending 不再吸收后续证据。
- query mining 在生成 query 前按 `(repo, base_commit)` 解析并缓存仓库与 AST grounder，答案
  存在性标注复用同一 checkout；缺少 commit 或解析失败时降级为原文件级监督，不改变 query
  prompt、JSONL 主 schema、viewer、evaluator 或 CodeSense 搜索流程。
- shell 搜索事件新增识别 `cd ... &&`、`||`、`;` 后的 `find` / `grep` / `rg`，但仍排除
  `mvn test | grep ERROR` 一类日志管道。

## 2026-10-06 — Evaluation query 范围选择

- `scripts/evaluation.py` 新增手动配置的 `RUN_ONLY` / `QUERY_LIST` 和
  `START_FROM` / `START_ID` 两种评测范围：前者只执行指定 query，后者从指定 query
  （包含自身）继续执行；均关闭时保持原有全量评测。
- query ID 按 benchmark 原始顺序选择，错误或空配置会在初始化项目和 LLM 前快速失败；
  `RUN_ONLY` 同时开启时优先于 `START_FROM`，`QUERY_LIMIT` 继续作用于筛选后的记录。
- viewer 元数据和最终报告保存本次 selection 配置，便于复现局部评测范围。

## 2026-10-05 — 查询修复与版本感知答案标注

- planned 的结构化 query-understanding 在 Pydantic schema 校验失败后，会自动使用原始
  prompt、精简校验诊断和上一次完整响应修复一次；修复请求继续使用相同 strict JSON
  Schema，仍失败则保持现有降级行为，无需额外的 CLI 或搜索参数。
- codegen 执行前新增确定性的 AST contract normalization，只修复三类已确认的单元素
  tuple 误写：`QueryUnit.satisfiers` 接三种 satisfier、`LexicalSatisfier.terms` 接
  `Term`、`AnnotationSatisfier.units` 接 `Term`。规范化保留注释和原脚本其余文本，随后
  才进入现有签名校验与执行流程。
- benchmark 挖掘不再删除 base commit 中不存在的答案。每个 answer location 保留原始
  文件与函数列表，并新增 `file_exist` 和逐函数 `function_exist`；evaluator 完全排除
  不存在文件，仅将明确存在的函数计入函数级 gold，同时兼容没有新字段的旧 benchmark。
- evaluator 与 miner 共享按 `repo + base_commit` 隔离的仓库缓存，避免同一仓库不同版本
  覆盖工作树；命中 commit 专属目录时直接复用，不再重复 fetch/checkout。脚本路径改为
  仓库相对推导，并移除 mining 流程每十条提前退出的调试截断。

## 2026-09-29 — 评测版本对齐与降级指标保留

- benchmark 记录新增 `base_commit`：`PreparedQuery` 携带该字段并在 `mine_queries` 从 trace
  透传，挖掘产物 jsonl 因此保留 gold 所属的代码版本。提取来源因数据集而异：
  `open_swe_traces._base_commit` 先找结构化字段，缺失时兜底解析 SWE-rebench-V2 提示词散文里
  的固定短语 `base commit <sha>`（本项目源数据无结构化 commit，169/169 条靠兜底命中）。
- evaluator 按 `base_commit` checkout：缺失时全量 clone 后 checkout 到该 commit，已缓存目录
  fetch+checkout；索引目录名改为 `repo__commit` 隔离，`IndexMeta` 新增 `commit` 字段
  （`Project.build(commit=...)` 写入），复用前校验 `meta.json` 的 commit，不一致则重建。
  未提供 commit 时行为与旧的浅克隆一致。手动指定的仓库路径不做 checkout，避免破坏用户仓库。
- gold 路径预检：搜索前对照 checkout 校验每条 `answer/trace_answer/candidate_answers`，
  拒绝 `*?[]` 等 glob、标记不存在的路径；主 gold 非法的 case 跳过评分并记 `skip_reason`
  与 `gold_problems`，仅加分 gold 非法则记录但不跳过。
- 降级不再丢指标：`_evaluate_query` 无条件保留已算出的 metrics，并以 `route_fidelity`
  单独标记是否降级；`_summarize` 新增 `degraded`、`route_fidelity`，检索质量在保真与降级
  结果上一并求均值。**此举改变 2026-09-24 的行为**：降级结果现在计入该 route 的 trace 覆盖，
  路由保真度改为独立维度统计。

## 2026-09-24 — 多 query trace 评测

- evaluator 同时计算 query 自身 answer 指标与 `answer ∪ trace_answer` 加分指标，并单独记录
  每条 query 命中的 trace final answer；现有根级指标语义保持不变。
- 同一 trace 的各 query 搜索结果按 route 合并，新增不参与主搜索评分的最终答案覆盖率；
  requested route 发生降级的结果不会计入该 route 的 trace 覆盖。
- 实时与离线 viewer 增加 query/trace 两组答案、紫色 trace-only 命中、双指标和逐 trace
  覆盖展示，并继续兼容没有 `trace_answer` 的旧评估报告。

## 2026-09-23 — codegen 空结果与失败可观测性

- codegen 静态校验耗尽、修复失败、执行异常或返回空 `Frag` 时统一降级到 lexical，并保留
  最后一次生成的脚本、尝试次数和精简诊断，便于在 evaluation 报告中复盘失败原因。
- codegen 算子约束明确 `contains` 的 container → member 方向、Java 类型的
  class/interface/record/enum 范围，以及空概念分支不得参与硬交集的主锚点回退规则。

## 2026-09-21 — codegen 脚本预检与修复

- codegen 在执行前用 AST 和实际注入的算子、构造器签名检查直接调用，定位缺少 `ctx`、未知参数等错误的行号；校验不执行算子。
- 静态校验失败时携带原脚本和诊断请求模型修复，默认最多修复一次，可通过 `max_codegen_repairs` 或 CLI 的 `--codegen-repairs` 调整；每版脚本重新校验后才运行。
- 执行开始后不重试，避免重复调用付费 `intent`；最终失败仍降级 lexical，并在搜索日志及结果备注中保留尝试次数和失败原因。

## 2026-09-21 — 离线评估报告页面

- 新增 `evaluation/evaluation_viewer.py`，从可在文件顶部配置的评估 JSON 路径读取已完成
  的报告，复用现有评估 HTML 展示指标、标准答案、搜索命中及红绿差异；支持新旧两种
  `cases` 结构，不需要重新运行搜索。

## 2026-09-21 — 完整代码元素名检索

- 索引在保留现有标识符拆词的同时，额外保存元素完整名称的 `casefold` 形式；查询词优先按
  相同规则归一化，并兼容旧有大小写敏感的注解 surface。已有索引需要重新构建。

## 2026-09-20 — Java 类型与方法关系

- Java adapter 复用修正后的 `Declaration.supertypes`，构建低置信度、可解释的
  `extends` / `implements` 类型边，并用方法名、参数数量和擦除参数类型近似推导
  `overrides` / `implements` 方法边。
- 语言 adapter 新增项目级 `derive_relations()` 阶段；通用 indexing 层统一校验、去重、
  统计和持久化 relation facts，为后续语言复用同一关系存储流程。
- planned、codegen 与 QL 文档开放新 edge vocabulary；边方向统一为 concrete -> abstract，
  可从抽象类型或方法反向投影实现。
- 索引格式提升到 v3，旧索引需要重新构建。

## 2026-09-20 — 条件化语义判断兜底

- codegen 脚本在启用 `judge` 时执行真实 `intent` 算子；生成 prompt 会显式获知本次搜索
  是否允许语义判断，不再携带项目词表，并按“召回、便宜过滤/关系投影、最后可选判断”
  描述搜索策略。
- 公共检索流程只在候选超过 20 且 Top-N 末 5 项相对最高分均低于 0.25 时启动
  `intent`；单次最多送审 60 项，预算外候选保持不变。
- 同一次搜索按 criterion 与候选上下文缓存判断结果，避免脚本与公共兜底重复调用；
  Judge 同时接收文件路径和有界检索证据，使 file 结果不再只凭文件名判断。
- `lexical --judge` 现在也会构造 LLM Judge；未启用 `judge` 或无可用 Judge 时仍保持
  原有无模型、无额外费用的搜索行为。
- evaluation 的每条 route 结果新增 `script` 字段，codegen 会保存 LLM 生成并实际执行的
  查询脚本；该字段同时进入最终 JSON 报告和实时 viewer 的事件数据。

## 2026-09-14 — Open-SWE-Traces 语义检索 Benchmark

- resolved Java trace 改为一条轨迹生成一条行为、职责、状态变化或失效机制导向的英语语义
  query；prompt 使用完整 issue 和搜索事件局部窗口，并加入语义 query 正反 few-shot。
- reference patch 在程序侧提取被修改的既有生产 Java 文件和可确定函数作为隐藏答案；新增、
  删除和测试文件不进入主 gold，LLM 不接触 patch，也不生成答案。
- query 数据、批量 evaluator、动态 JSONL 审阅页和实时评测页统一迁移到顶层
  `query + answer` 扁平 schema；每条记录按选定 route 执行 Top 20 搜索。

## 2026-09-11 — 结构化查询理解与通用结果目标

- planned 的首次 LLM 调用改为 Pydantic 定义的 strict JSON Schema，稳定返回语义 units、
  relations、targets 与 criterion；term 区分 literal、synonym、derived，并保留权重与理由。
- prompt 只携带按 document frequency 排序、过滤低频尾部的有界代表词表；模型允许提出
  词表外 canonical term，再由同一个查询级 `TermResolver` 为统计校验、估算和执行接地。
- 硬结果目标支持 file、type、class、function、field 等多 kind 有序并集；非文件目标直接
  过滤元素，包含 file 时才通过 `in_file` 合并所属文件。
- relation 可用 `$result` 明确绑定返回端点，例如“返回引用 PageRequest 的文件”先反向投影
  真实 `references` 边，再执行 file target；无对应边是有效空结果而不是猜测或编译失败。

## 2026-09-10 — 评测结果实时页面

- 所有 `Project.search()` 默认输出 route、target、LLM、规划、算子执行、投影和排名等阶段
  日志；planned 逐步报告预测量、实际量与耗时，codegen 跟踪生成脚本调用的主要 QL 算子，
  需要静默调用时可传入 `trace=False`。
- `scripts/evaluation.py` 新增可选的本地实时 viewer，只在终端输出访问地址，不自动打开
  浏览器；每完成一条 query 就推送 gold answer、各 route 搜索结果和现有 `_score()` 指标。
- 单页累计展示全部 query：绿色为命中的文件或函数，红色为漏检 gold，灰色为额外结果，
  并在评测结束时展示 route 汇总。
- viewer 使用标准库 loopback HTTP + SSE；端口占用、推送失败或浏览器断连不影响评测，
  原 JSON 报告结构保持不变。

## 2026-09-09 — 文件结果目标与项目内引用图

- 源文件成为真实的 `Element(kind="file")` 图节点，声明通过 `in_file` 物理归属边投影到
  文件；`target=("file",)` 作为跨 route 的硬输出契约，普通声明查询保持原结果类型。
- Java 单次扫描提取项目内 `references` / `imports`，并按最小可索引引用方建立带位置、
  置信度和来源的边；新增保留 Evidence 的一跳 `project()` 算子。
- codegen、planned 与 lexical 路由接入文件目标契约，新增 PageRequest 真实 Java 项目的
  图直查、references 脚本和 imports 脚本端到端验收。
- 直接路径/glob postings 与任意文件内容正则仍不在本次支持范围内。

## 2026-08-25 — trace-wide query mining

- 一个 trace 只调用一次 LLM；模型一次返回多个搜索 query，并保留事件序号。
- 每个 instance 输出一条 `PreparedQuery`，多个搜索项嵌套在 `searches` 中，不再拆成多条记录。
- prompt 只包含各搜索事件前一条、搜索事件本身和后一条 assistant/tool 记录（含工具输出），最后回答缺少
  Java 文件或函数证据时跳过整条 trace。
- 每个 query 使用结构化 `answers` 记录文件与函数关系，turn 级结果使用同结构的
  `final_answer`；不再保存自然语言 `result` 或互相独立的 `files/functions`。
- dry-run 按 trace 输出单个 prompt。
- Open-SWE adapter 只保留严格整数 `resolved == 1` 的轨迹，批量读取时跳过失败、未知和
  缺失状态的记录。
- 新增硬编码参数的 `scripts/evaluation.py`：自动复用或浅克隆 benchmark 仓库，缓存
  lexical 索引，并对 `lexical`、`planned`、`codegen` 的 Top 20 结果计算文件和函数级
  Precision/Recall。

## 2026-08-06 — finetune 轻量化 Demo

- 新增 `lightweight`、`full_force`、`warn_full` 三种 finetune profile；默认使用
  100～300MB 紧凑基础包和 2GB 内存预算。
- 项目语料改为扫描时写入临时 JSONL，训练紧凑 Word2Vec，并把模型保存到
  `.codesense/embedding/project.model`。
- expansion 同时比较基础空间与项目适配空间，同一映射保留较高分；搜索阶段仍只加载
  索引和 `expansion.json`。
- `full_force` 在 spawn 子进程提取向量；`warn_full` 需要显式设置
  `allow_unsafe_full`，避免意外占用 15～25GB 内存。

## 2026-07-30 — 仓库结构按 DEV-COOKBOOK 整理

只搬位置、改名、补配套设施，**没有改动任何函数内部逻辑**。

### 代码收进 `codesense/` 包

原来 12 个目录 + 5 个 `.py` 全平铺在仓库根目录，现在收进一个与项目同名的包。
路径映射（本文件下方的历史条目仍沿用旧路径，未回改）：

| 旧 | 新 |
|---|---|
| `definition.py` | `codesense/config.py` |
| `main.py` | `codesense/__main__.py` |
| `code_parser.py` / `ngram_split.py` / `invert_index.py` | `codesense/indexing/` |
| `init/` | `codesense/indexing/codegraph/` |
| `DSL/` | `codesense/dsl/` |
| `codeQL/` | `codesense/codeql/` |
| `executor/` | `codesense/executors/` |
| `query_processing/` | `codesense/query/` |
| `parsers/` `search/` `filters/` `embedding/` `expansion/` `tokenizer/` `utils/` | `codesense/<同名>/` |
| `query_processing/run_*.py`、`search/run_regex_search.py` | `scripts/` |

共重写 153 处 import，全部 178 个包内导入目标已静态校验可解析。

### 配置与密钥

- 新增 `configs/default.yaml`；`codesense/config.py` 提供 `frozen` 的 `Config`
  与 `load_config()`，YAML 字段拼错/缺失/多写立刻报错。
- **移除了 `definition.py` 里明文写死的 dashscope API key**，改为从环境变量
  `CODESENSE_API_KEY` 读取，新增 `.env.example`。
  ⚠️ 该 key 仍在 git 历史里（commit `652a37f`），**必须去控制台吊销重发**。
- 旧的模块级常量（`PROJECT_OUTPUT_DIR` 等 40 处调用点）通过 PEP 562 的模块级
  `__getattr__` 保留为惰性属性，属过渡措施，见 ARCHITECTURE.md 的待办。

### 顺手修掉的既有问题

- `main.py:173` 把 `parse_args` 的参数写死成固定列表，命令行传什么都没用；
  `code_parser.py:174` 同样。两处都改成正常读 argv。
- `expansion/detect_abbr.py` 顶部 `from codesense.config import ABBR_RESULT_DIR`
  引用了一个**从来不存在**的常量，该模块此前根本 import 不进来；
  现已作为正式配置项 `output.abbr_result_dir` 补上。
- `expansion/detect_abbr.py` 和 `init/code_db.py` 用的是 Python 2 风格的隐式
  相对导入，收进包后必然失效，已改为绝对导入。
- 清掉 7 个文件里的 `/Users/huangzhuochen/...`、`/home/fdse/hzc/...`
  等机器专属绝对路径，以及 `edge_builder.py` 里一处写死路径的调试分支。
- `detect_abbr.py` 模块顶层的 `print(cpu_count())` 已移除。

### 版本库瘦身

`git rm --cached` 了 `output/`（30M 产物）和 `slides/`（34M 答辩 PPT 与素材，
由原 `projects/`、`*.pptx`、`中期答辩ppt*_files/` 归拢而来）。
文件都还在磁盘上，旧提交里也仍在（本次未重写历史）。
跟踪体积 65M → 2.1M。

### 新增配套设施

- `pyproject.toml`：依赖按真实 import 反查重列（原 `requirements.txt` 里的
  `javalang` / `scipy` / `flask` / `thinc` 全仓库无人 import，已移除），
  含 ruff 与 pytest 配置；`requirements.txt` 删除。
- `tests/`：70 个单元测试（config / SemQL 字段抽取 / 计划模型 / 产物读写 /
  代码元素类型），另有 3 个标 `slow` 的离线索引集成测试和一个
  `tests/fixtures/mini_project/` 夹具。
- `evaluation/`、`experiments/`、`data/`、`scripts/`：目录与 README 约定就位。
- 文档：新增 `ARCHITECTURE.md`、`CONTRIBUTING.md`、`docs/README.md`、
  `docs/decisions/0001-semcon-three-condition-split.md`；
  根目录 5 份 md 收进 `docs/`，生成的 html 收进 `docs/html/`；
  `changelog.md` → `CHANGELOG.md`。

### 已知遗留

- 在线 pipeline 目前只有 Intention Executor 是打开的，Surface 与 Relation
  两步在 `codesense/__main__.py` 里被注释掉——这是原有的调试状态，本次原样保留。
- ruff 对老模块挂了逐条列出的规则号豁免（约 1900 条积压），新代码受全套规则约束。

---

## 2026-07-09 — v0-current：三类 SemCon 串行执行流程

### 当前流程

当前 CodeSearch 的在线检索流程以 SemCon/SemQL 为中心，将输入 query 拆解为三类条件：

- `surfaceCon`：关键词、符号名、代码片段、同义词、ngram 等表层匹配条件。
- `relationCon`：类型、文件、容器、caller/callee、调用图角色等结构关系条件。
- `intentionCon`：功能语义、业务意图、非功能属性等需要深层语义判断的条件。

现有执行链路大致为：

```text
Natural Language Query
  -> SemCon Extraction
  -> SemQL Composition
  -> Surface Executor
  -> Relation Executor
  -> Intention Executor
  -> Final Results
```

### 当前执行语义

1. `Surface Executor` 先使用 surface 条件做候选召回。
   - 主要依赖倒排索引、ngram、缩写/子词匹配、符号名匹配等低成本检索方式。
   - include surface 条件产生初始候选集。
   - exclude surface 条件从初始候选集中移除不需要的元素。

2. `Relation Executor` 在 surface 候选集上继续过滤。
   - relation 条件不会独立生成完整候选空间，而是基于 surface 结果做结构约束过滤。
   - include relation 条件通常与当前候选集做交集。
   - exclude relation 条件从当前候选集中删除命中的元素。

3. `Intention Executor` 放在最后执行。
   - intention 条件代价最高，可能调用 LLM 或语义判别模型。
   - 将它放在最后可以让输入 candidate set 尽量小，从而控制 LLM 调用成本和端到端延迟。

### 当前流程的合理性

当前设计对 `intentionCon` 是合理的：先用低成本的 surface/relation 条件缩小候选集，再让 LLM 或语义模型处理少量候选，可以显著降低成本。

当前流程也便于实现和解释：

- Stage 1 做高召回。
- Stage 2 做结构过滤。
- Stage 3 做高成本语义判别。

### 当前流程的问题

当前 `surfaceCon -> relationCon` 的串行分离过于刚性。它默认一个代码元素必须先被 surface 直接召回，后续 relation 只能在这个候选集合内部过滤。

这会遗漏一种常见的代码搜索场景：query 中的多个关键词概念可能分布在同一段局部调用链或代码子图中，而不是集中出现在同一个代码元素上。

例如 query 表达的是“优化磁盘 I/O 性能”，可以得到三个概念组：

```text
K1 = {disk, swap}
K2 = {I/O, read, write}
K3 = {performance, buffer, async, sync}
```

组内关键词是 OR 关系：

```text
R1 = search(disk OR swap)
R2 = search(I/O OR read OR write)
R3 = search(performance OR buffer OR async OR sync)
```

但组间不应该只是普通交集：

```text
R = R1 intersect R2 intersect R3
```

因为某个代码元素 A 可能只直接命中 `K1`，但它的 caller/callee 或若干跳邻居 B 直接命中 `K2`。如果 A 和 B 位于同一条调用链或局部代码关系图中，并且距离足够近，那么 A 也应该被视为与 `K2` 有关。

普通交集会丢掉这类候选，导致端到端召回不足。

## 2026-07-09 — vNext proposal：图感知 AND(n) 检索逻辑

### 修改动机

新版本需要引入一种专门面向代码搜索的“与逻辑”，暂定为：

```text
AND(n)
```

其中 `n` 表示代码关系图中的最大 hop count。

`AND(n)` 的目标是让多个关键词概念组在局部代码图中共同满足，而不是强制同一个代码元素直接命中所有概念组。

### AND(n) 的语义

对于候选代码元素 A 和关键词组 Ki：

- 如果 A 自身直接命中 Ki，则认为 A 满足 Ki。
- 如果 A 自身没有直接命中 Ki，但在 hop count <= n 的代码关系邻域内，可以找到某个代码元素 B 直接命中 Ki，则也认为 A 满足 Ki。
- 当 A 对所有关键词组都满足时，A 被保留。

当 `n = 0` 时：

```text
AND(0) == 普通集合交集
```

因此 `AND(n)` 是普通 AND 的图感知扩展。

### 形式化描述

给定关键词组：

```text
K1, K2, ..., Km
```

每个关键词组先执行 OR 搜索：

```text
Ri = search(terms in Ki)
```

基础版本可以使用统一 hop count 对每个结果集做图邻域扩展：

```text
Expand(Ri, n) = { x | x in Ri or distance_graph(x, y) <= n for some y in Ri }
```

最终候选集为：

```text
R = Expand(R1, n) intersect Expand(R2, n) intersect ... intersect Expand(Rm, n)
```

但更细粒度的版本应该支持 group pair 级别的 hop count。原因是不同关键词组之间的语义耦合强度不同：

- `disk` 与 `I/O` 在“优化磁盘 I/O 性能”这个 query 中是强相关关系，应使用更小 hop count，避免引入过远的弱相关代码。
- `disk` 与 `performance` 的关系相对更间接，可以允许稍大的 hop count，让 buffer、async、sync 等性能实现细节通过局部调用链被召回。
- `I/O` 与 `performance` 也可能是中等或强相关关系，具体取决于 query 上下文。

因此最终执行时，判断候选 A 是否满足关键词组 Ki，不再只看一个全局 `n`，而是根据 A 已经覆盖的其他 group Kj，使用 pairwise hop count：

```text
hop(Ki, Kj) = pairwise_hop_count(Ki, Kj) or default_hop_count
```

候选 A 可以通过与某个命中 Ki 的元素 B 相连来补齐 Ki，但这个连接距离必须满足对应 group pair 的 hop 限制。

### 示例

query：

```text
Optimize disk I/O performance
```

关键词组：

```text
K1 = {disk, swap}
K2 = {I/O, read, write}
K3 = {performance, buffer, async, sync}
```

假设：

- A 直接命中 `disk`，因此 A 属于 `R1`。
- B 直接命中 `read/write`，因此 B 属于 `R2`。
- A 和 B 在调用图上距离为 2。
- `hop(K1, K2) = 2`。
- `hop(K1, K3) = 4`。
- `hop(K2, K3) = 3`。

则：

- A 虽然不直接属于 `R2`，但 A 在 `hop(K1, K2)` 允许的 2 跳内能到达 B，因此 A 可以通过 B 补齐 `K2`。
- B 虽然不直接属于 `R1`，但 B 在 `hop(K1, K2)` 允许的 2 跳内能到达 A，因此 B 可以通过 A 补齐 `K1`。
- 如果 A 或 B 还能通过自身或邻居满足 `K3`，则它们可以进入最终候选集。

### 建议的新流程

新版本不再简单地让 `Surface Executor` 和 `Relation Executor` 完全串行分离，而是在 Intention 之前新增一个图感知候选合并阶段：

```text
Natural Language Query
  -> SemCon Extraction
  -> SemQL Composition
  -> Keyword Group Expansion
  -> Graph-Aware AND(n) Candidate Merge
  -> Explicit Relation Filter
  -> Intention Executor
  -> Final Results
```

其中：

- `Keyword Group Expansion` 负责把 query 中的核心概念拆成关键词组，并为每个概念生成上下文相关扩展词。
- `Graph-Aware AND(n) Candidate Merge` 负责执行组内 OR、组间 AND(n)。
- `Explicit Relation Filter` 继续处理明确的结构约束，例如指定 caller/callee、entry point、leaf、file/container/type 等。
- `Intention Executor` 仍然保留在最后，控制 LLM 成本。

### 需要修改的数据结构

现有 surface condition 是扁平关键词结构。新版本建议增加 `keyword_groups` 和 `group_logic`。其中 `property` 应该支持 group 级配置：顶层 `property` 只作为兼容旧 schema 的默认值，每个 `keyword_group` 可以单独声明 `include` 或 `exclude`。这样才能表达 `k1 AND_HOP k2 AND NOT_HOP k3` 这类查询。

`group_logic` 不应只支持一个全局 `hop_count`，还应拆成多个逻辑算子。正向 include groups 使用 `and_hop`，排除 groups 使用独立的 `not_hop`。`and_hop` 内只声明 include group 之间的 pairwise hop count，不应混入 exclude group。

```json
{
  "type": "surface",
  "property": "include",
  "keyword_groups": [
    {
      "group_id": "k1",
      "property": "include",
      "concept": "disk",
      "terms": ["disk", "swap"]
    },
    {
      "group_id": "k2",
      "property": "include",
      "concept": "I/O",
      "terms": ["I/O", "read", "write"]
    },
    {
      "group_id": "k3",
      "property": "exclude",
      "concept": "performance",
      "terms": ["performance", "buffer", "async", "sync"]
    }
  ],
  "group_logic": [
    {
      "op": "and_hop",
      "groups": ["k1", "k2"],
      "default_hop_count": 3,
      "graph_scope": ["call"],
      "pairwise_hop_counts": [
        {
          "groups": ["k1", "k2"],
          "hop_count": 2,
          "reason": "disk and I/O are strongly coupled in this query"
        }
      ]
    },
    {
      "op": "not_hop",
      "groups": ["k3"],
      "default_hop_count": 1,
      "graph_scope": ["call"],
      "reason": "exclude performance tuning symbols and their close call-chain neighbors"
    }
  ]
}
```

执行时规则：

- group 自身存在 `property` 时，以 group 级 `property` 为准。
- group 未声明 `property` 时，继承 surface condition 顶层 `property`。
- `and_hop` 只引用 include groups，执行组内 OR、组间图感知 AND。
- `not_hop` 只引用 exclude groups，从正向候选集中删除自身或 hop 邻域内命中 exclude group 的候选。
- `and_hop.pairwise_hop_counts` 只描述 `and_hop.groups` 内部的 group pair。
- 如果 include group pair 声明了 `pairwise_hop_counts`，使用该 pair 的 `hop_count`。
- 如果 include group pair 没有声明 pair 级规则，使用该 `and_hop` 算子的 `default_hop_count`。
- 如果 `and_hop.default_hop_count = 0` 且没有 pair 级覆盖，则该 `and_hop` 退化为普通 AND。
- pair 是无向的，`["k1", "k2"]` 与 `["k2", "k1"]` 表达同一个约束。

### include / exclude 解析语义

对于自然语言查询：

```text
Find disk I/O related code but not performance tuning code
```

可以解析为：

```text
include: K1 = {disk, swap}
include: K2 = {I/O, read, write}
exclude: K3 = {performance, buffer, async, sync}
```

逻辑表达为：

```text
AND_HOP(K1, K2) AND NOT_HOP(K3)
```

执行步骤：

1. 对每个 group 内部执行 OR 搜索。
2. 对 include groups 执行 pairwise `AND_HOP` 合并，得到正向候选集。
3. 对 exclude groups 执行 `NOT_HOP` 删除：
   - 如果候选自身命中 exclude group，删除。
   - 如果候选在 `exclude_hop_count` 或默认 hop 范围内连接到 exclude group 的命中元素，删除。
4. 将剩余结果交给显式 relation filter 和 intention executor。

为了避免 exclude 过度删除，建议使用独立的 `not_hop` 算子配置排除范围：

```json
[
  {
    "op": "and_hop",
    "groups": ["k1", "k2"],
    "default_hop_count": 3,
    "graph_scope": ["call"]
  },
  {
    "op": "not_hop",
    "groups": ["k3"],
    "default_hop_count": 1,
    "graph_scope": ["call"]
  }
]
```

默认建议：

- include 的 hop count 可以稍大，用于提高召回。
- exclude 的 hop count 应更保守，避免因为远距离弱相关节点误删正确结果。
- 当 query 明确表达强排除关系，例如“not logout”或“exclude test code”，可以将对应 exclude group 的 hop count 设置为 `0` 或 `1`。

### 需要新增或调整的模块

1. 新增 `GraphAwareSearchExecutor` 或 `AndHopExecutor`。
   - 输入 SemQL 中的 `keyword_groups`。
   - 对每个 group 独立执行 surface 搜索。
   - 调用代码关系图做 `Expand(Ri, n)`。
   - 对扩展后的 group 结果做交集。
   - 输出最终候选集和覆盖证据。

2. 扩展 `RelationGraphStore`。
   - 新增通用邻域查询接口。
   - 支持从一组 symbol_id 出发，在调用图中查找 `n` 跳内邻居。
   - `graph_scope` 只支持 `call` 和 `import`；同文件关系在 import/file scope 下按 `hop_count = 0` 处理。

3. 调整 SemQL 生成逻辑。
   - LLM 抽取 SemCon 时需要区分“概念组”和“组内扩展词”。
   - SemQL Composer 需要保留 `keyword_groups`，不能把所有词完全拍平成一个关键词列表。

4. 保留现有 Relation Executor。
   - 新的 AND(n) 不是替代所有 relation 条件。
   - 它主要解决 surface 概念之间的图邻域满足问题。
   - 明确的结构过滤仍然由 Relation Executor 处理。

### 结果证据与打分

新版本需要记录候选为什么被保留：

```json
{
  "symbol_id": "123",
  "coverage": {
    "k1": {
      "match_type": "direct",
      "matched_term": "disk",
      "distance": 0
    },
    "k2": {
      "match_type": "graph_neighbor",
      "matched_term": "read",
      "neighbor_symbol_id": "456",
      "distance": 2
    }
  }
}
```

打分应区分直接命中和图传播命中：

```text
group_score = direct_score                         if direct match
group_score = direct_score_of_neighbor * decay^d   if graph-neighbor match
```

其中：

- `d` 是图距离。
- `decay` 是距离衰减系数，例如 `0.7`。
- 直接命中应优先于远距离传播命中。

最终排序可以先采用保守公式：

```text
final_score =
  average(group_score)
  + direct_match_bonus
  + coverage_bonus
  + relation_proximity_bonus
```

### 实现优先级

1. 实现 `AND(0)`，确保它与普通交集行为一致。
2. 实现基于调用图的 `AND(n)`，先支持 `graph_scope = ["call"]`。
3. 增加 coverage evidence，记录每个候选满足各关键词组的方式。
4. 增加距离衰减打分。
5. 补充 `graph_scope = ["import"]`，并将同文件关系作为 `hop_count = 0` 的特殊情况处理。
6. 在端到端评测中比较普通 AND 与 `AND(n)` 对 Recall@K、MRR、nDCG@K、Bundle Hit Rate 的影响。

### 预期收益

该修改可以提升复杂 query 的召回质量，尤其是以下场景：

- 多个关键词概念分布在局部调用链中。
- query 描述的是一段协作逻辑，而不是单个函数名。
- 目标代码元素自身命名不完整，但其 caller/callee 暴露了关键语义。
- Agent 需要的是相关代码上下文，而不是孤立的单点代码块。

从论文角度看，`AND(n)` 可以作为 SemQL 2.0 的图感知布尔算子，说明本项目不是简单叠加 lexical search、dense search 和 relation filter，而是在代码图上重新定义了适合 Agent-oriented Code Search 的组合检索语义。

## 2026-07-14 — Planner 模块解耦 SemCon 解析与查询执行

### 修改动机

原有 `SemQLComposer` 直接把三类 SemCon 合并成一个全局 `semQL.json`。这种方式在流程较小时比较直接，但随着 surface、relation、intention 的 schema 和执行语义分别演进，会出现以下问题：

- 全局 Composer 需要理解三类条件的字段、默认值和执行细节，职责持续膨胀。
- Executor 仍需从全局嵌套结构中寻找自己关心的字段，规划逻辑与执行逻辑混在一起。
- 任意一种 SemCon schema 发生变化，都可能影响 Composer、公共解析工具和其他 Executor。
- 合并后的 SemQL 难以单独阅读、测试和复用，也不便于判断某个领域计划是否正确。

因此将 `semQL_composer` 改造成查询规划入口，并进一步拆分为三个领域 Planner。Planner 位于 SemCon 抽取和 Executor 之间，只负责把原始条件规范化为简洁、稳定、可执行的领域计划，不负责访问索引、代码图或调用模型执行检索。

### 目标结构

```text
Natural Language Query
  -> SemCon Extraction
  -> QueryPlanner
       -> SurfacePlanner   -> surface_semql.json
       -> RelationPlanner  -> relation_semql.json
       -> IntentionPlanner -> intention_semql.json
  -> 对应领域 Executor
  -> Final Results
```

`QueryPlanner` 只负责编排三个 Planner，并输出 `query_plan.json` 清单。每个 Planner 只读取对应类型的 SemCon：

- `SurfacePlanner`：解析关键词、同义词、include/exclude、匹配类型和代码元素类型，生成词法召回与集合合并计划。
- `RelationPlanner`：解析 caller、callee、role、file/container、CodeQL 和其他结构约束，生成关系过滤计划。
- `IntentionPlanner`：解析功能需求和查询语义，只根据原始 query 与 intention 条件构造 `semantic_text`、terms 和 include/exclude 需求，生成高成本语义判断计划。

三类领域计划之间不复制对方的条件。这样可以保持每个 SemQL 文件简洁易读，并让字段解析器与默认值收敛在所属 Planner 中。

### 设计边界

Planner 与 Executor 的职责边界如下：

- Planner 做 schema 解析、字段规范化、默认值补齐和逻辑计划生成。
- Executor 消费已经规范化的领域计划，负责索引查询、集合运算、代码图遍历、向量过滤和 LLM 判断。
- Planner 不读取 `symbols_index.json`、`codegraph.sqlite` 或 embedding 模型，也不直接返回代码候选。
- Executor 不再长期承担 SemCon schema 兼容与字段猜测逻辑。

这一边界的目的不是增加一层简单转发，而是建立稳定的执行契约：上游 SemCon schema 变化主要由对应 Planner 吸收，下游 Executor 只围绕明确的计划模型实现执行语义。

### 当前落地状态

当前已经新增以下结构：

```text
query_processing/
  plan_models.py
  planners/
    base.py
    query_planner.py
    surface_planner.py
    relation_planner.py
    intention_planner.py
```

主流程目前采用迁移期双写策略：

- 新链路生成 `query_plan.json`、`surface_semql.json`、`relation_semql.json` 和 `intention_semql.json`。
- 旧链路继续生成 `semQL.json`，现有 Surface、Relation、Intention Executor 暂时仍消费这个兼容文件。
- `semQL_composer.py` 保留为兼容入口，内部委托给新的 Planner，避免一次性修改所有调用方。

因此当前状态是“Planner 已落地、Executor 输入迁移尚未完成”，不是已经完全移除旧的统一 SemQL。

### Surface schema 接入状态

Planner 改造最初先覆盖旧的扁平 SurfaceCon；在实际 SemCon 抽取已经切换到新版 schema 后，`SurfacePlanner` 也已接入 `keyword_groups` 与 `group_logic`：

- 从每个 keyword group 分别读取 `keywords` 和 `synonyms`，组内构造 OR term expression。
- 保留 group 级 `group_id`、`property` 和 `reason`，不把概念组语义只拍平成一个词表。
- 规范化 `graph_scope` 和 `pairwise_hop_counts`，并过滤无效 group 引用与负 hop count。
- 旧的顶层 `keywords/synonyms/property` 输入会转换成一个 legacy keyword group，不再与新版 group 逻辑共用 condition 级 property 推断。

这次接入只负责生成 group-aware surface plan。Graph-aware AND(n)、pairwise hop 的实际图遍历、`NOT_HOP` 和 coverage evidence 仍属于 Surface–Relation 协作执行区，而不是 Planner 本身。新版 surface 字段的变化也没有要求 `RelationPlanner`、`IntentionPlanner` 理解这些字段，符合领域解耦目标。

### 后续迁移顺序

1. 让 Surface Executor 直接消费 `surface_semql.json`，移除其中对全局 `semQL.json` 的字段解析。
2. 让 Relation Executor 直接消费 `relation_semql.json`，保持 caller/callee/role 等结构语义不变。
3. 让 Intention Executor 直接消费 `intention_semql.json`，统一 Cluster、Term Embedding 与 LLM Judge 的查询输入。
4. 在 Executor 迁移稳定后移除双写逻辑和旧 `semQL.json` 兼容层。
5. 让 Surface Executor 使用 `keyword_groups` 与 `group_logic` 执行 Graph-aware AND(n)，并补充 coverage evidence。

### 预期收益

- SemQL 从一个全局混合结构变为三个领域执行契约，更短、更易读。
- schema 变化的影响范围被限制在对应 Planner 和 plan model 内。
- Executor 专注检索和过滤，不再承担输入协议解析。
- 每个 Planner 可以独立进行单元测试，错误更容易定位到抽取、规划或执行阶段。
- 为后续 surface 与 relation 的协作执行保留空间，同时不把三类条件重新耦合进一个庞大 Composer。

## 2026-07-15 — SurfacePlanner 分层布尔语义与跨 Condition 合并

### 修正原因

新版 SurfaceCon 的 `property` 位于 keyword group，而不是 condition。一个 condition 可以同时包含多个 include groups 和 exclude groups，因此不能再把整个 condition 推断成 include 或 exclude。旧实现中的 `_resolve_clause_property()` 会把混合 condition 错误地整体归入 include，造成 exclude group 被当作正向召回条件。

### 四层执行语义

Surface plan 改为显式表达四个层级：

1. **Term 层**：同一个 keyword group 内的 keywords 与 synonyms 执行 OR。
2. **Group 层**：同一个 condition 内的 include groups 执行 Graph-aware `AND(n)`；单 group 退化为 identity。
3. **Condition 层**：exclude groups 先通过 OR 构造负向集合，再从该 condition 的正向结果中 subtract。
4. **跨 Condition 层**：具有相同兼容键的 condition 结果做 intersection，不同兼容键的结果做 union。

兼容键定义为：

```text
non-code-element: match_kind
code-element:     (match_kind, normalized code_element_types)
```

因此两个 `code_element + function` condition 会做交集；`function` 与 `method` 会沿用现有类型规范化规则进入同一兼容组；`code_element + class`、`code_snippet` 等不同兼容组与前述结果做并集。

### 新的 Condition Plan

每个 surface condition 最多生成两个 clause：

```text
surface_i_include
  group 内 OR
  include groups 间 AND_HOP

surface_i_exclude
  group 内 OR
  exclude groups 间 OR，形成负向集合

condition_result
  include_result - exclude_result
```

例如：

```text
k1 include = login OR auth
k2 include = user OR account
k3 exclude = logout OR signout
```

生成语义：

```text
AND_HOP(k1, k2) - OR(k3)
```

即先让 login/auth 与 user/account 两个概念组在允许的代码图距离内共同满足，再移除 logout/signout 命中的结果。

### Hop 默认值

`group_logic` 新增 `default_hop_count`，供没有 pairwise override 的 include group pair 使用。Planner 继续支持已有 SemCon：字段缺失或非法时使用保守默认值 `0`，即退化为普通严格交集；有效的 `pairwise_hop_counts` 优先于默认值。

### 兼容与边界

- `_resolve_clause_property()` 已删除，property 始终从 group 读取。
- 旧扁平 SurfaceCon 转换为单个 legacy group，仍支持 condition 级 property。
- 只有 include group 可以进入 `group_logic`，exclude group 引用会在规划阶段过滤。
- 只有 exclude group 的 condition 会标记为 `exclude_only`，由顶层 condition expression 记录，供 Executor 在已有正向候选上应用。
- 本次完成的是 plan 语义和输入契约；真正的 AND(n) 图遍历与 coverage evidence 仍由后续 Surface Executor 实现。

## 2026-07-15 — Planner 搜索规划主链路

在线查询现在按 `Query → SemCon → QueryPlanner → Domain Planner → Logical Plan → Executor` 组织。`QueryPlanner` 将三类条件交给 `SurfacePlanner`、`RelationPlanner`、`IntentionPlanner`，分别生成独立且可测试的执行契约。

- Surface plan：group 内 terms 做 OR，include groups 做 AND(n)，exclude 做 subtract；兼容的 condition 取交集，不同 match/type 组取并集。
- Relation plan：规范化 caller、callee、role、file/container 等结构约束。
- Intention plan：统一聚类、项目 Term Embedding 与 LLM Judge 所需的语义输入。
- 当前仍双写旧 `semQL.json` 供 Executor 兼容；后续 Executor 将直接消费领域计划。
- 下一阶段在 Logical Plan 与 Executor 之间加入 cost-aware Optimizer，根据候选规模、索引成本和模型成本生成 Physical Plan：优先执行倒排索引、类型等低成本高选择性过滤，将图扩展、Embedding、聚类和 LLM Judge 等重步骤尽量后置。

实际 login/user 样例当前生成 `surface_0_include = AND_HOP(k1, k2)`、`exclude_clause = null`、`result_expression = identity(surface_0_include)`；文档中的 exclude subtract 与跨 condition 合并均明确作为扩展示例，不冒充该次实际输出。

## 2026-07-16 — Surface Executor 直接执行领域计划

Surface Executor 已改为直接消费 `surface_semql.json`，不再解析旧的统一 SemQL。执行器严格按 Term OR、Group AND(n)、Condition subtract、跨 Condition intersect/union 四层计划执行，并继续输出兼容的 symbol 列表。

- 现有 ngram、缩写扩展、项目 embedding 子词过滤继续由 `FullTermMatcher` 复用；类型过滤直接使用 Planner 规范化后的 `code_element_types`。
- `graph_scope=["call"]` 在 Surface 阶段按无向调用链距离解释：A 调用 B 与 B 调用 A 均视为一跳，caller/callee 方向留给 Relation Executor。
- 新增 `surface_group_search_results.json`，保存 term OR 与 condition 类型过滤后的逐 group 直接命中；该产物位于 clause 的 identity / OR / AND(n) 之前，便于对照分析各概念组的原始召回。
- 新增 `surface_evidence_hop_0.json`，按 condition/group 记录查询 `term`、实际 `matched_term`、direct/graph_neighbor、距离和邻居 symbol。
- `code_snippet`、`code_line` 与非空 `code_text` 暂不执行，当前返回明确 warning，并保留后续专用搜索 Executor 的 TODO。

## 2026-07-20 — CodeQL 数据库构建对比链路

新增 `codeQL/`，以 CodeQL database 和项目级批量查询替代逐 symbol 的 Java LSP
请求，并复用 `init.code_db.CodeDatabase` 输出同 schema 的
`codegraph.codeql.sqlite`。当前 Java 查询覆盖文件、符号、import、调用边、类型
继承/实现和方法 override；转换阶段通过 stable key 哈希映射完成线性时间关联，
同时输出逐阶段耗时，便于后续和 LSP 链路比较覆盖率与构建成本。

## 2026-07-21 — Relation Executor 直接执行领域计划

Relation Executor 已改为直接消费 `relation_semql.json`，不再从统一 SemQL 中反向
解析 property、caller、callee 和 role。Planner 输出 clause 内 AND、include clause
INTERSECT、exclude clause UNION 后 subtract 的显式集合计划。

- `file_path` 先做低成本候选收缩，graph role、caller、callee 在缩小后的集合上依次执行。
- caller/callee 复用 `codegraph.sqlite` 优先、LSP fallback 的既有查询内核，并在一次执行中复用图数据库连接与 implementation relation 缓存。
- 调用方未传入 `graph_store` 时先初始化连接，随后仍统一调用 `filter_candidates_with_store()`；不再维护第二套“自行连接并过滤”的包装函数。
- `file_path` 显式区分源文件与目录/package：文件使用精确或路径后缀匹配，目录使用路径段/目录前缀匹配。
- caller/callee 的 file 部分始终按“函数所在文件名”解释；只有进入 LSP fallback 时才解析成绝对路径。
- caller/callee 不再携带 condition 级 hop count，调用深度统一由 Relation Executor 的 `layer` 控制。
- graph role 的 include 过滤保留非函数候选；exclude 只返回真正具有目标图角色的函数，避免误删其他代码元素。
- Relation Executor 的 `graph_role` 过滤测试已通过：单元测试覆盖 `entry_point` 命中及非函数候选在 include/exclude 下的保留差异；真实项目 login 样例将 82 个 Surface 候选过滤为 24 个 entry-point 候选，执行过程无 warning。
- 当前 RelationCon 未启用的 container/code element type 不再写入 relation plan。
- `code_ql` 暂时只保留计划与未执行 warning；code_ql-only exclude 不会误删全部候选。

## 2026-07-23 — Intention Executor 混合语义决策与灰区 LLM

Intention 链路已改为直接消费 `intention_semql.json`。`IntentionPlanner` 从 include /
exclude IntentionCon 的 action、object 和 keywords 分别构造 `include_terms`、
`exclude_terms`，同时生成 Cluster、Term Embedding、动态分布和 LLM Judge 的物理
执行策略；Executor 只按计划执行，不再解析旧统一 SemQL 或自行决定阈值。

执行过程采用 `Cluster → Term Embedding → 三路决策 → Gray-only LLM`：

- Cluster 只有在候选数达到计划门槛时运行；cluster 数量不超过 2 或分差过小时不
  丢弃任何簇。正常情况下低分簇进入 rescue pool，而不是在候选级 Embedding 之前
  不可逆删除，因此 `include` 高但所在簇低的单个候选仍有机会被救回。
- Term Embedding 分别计算 include 平均覆盖分 `I` 和 exclude 任一命中的最高分
  `E`，再结合归一化 Cluster 分数 `C` 得到排序分数 `S`。`E>=0.60` 直接丢弃，
  `I>=0.55 && E<0.35` 直接保留，`I<0.20` 且无 Cluster 支持冲突时直接丢弃。
- 冲突采用有方向的语义：强 Cluster 支持但候选级 include 很弱，或 include 较高
  且 exclude 落入 `[0.35,0.60)`，都会进入 `gray_conflict`；低 Cluster 不反向
  否定高 include，因为候选级 Embedding 是更细粒度信号。
- 绝对规则未决的候选只有在原始候选数、未决候选数和 `Q90(S)-Q10(S)` 稳健跨度
  均达到门槛时才使用动态分布。Q80 以上可在满足绝对软下限后自适应保留，Q40
  以下只有同时满足绝对弱相关条件才丢弃，其余进入 high/middle/low 灰区；同分
  容差避免百分位边界产生不稳定硬过滤。
- LLM Judge 只接收各类灰区候选，优先处理 conflict 和 high gray，每批最多 5 个
  代码元素；`uncertain` 或调用失败按计划默认 fail-open 保留。明确正向不重复调用
  LLM，明确负向也不会进入高成本阶段。

执行额外保存 Cluster rescue、Embedding gray zone、各阶段 discarded 结果和
`intention_execution_report.json`，用于分析每个候选经过绝对规则、动态分布与
LLM 后的完整去向。
