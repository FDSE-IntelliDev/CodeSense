# 两阶段检索论文资料索引

2026-12-15 · [七个研究问题](2026-12-15-why-two-stage-codegen.md) · [修订后的 Spec](../superpowers/specs/2026-12-14-two-stage-evidence-driven-codegen-design.md)

<a id="files"></a>

## 1. 已有实验工件

本表路径均相对仓库根目录下的 `outputs/locbench/`。该目录被 Git 忽略，克隆仓库后不会随代码出现。下方记录文件内容的 SHA-256。引用时附代号、版本、路线、样本代号和阶段，归档时保留原文件名。H11 和 C 使用重评分版，H12 使用计数修正版。

| 代号 | 相对文件名 | 用途 |
|---|---|---|
| D | `locbench_v1_benchmark_raw.jsonl` | 未清洗的查询文本版，固定 query、金标、commit 和切片 |
| N | `codesense-evaluation-qwen37-raw-1214-rerank-no_thinking.json` | 两处思考均关，codegen、ultra-codegen |
| T | `codesense-evaluation-qwen37-raw-1214-codegen-thinking.json` | 仅脚本生成开思考，只有 codegen |
| R | `codesense-evaluation-qwen37-raw-1214-rerank-thinking.json` | 仅重排开思考，本文取两个脚本路线 |
| C | `rescored/claude-evaluation-locbench_raw-qwen37-turn50-1211.rescored.json` | Claude Code，取 claude-search 的重评分结果 |
| H11 | `rescored/codesense-evaluation-qwen37-raw-1211-no_rerank.rescored.json` | 早期无重排，已重评分 |
| H12 | `rescored/codesense-evaluation-qwen37-raw-1212-rerank-no_thinking.counts-fixed.json` | 早期重排，计数修正版 |
| A | `analysis-1214-feedback-review/audit.json` | 末端类型消融、漏项和双脚本融合的逐题数据 |
| Q | `analysis-1214-rerank-thinking/queries.csv` | N、R 两条路线的逐题重排前后结果与重建池 |
| V | `analysis-1214-feedback-review/review.md` | 12 月 14 日复核笔记，用于追溯方法 |
| W | `analysis-1214-rerank-thinking/analysis.md` | 早期重排与耗时分析，含探索性重采样区间 |

<details>
<summary>原始文件校验值</summary>

```text
41a83c4d79a24d3cf3256c7c9fd28d5a7f9d7648bc8083fec3e30be16a4be663  locbench_v1_benchmark_raw.jsonl
1f372c74df1dae8785f8fd70800629874a90ccbc05f3182cfaf5e510d0507ceb  codesense-evaluation-qwen37-raw-1214-rerank-no_thinking.json
8ece957d962e73e50c3e3bb1f06ae4921ed5c60c8d0a127691c9b991c0e5c66e  codesense-evaluation-qwen37-raw-1214-codegen-thinking.json
5810b56d878cf488979312388ab3cc34f535f0ad1f645287e9c7a4092bd7c7ef  codesense-evaluation-qwen37-raw-1214-rerank-thinking.json
1984d8e20e47047531cc4d35de8f17ff0657db913adf5b52189a8cd94955586d  rescored/claude-evaluation-locbench_raw-qwen37-turn50-1211.rescored.json
ad21f34149205293e81a65f5f67b31e5745a22fb7806d83cc19befaa6b6236b1  rescored/codesense-evaluation-qwen37-raw-1211-no_rerank.rescored.json
b1aa8e5576cb3c46f29b521aeb00cfca495e9cc937c1fb93d6762029dccdc943  rescored/codesense-evaluation-qwen37-raw-1212-rerank-no_thinking.counts-fixed.json
c1ae309347511701e261c3cb1392925d8d9de5063b7032fa2a050676b38fa1fb  analysis-1214-feedback-review/audit.json
5d718ff31e92d528788d27e3d523a1d1b20f4508912cf5215dc945b08704cc97  analysis-1214-rerank-thinking/queries.csv
53375d02f4fe64f89636dfb6c7a1b674f97909bd943cacb8e812ab4ad76e606b  analysis-1214-feedback-review/review.md
50357ee0ccc5c3f864b41ceb2898fe59eab4c9ddff1b11e0b90ceb2ed05d1133  analysis-1214-rerank-thinking/analysis.md
```

