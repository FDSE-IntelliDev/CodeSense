# 文档索引

| 文档 | 什么时候看 |
|---|---|
| [为什么研究两阶段检索](papers/2026-12-15-why-two-stage-codegen.md) | 从单轮定位、漏项分布到一次执行反馈的研究假设与实验证据 |
| [论文实验资料索引](papers/reference.md) | 查原报告文件、样本范围、校验值、复算方法和待归档材料 |
| [两阶段代码检索设计](superpowers/specs/2026-12-14-two-stage-evidence-driven-codegen-design.md) | 设计草案，含证据包、反馈修订、融合及实验决策条件 |
| [current-search-pipeline.md](current-search-pipeline.md) | **当前流程**：init、lexical、planned、codegen、共享收尾与降级 |
| [planned-strategy.md](planned-strategy.md) | **planned 详解**：结构化理解、术语接地、统计校验、计划生成执行、目标约束与降级 |
| [Python language adapter 设计](superpowers/specs/2026-11-29-python-language-adapter-design.md) | **首版已实现**：tree-sitter 容错解析、Python 声明与关系、TaskFlow 接入 |
| [Python language adapter 实施计划](superpowers/plans/2026-11-29-python-language-adapter.md) | 11 项任务已实施，含复审修复、TaskFlow 离线证据及既有测试失败说明 |
| [TODO.md](TODO.md) | **接下来做什么**：当前实现基线、优先级、依赖关系与分阶段验收标准 |
| [../ARCHITECTURE.md](../ARCHITECTURE.md) | **入组第一天读**。分层规则、各层职责、planner/executor 契约 |
| [design/](design/) | **下一版设计**：把 query 编译成 QL 脚本（算子编排）。初稿，未实现 |
| [search-pipeline.md](search-pipeline.md) | **已淘汰流程**：重写前 SemCon → SemQL 方案，仅作历史存档 |
| [research-pipeline.md](research-pipeline.md) | SemQL 2.0 的研发研究计划，讲动机和路线 |
| [semql-report.md](semql-report.md) | SemQL 2.0 的完整方案报告 |
| [search-strategy-codegraph.md](search-strategy-codegraph.md) | CodeGraph 的多级降级 + 多信号重排序策略 |
| [../evaluation/codegraph/README.md](../evaluation/codegraph/README.md) | CodeGraph search baseline 运行参数、隔离目录与结果查看 |
| [../evaluation/README.md](../evaluation/README.md) | 轨迹 query 挖掘入口、数据源切换、统一事件缓存和搜索评测 |
| [superpowers/specs/2026-11-27-trace-event-evidence-cache-design.md](superpowers/specs/2026-11-27-trace-event-evidence-cache-design.md) | Trace 事件解析缓存、向后取证与 query 的七区块上下文 |
| [superpowers/plans/2026-11-27-trace-event-evidence-cache-validation.md](superpowers/plans/2026-11-27-trace-event-evidence-cache-validation.md) | 本轮实施、回归检查与 12 条轨迹 / 85 个 episode 的离线回放 |
| [superpowers/specs/2026-11-01-codegraph-search-baseline-design.md](superpowers/specs/2026-11-01-codegraph-search-baseline-design.md) | CodeGraph 原生 CLI、独立索引、命令计时与共享评分契约 |
| [superpowers/plans/2026-11-01-codegraph-search-baseline.md](superpowers/plans/2026-11-01-codegraph-search-baseline.md) | CodeGraph baseline 的五项实现任务及验收记录 |
| [schemas/](schemas/) | 某个产物文件的数据结构，以及改它要同步动哪些函数 |
| [decisions/](decisions/) | 想知道「为什么当初这么设计」时翻 |
| [html/](html/) | 生成的可视化报告（聚类流程、系统总览、模型训练等） |
| [../CONTRIBUTING.md](../CONTRIBUTING.md) | 提交前要过哪几条 |

## 文档写在哪

| 内容 | 位置 |
|---|---|
| 项目是什么、怎么跑起来 | 根目录 `README.md` |
| 架构规则和理由 | 根目录 `ARCHITECTURE.md` |
| **还没实现的**设计方案 | `docs/design/`，标明状态 |
| 已确认功能的设计规范与实施计划 | `docs/superpowers/specs/` 与 `docs/superpowers/plans/`，区分设计和实现状态 |
| 操作手册、专题说明 | `docs/` |
| 跨实验的论文证据链与工件引用 | `docs/papers/` |
| 某个产物的数据结构 | `docs/schemas/` |
| 某次设计决策的来龙去脉 | `docs/decisions/` |
| 某个实验为什么跑、结果如何 | `experiments/EXP-XXXX/README.md` |
| 某段代码在干什么 | 代码里的 docstring，**不要**写进 docs/ |

最后一条最容易被违反。文档和代码分开放就一定会不同步，
**能写在 docstring 里的就别写进文档**。
