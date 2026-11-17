# evaluation/

Claude Code 搜索 baseline 见 [claude/README.md](claude/README.md)，入口为
`scripts/evaluate_claude.py`。使用 `qwen3.7-plus`、独立只读 repo/commit 源码缓存，
每个 query 新会话；报告包含检索指标、累计 token、CLI 与端到端调用时间。
运行前手动编辑入口顶部参数，然后直接执行脚本，与其他 evaluate 入口一致。

研究脚手架：trace 适配、query mining、指标、评测编排和实验归档。

当前 query mining 只读取严格满足 `resolved == 1` 的 Open-SWE-Traces Java 记录。一条
trace 可以产生多条行为、职责、状态变化或失效机制导向的英语语义 query。
模型输入由完整原始 issue 和每个搜索事件的前一条、当前、后一条 assistant/tool 事件组成；
reference patch 不进入 prompt。

输出使用扁平 schema：每行是一条 query，顶层 `answer` 是该 query 自身的检索答案；同一
trace 的多行共享 `trace_answer`，表示 issue 修复任务的最终答案。新增、删除和测试文件不进入
主答案；函数无法确定时仍保留文件，并令 `functions` 为空。

## 生成语义 query

在 `scripts/mine_trace_queries.py` 顶部填写 `INPUT`、`OUTPUT` 和 `DRY_RUN`。先将
`DRY_RUN = True`，检查 LLM 将看到的 prompt：

```bash
conda run -n codesearch python scripts/mine_trace_queries.py
```

确认 prompt 后，将 `DRY_RUN` 改为 `False` 并设置 `CODESENSE_API_KEY`，即可生成最终
`codesense-semantic-query.jsonl`。缺少有效 patch gold、没有搜索事件、模型返回无效，或 query
退化为文件名、符号名和直接引用关系查找时，该 trace 会按明确的 skip reason 跳过。

每条输出记录的核心结构如下：

```json
{
  "query_id": "trace-1",
  "repo": "owner/repo",
  "issue_statement": "...",
  "query": "Find the logic that can leave navigation state inconsistent ...",
  "answer": [
    {"file": "src/main/java/Navigation.java", "functions": ["afterCursor"]}
  ],
  "trace_answer": [
    {"file": "src/main/java/Navigation.java", "functions": ["afterCursor", "page"]}
  ],
  "source_event_indices": [7, 8, 9],
  "strategy": "semantic-generated",
  "source_events": [],
  "provenance": {"prompt_version": "semantic-query-v1", "query_reason": "..."}
}
```

需要人工审阅 query、patch gold 和原始 trace 时，修改 `evaluation/query_viewer.py` 顶部的
`INPUT`，然后启动动态 JSONL viewer：

```bash
conda run -n codesearch python evaluation/query_viewer.py
```

页面默认监听 `127.0.0.1:8766`，浏览器每两秒重新读取一次 JSONL，因此 query 文件变化后
不需要重新生成静态 HTML。

## 批量搜索评测

`scripts/evaluation.py` 对 query JSONL 中每条记录的顶层 `query` 执行一次评测，并按照
`ROUTES` 分别运行 `lexical`、`planned`、`codegen` 中选定的搜索路径。每条路径保留 Top 20
结果并计算文件级 Precision/Recall/F1；存在函数或类 gold 时还会计算对应的
Precision/Recall/F1，没有对应 gold 时该组指标保持 `None`。
每条 query 同时保留两组分数：根级指标只对 query 自身的 `answer` 评分，
`query_plus_trace_answer` 则对 `answer ∪ trace_answer` 评分；`trace_answer` 子项单独列出本次
搜索命中的最终答案。route 汇总中的 F1 是各有效 query F1 的宏平均。报告还按 trace 合并
所有 query 的搜索结果，在顶层 `trace_coverage`
记录各 route 对最终答案的覆盖率；该值仅作为下游任务能力的旁证，不替代 query 自身指标。
如果 requested route 降级为其他 route，返回的结果仍参与质量指标，并通过 actual route、
route_fidelity 与 degraded 计数明确标识；抛异常的调用保留错误与耗时，不产生质量指标。