</details>

V 和 W 用于追溯复核过程。具体数值以对应的逐题数据为准。A 和 Q 来自本地离线分析，包含回放结果。A 的历史生成过程尚无独立的仓库命令可完整重建，下文可从保存的逐题数据重算表格。当前工作区有未提交改动，仅凭 Git HEAD 无法还原当时的完整运行环境。

<a id="cohorts"></a>

## 2. 样本与指标

先按 [benchmark_slices.py](../../evaluation/benchmark_slices.py) 检查唯一 ID 和基准身份，核对 repo、base_commit、query 和规范化后的 answer。完成集使用 `completed_ids`，成功集额外要求指定路线 `route_fidelity=True`。下表校验值取完整 query_id 升序排列，用单个 LF 连接，不加末尾换行，UTF-8 编码后 SHA-256 的前 16 位。

| 样本 | 题数 | 构成 | ID 校验值 |
|---|---:|---|---|
| L44 | 44 | D 的全部 ID。N、T、R 完成，降级保留 | `066e23228bce4ba1` |
| C42 | 42 | L44 ∩ C 的完成集。缺 transformers-22498、pandas-22762 | `26bd02b446dfd080` |
| S30 | 30 | C42 ∩ no_symbol_overlap | `67924861ee7bcfaa` |
| X24 | 24 | C42 ∩ cross_directory | `70acceb72f010036` |
| SX19 | 19 | C42 同时满足以上两个切片 | `8ff3907a497b14fa` |
| H42 | 42 | H12 所有要求路线均有 metrics。缺 transformers-22498、sgkit-447 | `03cc5fa41bfbea0f` |
| N41 | 41 | N 的 codegen 原路线成功 | `0d820730b4922bfc` |
| T43 | 43 | T 的 codegen 原路线成功 | `0c4d52f399d909bd` |
| UN43 | 43 | N 的 ultra-codegen 原路线成功 | `4875e522cab0b9ed` |
| UR41 | 41 | R 的 ultra-codegen 原路线成功 | `dcfecb34d1f0c0dc` |
| NU40 | 40 | N41 ∩ UN43，路线对比 | `946da999343fdf83` |
| NT40 | 40 | N41 ∩ T43，生成思考对比 | `29e1565f7270d643` |
| NR40 | 40 | N41 ∩ R 的 codegen 原路线成功集，双脚本对照 | `2561a09234227eb1` |

- S30 使用 `provenance.diagnostics.leaked_symbol_names` 为空的记录，X24 使用 `prod_dir_count >= 2`。旧笔记的 26 题是另一个口径，在 query 里检索函数末段名子串。差异为 pyopenssl-578、modin-6836、AirbrakesV2-151、uxarray-1144。正式切片沿用 S30。
- 读取 `cases[].evaluation.routes[route]` 的 `metrics` 与 `pre_rerank.metrics`。本轮以 query answer 为金标，使用 `at_k` 的前 K 个原始位置，File 去重路径，Fn 对 Python 采用路径和限定函数名。按题宏平均。完整文件覆盖为 `file_recall == 1` 的题数，至少命中一个为 `file_recall > 0`。样本没有类金标。
- 计时用 `wall_elapsed`，P95 取报告同口径汇总。折算 Token = 未缓存输入 + 1.25 × 缓存写入 + 0.1 × 缓存读取 + 输出。推理 Token 已包含在输出中。只对 usage 可用的题取均值，缺失不补 0。T 缺 synapse-8744 的 usage。
- 先按题算差和均值，再四舍五入。研究记录的百分数与单位为 pp 的差值不可混用。若报告区间，按仓库配对重采样并注明重复次数、随机种子和缺失策略。一次运行的重采样不能估计模型重复生成方差。

<a id="recompute"></a>

