# Candidate Pool Audit and Within-File Selection Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 固定 A0 的候选预算、文件序列和静态前缀，验证文件内重选能否提高函数召回，同时补足历史回放的验收检查。

**Architecture:** 沿用 V2 的合法候选、结构扩展与 CandidatePoolView。实验先调用线上 A0 构池器，再在离线评估层进行同文件重选。线上保持 V2、A0、默认关闭重排。

**Tech Stack:** Python 3.11、现有 CodeSense QL、pytest、Ruff、JSONL。使用 conda 环境 `codesearch`。

**Spec:** [12 月 13 日候选流水线设计](../specs/2026-12-13-candidate-pipeline-and-evidence-aware-rerank-pool-design.md)。本文是 G2 未通过后的下一轮提案，新增的文件内实验与门槛待审批。

## 复核与优先级

复核产物见 [12 月 14 日报告](../../../outputs/candidate_pool/2026-12-14-independent-review/review.md) 和 [逐题结果](../../../outputs/candidate_pool/2026-12-14-independent-review/case_audit.jsonl)，均为本地忽略产物。

- 144 份脚本、1,728 个实验池复现。除计时和内存外逐项一致。V1 与 V2 的 S5 召回持平，3 个 ultra-codegen 查询的 S5 序列改变。V2 同一上游变更重排预算时，S5 前缀不变。
- A1～A5 均未通过 G2。即使去掉字节门槛，LocBench codegen 两档函数召回仍均低于 A0。A0 的 B=35 是 B=50 的前缀，扩池收益含 15 个额外位置。两档的平均提示词字节相差约 28%～38%，六组池文件精度均下降。
- B=50 时，LocBench 每条路线各有 128 个题目与金标文件对。codegen、ultra-codegen 分别仍缺 25、24 个，其中 20、18 个已存在于合法可选全集 U。先研究选池和排序，暂缓启动第二轮生成脚本。
- 本轮聚焦可控的文件内函数定位，文件召回保持不变是实验约束。跨文件选择作为独立后续问题。

| B=50 | U 中未入池的金标函数 | 其中所属文件已入池 | 保留原文件槽位可新增的理论上限 | 函数宏召回增量上限 |
|---|---:|---:|---:|---:|
| LocBench codegen | 45 | 26 | 18 | 9.96 pp |
| LocBench ultra-codegen | 56 | 44 | 33 | 16.36 pp |
| TaskFlow Python codegen | 14 | 14 | 11 | 20.68 pp |
| TaskFlow Python ultra-codegen | 15 | 14 | 9 | 21.21 pp |

上界仅锁定 S5、文件分布和已有函数金标，不保证类、字节或语义信息。实际实验约束更严。Java 仅 7 题有函数金标，codegen 在 U 外的 18 个函数中 17 个出自同一题。Java 用于迁移检查，单列该题，不据此推广到语言整体。

## Global Constraints

- 本计划的实现和验收只做离线实验，禁止模型、联网、自动重建索引、覆盖旧报告、改线上默认或调整 A0。禁止把 gold、query ID、仓库名、历史得分作为召回特征。
- 固定三个历史输入，K=20、W=35、B∈{35,50}，分别比较 codegen 与 ultra-codegen。沿用原评分器、目标类型、过滤规则及逐题宏平均。保留原始 G2 判定，不追溯修改已失败实验。
- 新的实验参数通过 `scripts/` 顶层常量显式传入。实现置于 `evaluation/`。只对入池项读取源码。每次使用独立 run_id，诊断产物不提交。
- 每个任务先运行指定失败测试，完成后重新验证。记录本任务修改范围，获授权提交时按任务分组，避开工作区中既有改动。

## Review Focus

1. 冻结池有缺行、重复行或历史判断不可重放时，不可因只比较交集而显示通过。
2. 同一 ID 同时来自 S 和 S3、补齐符号缺少 Frag 时，线上和离线的候选、解释及分数必须相同。
3. 同文件没有可交换名额时，不能把同文件金标全部算作可挽回。
4. 只存在投影继承词、同名多宿主方法或无宿主顶层函数时，不得伪造直接名称命中。
5. 小样本、无函数金标和失败的单一数据格，不能通过跨预算拼接或按符号数加权掩盖。

---

### Task 1 — 加固历史核验并复用线上 A0

**Files**　修改 `evaluation/candidate_pool_experiment.py`、`scripts/run_candidate_pool_experiment.py`，新增 `tests/unit/evaluation/test_candidate_pool_experiment.py`。调整 `codesense/search.py`，复用 `_build_v2_rerank_pool_ids`。