### 返回预算与多 K 指标

所有搜索入口默认上限为20。codegen生成和修复prompt固定要求最多20个候选，运行期也限制为20；
调用方可用`limit=1..20`截取最终结果，`limit=0`保持空返回，codegen不接受大于20的请求。
lexical/planned的显式较大预算不受这一codegen专属上限限制。

成功codegen不足K时，保留原始顺序，使用一次lexical检索去重追加；分数不跨来源混排。
补齐沿用同一hard target，不保证原脚本关系成立。开启`judge=True`时仅判断新增批次一次，
过滤后不足K直接返回，不继续补齐或重新执行脚本。搜索耗时包含补齐和这次可选判断。

两套评测入口默认`SEARCH_LIMIT=20`、`METRIC_CUTOFFS=(1,5,10,20)`；修改预算时也要调整cutoffs，
不能超过SEARCH_LIMIT。`()`禁用多K指标。每个query/route只调用一次公开search，`metrics.at_k`
和`query_plus_trace_answer.at_k`从最终列表前缀计算文件/函数/类Recall及文件MRR。
K按原始代码元素位置计数，不是K个独立文件；同文件的多个命中仍占多个位置，不改变gold分母。

报告的`retrieval_stats`记录请求数、原始数、补齐数、最终数、不同文件数和预算使用率；
underfilled仅表示未达到数量上限，不等同运行失败。成功codegen额外保存`primary.hits/metrics`，
`retrieval_mode`区分纯codegen和混合结果，最终hit的`source`为`codegen`或`lexical_backfill`。
`supplementation`记录是否尝试、接受数量及错误；整路降级仍用既有actual_route/route_fidelity标识，
不冒充成功codegen的primary。汇总分别保留最终与primary分数，新字段缺失的旧报告不补零。
viewer展示数量、多K简表和可折叠的primary结果，补齐来源不会覆盖gold/trace的颜色语义。
各K是一次最大预算结果的前缀，不等同分别请求不同K的独立搜索实验。

运行前直接编辑脚本顶部的 `BENCHMARK`、`PROJECT_PATHS`、`ROUTES` 和模型参数，然后执行：

```bash
conda run -n codesearch python scripts/evaluation.py
```

默认会在 `127.0.0.1:8765` 启动只读的实时结果页，并只在终端打印访问地址，不会自动
打开浏览器。手动打开该地址后，每完成一条 query 就会追加一张结果卡：绿色表示命中的
query answer，紫色表示只命中 trace answer，红色表示未命中的答案，灰色表示额外搜索结果；
页面同时显示每个 route 的 query 指标与 `query + trace answer` 指标。所有卡片都保留在同一
页中，评测结束时展示 route 汇总及逐 trace 的最终答案覆盖情况。
这个轻量页面只在评测进程运行期间提供；如不需要，可将脚本顶部的 `VIEWER_ENABLED` 改为
`False`，端口可通过 `VIEWER_PORT` 调整。viewer 启动、推送或浏览器断连不会中止评测，
也不会影响最终 JSON 报告写出。

评测进程退出后，使用统一离线 viewer 浏览或对比已保存的报告：

```bash
conda run -n codesearch python evaluation/evaluation_viewer.py
```

默认监听 `127.0.0.1:8767`，终端打印地址后由你手动打开，不自动启动浏览器。
入口顶部的 `ROOTS` / `PORT` 可修改扫描目录和端口，默认递归扫描：

- `evaluation/claude/outputs`
- `evaluation/codegraph/outputs`
- `outputs`

页面顶部提供可搜索的分组下拉框，显示文件来源、相对路径、更新时间、query 数与 routes；
单选文件后点击“加载所选结果”。点击“刷新目录”可发现新增或更新的报告，无需重启。
只索引有效评估 JSON，跳过 JSONL、raw/隐藏目录、符号链接及非报告 JSON。
缺失目录视为空；选择后重新读取完整报告，损坏、删除、写入中或渲染失败会提示错误，保留上一次成功展示。