## 3. 离线结果如何复算

| 研究问题 | 工件和字段 | 操作 |
|---|---|---|
| 单轮能力与困难子集 | N、C、D | 在 C42 上按 S30、X24、SX19 切片后取最终结果 |
| 漏项分布 | A.`opportunities`、N | N41，`all` 是首轮完整合法集合，`pool` 是重建 S6，各字段只存匹配金标。最终命中取 N |
| 结构线索 | A.`opportunities` | `f0` 是未过滤邻居，`f` 为过滤邻居，`ol` 为成员。取 `(f ∪ ol) − pool`，再减 `all` 得原脚本也没有的项 |
| 自动目标 | A.`target_replay` | 按 `d` 选择 N 或 R 的 Ultra，T 对应普通 Codegen。原约束 `trues/trueb` 和放宽后的 `opens/openb` 分别为 S5/S6，每组依次为文件召回、函数召回、文件 MRR、函数 MRR |
| 同输入程度 | N、R、Q、A | NR40 的完整脚本文本、重建的 `prompt_sha256_replayed`、池 ID 集合 Jaccard 分开比较。Q 的 `off/on` 分别指 N/R |
| 双独立采样 | A.`blind_fusion` | N、R、NR、RN、echo 各含 `ids`、`pool`、`m`。前两项为有序 ID，m 的前四维对应 S5，后四维对应 S6，指标顺序同上一组。回声检查分别比较有序 S5 和无序池成员 |

结构线索诊断使用目标过滤后的脚本结果，前 12 个锚点双向查 calls、references、imports、extends、implements、overrides，排除初始前 20、度大于 50 和 file、field、variable、import。大纲从前 15 名中的类型、前 10 名中方法及构造器的所属类沿 contains 查可调用成员，去掉前 15。该诊断未限制 owner 数、成员数、关系条数或字符数，未把代码片段隐含线索算成命中。

历史融合使用 k=20、主权重 1、辅权重 0.85、共识系数 0.35。各轮先按不带类型权重的分数降序、ID 升序，缺席项贡献为零。取两轮加权倒数排名的较大者加 0.35 倍较小者，除以最大值。用同一 V2 后处理。历史 echo 刻意强制套用公式，保留为反例。

### 最小复算示例

在仓库根目录激活 `codesearch` 后运行。只读取 N 和 A，输出漏项、可见线索、目标消融和静态融合表。无需重新生成脚本或调用模型。

```python
import json
from pathlib import Path
from statistics import mean

root = Path("outputs/locbench")
audit = json.loads((root / "analysis-1214-feedback-review/audit.json").read_text())
report = json.loads((root / "codesense-evaluation-qwen37-raw-1214-rerank-no_thinking.json").read_text())
final = {c["query_id"]: c["evaluation"]["routes"]["codegen"]["metrics"] for c in report["cases"]}
for j in (0, 1):
    counts = [0] * 5
    for row in audit["opportunities"]:
        def matched(field):
            values = row[field][j]
            return set(map(tuple, values)) if j else set(values)

        m = final[row["q"]]
        hits = ({(a["file"], a["function"]) for a in m["matched_functions"]}
                if j else set(m["matched_files"]))
        gold = ({(a["file"], a["function"]) for a in m["gold_functions"]}
                if j else set(m["gold_files"]))
        script, pool = matched("all"), matched("pool")
        assert hits <= pool <= gold and script <= gold
        visible = (matched("f") | matched("ol")) - pool
        parts = [script - pool, gold - pool - script, pool - hits, visible, visible - script]
        counts = [n + len(items) for n, items in zip(counts, parts, strict=True)]
    print(j, counts)  # 文件 [21, 13, 7, 11, 5]，函数 [45, 47, 5, 26, 11]

for mode in ("N", "R"):
    rows = [v for v in audit["target_replay"] if v["d"] == mode]
    for key in ("trues", "opens", "trueb", "openb"):
        print(mode, key, [round(100 * mean(v[key][i] for v in rows), 2) for i in (0, 1)])
for key in ("N", "R", "NR", "RN", "echo"):
    rows = audit["blind_fusion"]
    print(key, [round(100 * mean(v[key]["m"][i] for v in rows), 2) for i in (0, 1, 4, 5)])
```