**Interfaces**　新增 `validate_sample_keys(expected: set[tuple[str, str]], observed: Sequence[tuple[str, str]]) -> dict[str, object]`，返回 `missing`、`extra`、`duplicates`、`passed`。期望键从 benchmark × routes 构建。

- [ ] 写 `test_missing_or_duplicate_frozen_row_blocks_gate`，删除 1/88 或重复任一行时断言未通过。写 `test_skipped_or_unsupported_blocks_gate`，验证 skipped、无可重放判断、缺路由时列出缺失项并阻止放行。写 `test_existing_run_is_read_only`，同 run_id 重跑抛出 FileExistsError，旧内容不变。
- [ ] 运行 `pytest tests/unit/evaluation/test_candidate_pool_experiment.py -q`，确认上述缺口可复现。当前 G0 仅比较命中的冻结键，输出目录可复用，JSONL 用写模式打开。
- [ ] 在构建字典之前校验原始键，分别检查 88/32/24 个上游及仅 LocBench 的 88 个冻结池。没有冻结参考的迁移集标为未提供。缺失、冲突和不可恢复的样本均阻断验收。新输出目录独占创建，旧样本只读。
- [ ] 增加 `test_online_a0_matches_offline_view`，包含窗口外、双来源、补齐与同分样例。以线上构池函数为有序 ID 基准，断言离线诊断与其 ID、分数、来源、解释一致。在 `codesense/search.py` 中将候选枚举提炼为 `collect_pool_suffix(view, prefix_ids, *, target, excluded_ids) -> tuple[list[int], dict[int, float]]`，避免长期维护两份实现。计时拆开候选枚举与评分、选择、物化和片段渲染。
- [ ] 重跑上述测试及 `pytest tests/unit/test_candidate_pipeline_v2.py tests/unit/evaluation/test_pool_selection.py -q`。验收 144/144、88/88、288/288，原 1,728 个池的有序 ID 和质量指标不能改变。

### Task 2 — 固化逐题损失分解和同文件上界

**Files**　新增 `evaluation/pool_opportunity.py`、`tests/unit/evaluation/test_pool_opportunity.py`，接入 `evaluation/candidate_pool_experiment.py`。

**Interfaces**　`measure_opportunity(*, gold, s0, s5, pool, universe) -> dict[str, object]`。输入金标和按现有身份归一化的各阶段条目，输出逐题文件、函数、类的互斥去向与函数槽位上界。仅在选择结束后调用。

- [ ] 写 `test_loss_partition`，令 G={a,b,c,d,e}、S5={a}、池={a,b}、U={a,b,c}、S0={a,b,c,d}，断言五个桶各 1。写 `test_no_suffix_slot_zero_gain`、`test_two_slots_one_required_gain_one` 和 `test_no_function_gold_is_null`。
- [ ] 运行 `pytest tests/unit/evaluation/test_pool_opportunity.py -q`，先验证缺少该接口。
- [ ] 以 U=S5∪合法后缀，断言 S5⊆池⊆U。分解为 S5 已有、池新增、U 内池外、U 外但 S0 出现、S0 与 U 均无。最后两项仅说明金标位置，归因需结合 target、脚本与索引再查。
- [ ] 每文件 f 计算池后缀槽数 c、池比 S5 新增的不同金标函数数 h、U 内池外同文件金标函数数 m。断言 h≤c，新增上界为 Σ min(m,c−h)。按每题 gold 数归一后宏平均，另报题目与金标对累计值。落盘丢失与新增身份，禁止将上界写成预测收益。
- [ ] 重跑测试并核对上表。另核对 Open-SWE Java 题 `2273191b-e4da-409c-8297-52d6655662e4:task:0` 的原查询、17 个函数标注、base_commit 及 S0 命中，区分答案粒度、脚本遗漏与索引缺失，保留原始基准。

### Task 3 — 固定文件位置的函数重选对照

**Files**　新增 `evaluation/within_file_selection.py`、`tests/unit/evaluation/test_within_file_selection.py`。从 `evaluation/pool_selection.py` 复用 `extract_evidence_summary`。

**Interfaces**　`refine_within_file(*, a0_ids, prefix_count, suffix_ids, suffix_scores, view, strategy) -> tuple[int, ...]`。输入不含标注，输出有序 ID。仅离线注册 Name、NameGraph 两组。