单模式继续展示指标、gold、搜索结果、红绿 diff、摘要及逐 trace coverage，另可折叠查看 script、
primary 与原始 runtime。兼容当前单 query 结构及旧版一个 case 包含多条 `searches` 的结构。
按 Ctrl+C 退出服务。所有离线行为只读取报告，不执行搜索、评分、LLM 或修改结果文件。

### 多报告按 query 对比

在同一页面开启“对比模式”，选择至少两份结果文件，再点击加载。
切回单模式保留第一项选择，目录刷新保留仍存在的选择。旧 `evaluation_compare_viewer.py` 启动包装已删除，
所有评估结果统一通过 `evaluation/evaluation_viewer.py` 进入。

页面按query_id并集对齐，保留首份报告顺序，每个报告内的各route分别成行；一条query下即可比较
文件/函数/类P/R/F1、MRR、多K前缀指标、耗时和返回数量。query自身与query+trace分组展示，
搜索结果、gold diff、补齐前primary、来源和脚本均可折叠查看。根级codegen指标可能包含lexical补齐，
纯codegen表现请查看primary，而不是把混合指标当成原始codegen分数。

缺少结果标记未评测；跳过、运行失败和成功零命中分开；None或未记录字段显示“—”，不补零。
同一query的repo/base_commit、文字、gold、测试文件口径或预算不一致时显示警告并关闭优劣高亮；
计时范围不同只展示原值，不标记谁更快。重复或缺少query_id的报告会明确拒绝，避免按位置或模糊文字错配。
无法对齐 query_id 的旧报告仍可单独查看。各报告原汇总及 trace coverage 独立折叠展示，不在不同样本集之间排名。

Claude 等含 runtime 的结果会在 query 下直接展示模型、input/output/total tokens、API/运行/检索/准备耗时、
轮次和 CLI 费用估计 USD，并保留原始 runtime 折叠。只显示报告记录值，不补算 total tokens 或价格；
失败 query 的已记录成本仍展示，缺失项为“—”，运行成本不作为搜索质量分数或跨口径快慢排名。
`start_evaluation_viewer(path, port=...)`、`start_comparison_viewer(reports, port=...)` 编程接口迁至
`evaluation.viewer`，仍可预载指定文件；实时评估 SSE 保留在该包中。
benchmark JSONL 审阅单独保留在 `evaluation/query_viewer.py`，不纳入综合评估 viewer 包。

Viewer 实现集中在 `evaluation/viewer/`：`reports.py` 适配报告，`comparison.py` 对齐与对比，
`catalog.py` 发现报告，`server.py` / `app.py` 管理离线服务，`page.py` / `runtime.py` 共享页面组件，
`live.py` 提供实时 SSE。综合评估入口仅设置 `ROOTS` / `PORT` 并启动服务；JSONL 查看器独立运行。

项目路径优先使用 `PROJECT_PATHS`；未映射的仓库会在 `evaluation/projects/` 中按
repo/base_commit 查找。提供 commit 时克隆并 checkout 指定版本，未提供时才浅克隆默认分支。
CodeSense 索引保存在
`evaluation/projects/.indexes/`，项目源码、索引和评测输出都不提交到版本库。

## CodeGraph search baseline

使用固定版本的已发布 CodeGraph CLI，逐 query 直接执行一次 `codegraph query`，
结果项名为 `codegraph-search`；不依赖 Agent/MCP，首期不包含 explore，也不要求源码构建。
CLI 安装与 Agent 配置分开，评测不需要运行 codegraph install --yes。
scripts/evaluate_codegraph.py 与现有 evaluation.py 一样使用顶部硬编码参数，
方便直接运行和 IDE 调试；参数由 main() 注入业务对象，不要求命令行参数或另建配置文件。