<a id="cases"></a>

## 4. 固定版本案例与方法资料

| 案例 | 仓库与版本 | 核对点 |
|---|---|---|
| modin-3404 | `modin-project/modin@41213581b974760928ed36f05c479937dcdfea55` | `modin/experimental/xgboost/xgboost.py` 内 DMatrix，另查 `xgboost_ray.py` 的 _get_dmatrix 与调用。源码出现同名标识符不保证索引中存在直接边 |
| pandas-22762 | `pandas-dev/pandas@c8ce3d01e9ffafc24c6f9dd568cd9eb7e42c610c` | `pandas/core/arrays/base.py` 的 ExtensionArray 与金标文件 `pandas/core/arrays/categorical.py`、`pandas/core/series.py` 对照 |

版本以 D 的 base_commit 为准。回放按 `evaluation/projects/.indexes/<owner>__<repo>__<commit>` 寻址，并检查报告中的索引指纹。A 只保存部分检查结果，不能替代源码快照。

| 论文用途 | 可查阅的设计和实现 |
|---|---|
| 数据构建、切片与评分单位 | [Loc-Bench 筛选](../superpowers/specs/2026-12-10-locbench-download-and-filtering-design.md)、[身份回填与重评分](../superpowers/specs/2026-12-12-p0-hit-identity-and-rescore-design.md)、[评分实现](../../evaluation/retrieval_metrics.py)、[切片](../../evaluation/benchmark_slices.py) |
| 基线方法及混杂因素 | [Brief 与 Grounded Probe](../superpowers/specs/2026-12-06-ultra-codegen-brief-and-grounded-probe-design.md)、[实际渲染](../../codesense/ql/probe_model.py)、[公共搜索流程](../../codesense/search.py)、[Claude 评估](../../scripts/evaluate_claude.py)、[CodeGraph 评估](../../scripts/evaluate_codegraph.py) |
| 候选漏斗与消融 | [回放规范](../superpowers/specs/2026-12-12-p1-replay-parity-and-oracle-funnel-design.md)、[V2 窗口解耦](../superpowers/specs/2026-12-13-candidate-pipeline-and-evidence-aware-rerank-pool-design.md)、[回放实现](../../evaluation/script_replay.py)、[候选池审计](../superpowers/plans/2026-12-14-candidate-pool-audit-and-within-file-selection.md) |
| 调用、成本与重排 | [Token 口径](../superpowers/specs/2026-12-08-unified-token-usage-accounting-design.md)、[重排与思考](../superpowers/specs/2026-12-08-tiered-rerank-and-per-stage-thinking-design.md)、[评测入口](../../scripts/evaluation.py) |

其他备查工件包括 `rescored/codegraph-evaluation-locbench-raw.rescored.json`、`rescored/rescore_comparison.json`、`oracle-funnel-qwen37-1211.json` 和 `p15_frozen_rerank/experiment_h5_h6.md`。早期池预算实验涉及旧窗口语义，不能直接套用到 V2。

## 5. 尚待归档的论文材料

- 记录可复现的代码提交、未提交补丁、依赖版本、仓库与索引指纹、数据集来源及使用条件。固定正式开发集、留出仓库、每个子集 ID 清单和指标定义。
- 保存所有对照的配置、提示词模板及其哈希、请求顺序、模型返回、脚本、证据截断统计、候选 ID 与来源。涉及源码的材料按授权范围存放，公开材料剔除密钥与敏感路径。
- 补一条能从原始报告和索引重建 A 的离线命令及一致性测试。冻结 R1、独立第二脚本、规则选择、无执行证据修订、带证据修订和可选 R3 的逐题记录。
- 保留失败与无补充样本、每次实际调用与修复、预计算成本、串行与并行计时、重采样代码和各表生成命令。归档报告时同步校验哈希。不要把已反复用于设计的 44 题当作独立测试集。