- [ ] 写 `test_locks_prefix_files_and_noncallables`，断言前缀、逐位文件路径、所有非函数槽位、实际总数不变，ID 唯一。写 `test_direct_name_beats_projection`、`test_graph_witness_breaks_tie`、`test_unknown_owner_does_not_merge_functions`、`test_no_signal_preserves_a0`。直接命中和控制组各使用已知 ID 断言有序结果。
- [ ] 运行 `pytest tests/unit/evaluation/test_within_file_selection.py -q`，确认接口缺失。
- [ ] 按 A0 后缀的规范化路径和原 kind 分组。只允许 function、method、constructor 在同路径同 kind 内竞争。排除 S5、无效路径、非法目标、被拒绝项。候选只来自 U，同名不同 ID 分开。每个分组的槽数固定，空路径保持原位。
- [ ] Name 先比较是否直接完整命中自身名称，再按原始静态分降序、ID 升序。NameGraph 在名称和静态分之间加入“存在直接 calls/references 见证且另一端属于 S5”的布尔键。见证必须可从图或可靠端点验证，禁止把关联兄弟、继承词、通用 cohere 当成直接见证。两种策略均只改变成员，原有入选者保留位置，新入选者按竞争顺序填入被替换位置。无变化时原样返回。
- [ ] 重跑测试。补充打乱候选遍历顺序仍返回相同 ID 的测试。记录每次替换的进出 ID、静态分、名称证据和关系端点，实测每组变化率。若没有产生任何替换，标为无有效干预。

### Task 4 — 冻结结果与决策

**Files**　修改 `evaluation/candidate_pool_experiment.py` 与 `scripts/run_candidate_pool_experiment.py`，扩展 `tests/unit/evaluation/test_candidate_pool_experiment.py`。使用独立模式，原 A0～A5 实验入口与输出契约保留。

- [ ] 写 `test_no_cross_budget_cherry_picking`、`test_missing_cell_blocks_promotion`、`test_macro_excludes_empty_gold`。用两策略在不同预算分别获胜的样例验证二者均不能拼接通过。
- [ ] 运行任务 1 的模块测试，确认遇到缺失实验格或异常过线时失败。
- [ ] 固定 144 份上游 × 2 档预算 × 3 组（A0、Name、NameGraph），应有 864 个池。复用同一视图，写入独立 `outputs/candidate_pool/<run_id>/`。脚本顶部以 `EXPERIMENT_MODE` 选择 `legacy_ablation` 或 `within_file`，默认保留原模式，`RUN_ID=None` 自动生成新目录。保存选中 ID、提示词摘要、逐题得失、分仓配对区间、耗时与字节，另存 A0 和入围方案的片段、来源与模型输入哈希，便于后续复用。
- [ ] 拟定离线门槛。全部 12 个数据集×路线×预算格的文件序列、类集合与 S5 前缀保持相同。单一策略各格函数宏召回不降，每档 LocBench 至少一条路线严格改善，TaskFlow 至少一格严格改善，各格平均提示词字节不高于 A0。报告无效干预、每仓贡献、逐题丢失金标，任何缺样均不放行。该门槛针对固定文件实验，单独记账，不把文件持平视为通过原 G2。
- [ ] 运行 `ruff check .`、`ruff format --check .`、`pytest` 和 `python scripts/run_candidate_pool_experiment.py` 的新离线模式。与 12 月 14 日复核基线分别报告环境限制与新增回归。按任务整理变更，产物留在忽略目录。

## 后续决策，不在本轮执行

- **通过**。在固定候选预算下比较 A0 与单一入围策略，使用相同查询、提示词、K、保底和模型设置。以两种不同模型、两路线、72 题、一档预先选定的公共默认预算计算，最多 576 次重排请求。先审批模型、费用与调用上限。现有缓存只有完整请求哈希和模型配置一致时才可复用。记录最终 File/Fn/Cls Recall@20、F1、MRR、延迟、实际用量与回退，按模型分开看。
- **未通过**。保留 A0，停止叠加静态折扣。将 U 内但文件未入池的样本单列，评估跨文件证据选择。只有 U 外的缺失经核实源于脚本检索能力不足，才为 P2 检索后补搜另写设计，并在相同两轮模型预算下对比 ultra-codegen。
- **发布前**。反事实回放无法验证新生成提示词。另行审批小规模真实查询，记录末尾截断率、降级率、S 大小、重排前后质量、Intent 触发与实际费用。不得依据池召回自行切换默认策略或预算。