CodeGraph 与 CodeSense 共用 `evaluation/projects/` 中按 repo/base_commit 命名的源码缓存，
已有目录校验 HEAD 和源码状态后复用，缺失才 clone；不切换已有目录的 HEAD。
原生 init 索引独立放在该项目的 `.codegraph/`，不改写 CodeSense `.codesense/` 或 `.indexes/`。
准备记录放 `evaluation/codegraph/.metadata/`，报告和 raw 放 `evaluation/codegraph/outputs/`；
共享源码缓存与上述运行产物均已忽略。

search_elapsed 只记录启动命令到退出并完整接收输出的时间，停止计时后才解码、解析 JSON、
转换结果、评分和展示；安装、clone、checkout、init 不计入该时间。CodeGraph 报告中的
elapsed/wall_elapsed 只是 search_elapsed 的兼容副本，latency_scope=cli_command。
CodeSense 现有计时字段保持原义，比较时不能忽略两种边界的差异。

评分与汇总已提取到 evaluation/retrieval_metrics.py 和 retrieval_report.py，双方共用文件/函数/类指标和 MRR。
Top K 按原生符号数计算；当前 MRR 按首个 gold 文件命中的 hit 排名计算。
include_test_files 沿用现役 gold 范围语义，不额外删除返回的测试 hit。
报告兼容已有离线 viewer，不新增实时服务。

详见 [入口说明](codegraph/README.md)、
[spec](../docs/superpowers/specs/2026-11-01-codegraph-search-baseline-design.md) 和
[plan](../docs/superpowers/plans/2026-11-01-codegraph-search-baseline.md)。
修改入口顶部参数后运行 `conda run -n codesearch python scripts/evaluate_codegraph.py`。
已用用户安装的 1.6.2 验证真实 CLI 小样本与索引复用，尚未执行完整 benchmark。
该版本使用用户确认的 `init ROOT --yes`；init 产物留在共享项目的独立 .codegraph/ 中。

## 为什么和 `codesense/` 分开

```
codesense/     核心功能实现  →  研究要做的那件事本身：给一个查询，返回代码元素
evaluation/    研究脚手架    →  为了验证它而搭的架子：算分、跑批、归档
```

依赖方向必须单向：

```
evaluation  ──依赖──>  codesense          ✅
codesense   ──依赖──>  evaluation         ❌
```

`pyproject.toml` 里 `include = ["codesense*"]`，所以 `pip install` 出来的只有核心，
不含本目录。等哪天核心要单独发出去给别人用，别人要的是检索能力，
不是检索能力外加半套评测设施。

反向依赖是悄悄长出来的：某天你在 `codesense/filters/` 里想用一下这里的某个小工具，
import 一下很方便，当时也确实能跑，等半年后要拆才发现核心拖着整个评测层。
**现在拦住比那时候拆便宜得多。**

## 建议放什么

| 文件 | 内容 |
|---|---|
| `models.py` | 评测领域的数据（`EvalReport` 之类），**不要**塞进 `codesense/` |
| `metrics.py` | 指标。代码检索一般用 MRR / MAP / nDCG@k / Recall@k |
| `harness.py` | 读 `data/` 里的标注，对着检索结果算分 |
| `experiment.py` | 跑一次实验并把配置/环境/结果/评分归档到 `runs/` |

指标别写成一排散函数——它们是典型的「有多种做法」，
按 ARCHITECTURE.md 的规则先定一个 ABC 再写实现，之后加指标不用改调用方。

## 归档要有哪四样

跑实验不要在终端里手敲一串参数跑完就完事，三个月后你不会记得当时改过什么。
每次运行往 `runs/<时间戳>-<名字>/` 至少写这四样：

| 文件 | 内容 |
|---|---|
| `config.yaml` | 配置**快照**，不是「用了 default.yaml」——那个文件下周就会被改 |
| `environment.json` | git commit、**有没有未提交的改动**、Python 版本、机器名、时间 |
| `result.json` / `report.txt` | 结果，机器读的和人读的各一份 |
| `metrics.json` | 分数及分子分母 |

`runs/` 已在 `.gitignore` 里，产物不进版本库；`experiments/` 里的配置和结论要进。
