# CodeGraph search baseline 接入设计

日期：2026-11-01。状态：设计已确认并实现；已验证 CodeGraph 1.6.2 的真实小样本与索引复用。
配套计划：[首次实现](../plans/2026-11-01-codegraph-search-baseline.md)、
[共享源码调整](../plans/2026-11-02-codegraph-shared-projects.md)。
2026-11-02 用户确认：共用 evaluation/projects/ 的 repo/commit 源码缓存，允许共享项目内的独立 .codegraph/。

## 1. 目标与已确认的范围

对同一 benchmark 的每条 query 直接执行一次原生 `codegraph query`，记录符号结果、
CLI 搜索调用耗时和检索指标。实验标识固定为 `codegraph-search`。

- 使用固定版本的已发布 CLI，不要求 clone 或自行构建 CodeGraph 工具源码。
- 不通过 Agent 或 MCP 调用，不进行 LLM 改写、多轮搜索、自动重试或降级。
- 暂不接入 `explore`，也不使用它的结果或图扩展补充 query 的结果。
- CodeGraph 与 CodeSense 共用 repo/base_commit 源码缓存；原生索引独立位于项目 .codegraph/。
- 只记录搜索命令的执行时间，Python 后续解析、转换、评分、输出落盘与 viewer 不计时。
- 用户已授权实施；CLI 由用户手动安装，适配器不安装工具或配置 Agent。

CLI 的发布版本、路径、超时等运行参数由执行者在入口脚本顶部填写，不猜测安装版本或机器路径。
若后续发现需要改变上述约束，应先停止并与用户讨论。

## 2. 方案与取舍

采用 Python 调原生 CLI 并解析 JSON。原生解析器、索引、匹配和排序保持 CodeGraph
自身行为，Python 只做进程调用与结果适配。它的代价是每次搜索都包含 CLI 启动和索引打开。

此前考虑过的源码构建路径不再作为前提。常驻 Node bridge/MCP 增加协议和进程生命周期
管理，不属于本期。移植搜索算法会变成另一份实现，不用于本 baseline。

安装 CLI 与配置 Agent 是两件事：安装固定版本的发布包并记录 `codegraph --version`
即可供评测调用，不要求执行会配置 Agent 的 `codegraph install --yes`。
安装、工具版本检测均发生在准备阶段，不在每条 query 内运行 npx、npm 或版本检查。

## 3. 目录、依赖与职责

```text
evaluation/
  projects/                    # 两套评测共用，按 repo/完整 commit 缓存
    <owner>__<repo>__<base_commit>/
      ...目标项目源码
      .codegraph/              # CodeGraph 原生索引
    .indexes/                  # CodeSense 索引
  codegraph/
    __init__.py / models.py / adapter.py / index.py / runner.py
    README.md
    .metadata/                 # adapter 管理的 CodeGraph 索引准备记录
    outputs/
      <OUTPUT 指定的报告文件>
      raw/                     # 每个 case 的 stdout、stderr 与命令信息
  retrieval_metrics.py         # 共享 gold 校验与评分
  retrieval_report.py          # 共享汇总
scripts/
  evaluate_codegraph.py        # 顶部参数、路径引导和调用
```

上述代码已实现。共享 projects/、CodeGraph .metadata/ 和 outputs/ 均忽略。
配置的源码缓存根须位于 evaluation 根内；checkout 在该缓存根内，.codegraph/ 及数据库
须在目标项目内；准备记录和输出须在 CodeGraph 数据根内。测试使用对应的临时目录结构。

依赖方向：CodeGraph runner 依赖公共 evaluation 模块；codesense 核心不依赖 evaluation。
适配代码不进入 codesense/ql/，不随 codesense 核心发布。import 不执行 IO。

## 4. 参数与入口

按用户的调试偏好，scripts/evaluate_codegraph.py 参考 scripts/evaluation.py，使用顶部
集中定义的手动参数，直接运行脚本或在 IDE 中执行，不要求命令行参数、不引入 argparse。
main() 读取这些值，再注入 runner/index manager/adapter；业务模块不读取入口脚本的全局
变量。该入口是用户明确要求的手动参数例外，不改变核心 CLI 的参数规则。
不添加运行配置文件，不把同一运行参数再复制到业务模块形成第二处事实来源。

| 参数 | 契约 |
|---|---|
| BENCHMARK | 必填，现有 JSONL benchmark 路径 |
| CODEGRAPH_BIN | 默认 codegraph；也可填可执行文件路径，不接收 shell 命令串 |
| CODEGRAPH_VERSION | 填已安装的精确发布版本；为空时 main() 在起进程前失败，不使用浮动 latest |
| QUERY_TIMEOUT / INDEX_TIMEOUT | 顶部填写有限正数，分别用于搜索和索引命令 |
| SEARCH_LIMIT | 默认 20，正整数；限制原生 hit 数 |
| QUERY_LIMIT | 默认 0 表示全部；正数取输入前 N 条，并保存实际样本清单 |
| INCLUDE_TEST_FILES | 默认 False，保持现有 gold 范围语义 |
| PROJECTS_DIR | 默认 evaluation/projects/，覆盖值须在 evaluation 根内 |
| OUTPUT | 报告文件路径；默认 evaluation/codegraph/outputs/report.json；显式路径也须位于专属 outputs/ 内 |
| REBUILD_INDEX | 默认 False；设为 True 才显式重建由 adapter 管理的旧索引 |

相对数据路径在 main() 中按仓库根目录解析，不随 IDE/shell 的 cwd 改变；CodeGraph
可执行文件名 codegraph 仍通过 PATH 查找。顶部只定义值，import 不读 benchmark、不查
CLI、不建库。填写后的有效参数写入报告 config，方便复现实验。首期只改变入口参数来源，
不因此自动增加原 evaluation.py 的全部调试开关。

OUTPUT 指定报告文件位置，不改变输入样本或评测条件。初始化失败、安装缺失和版本错误有明确
状态，不隐式安装或升级。原始 CLI 参数不携带 LLM key，本 baseline 不需要模型调用。

## 5. checkout 与索引生命周期

1. 读取、选择 benchmark，要求选中记录的 query_id 唯一且 repo/base_commit/query 有效。
   query 仅 strip 首尾空白，与现有 evaluator 一致；空 query 拒绝。缺少 base_commit 的记录
   记 input_error，不静默搜索默认分支。
2. 复用 evaluation.repo_cache.resolve_repo，projects_dir 默认 evaluation/projects/，不传
   手工项目映射。存在相同 repo/完整 commit 的缓存就复用，不存在才 clone/checkout；
   不切换已有目录 HEAD。同一 repo 的不同 commit 仍使用不同源码缓存。
3. 获取路径后核对实际 HEAD 与请求 commit 对应的完整 SHA，不能把缓存目录名当验证。
   拒绝未提交的源码变化；生成的 .codegraph/ 不当成源码变更。
4. 无索引时执行 init ROOT --yes，在共享 checkout 内生成独立 .codegraph/；
   状态检查为 status ROOT --json，显式重建为 index ROOT --quiet。同版本后续 query 复用。
   这些 flags 对固定 CLI 版本做契约验证，不猜测存在 index-dir 一类参数。
   已核对 1.6.2 不支持 --local-only；用户允许在共享项目内生成 .codegraph/；共享 projects 已忽略。
5. 原生状态检查成功后，原子写 evaluation/codegraph/.metadata/ 下的准备记录：repo、完整源码 commit、
   CLI 精确版本、root/index 路径、初始化参数、完成时间和索引状态。中断不能写成功标记。
6. 复用前验证记录、源码 HEAD、工具版本及原生索引可用状态。记录缺失或身份不一致时明确
   报错；仅 REBUILD_INDEX=True 允许重建对应项目的 CodeGraph 索引，不删除任意外部目录。
7. 同一项目准备结果或准备错误在内存按 repo/完整 commit/CLI 版本缓存。首期串行运行，
   不为每条 query 重复 clone、init 或 sync；搜索方法本身不会建库。

安装、clone/checkout、init 与状态检查均属准备成本，和搜索计时分开记录。评测期间保持
源码和索引稳定，不由适配器启动 Agent/MCP 或额外的更新流程。

## 6. 命令协议、原始结果与计时

搜索使用 argv 列表、shell=False、stdin=DEVNULL、stdout/stderr 分别捕获为 bytes。
命令等价于：

```text
[CODEGRAPH_BIN, "query", "--path", ROOT, "--limit", str(K), "--json", "--", QUERY]
```

cwd 为 ROOT，整条 query 仅一个参数。空格、引号、中文、前导连字符都不能触发 shell 解析。
-- 参数分隔符及各 flag 必须经过固定版本真实 CLI 的一次契约验证。

计时契约：

```text
构造 argv、准备参数与输出管道
开始 perf_counter
启动 CodeGraph → 等待命令结束并完整接收 stdout/stderr
立即停止 perf_counter，得到 search_elapsed
再解码、json.loads、校验、转换、评分、写文件、展示
```

命令自己的进程启动、索引打开、原生搜索、排序、JSON 序列化和输出均计入 search_elapsed。
Python 的 UTF-8 解码、JSON 解析和后续处理不计入。不是检索内核耗时，不通过在调用
adapter.search 外围计时来替代它。成功和失败都携带原始命令耗时。

macOS/Linux 下子进程使用独立会话；超时或用户取消时终止进程组、等待回收，保留部分输出。
首期只承诺本项目使用的 macOS/Linux 环境。无自动重试，无隐藏预热，无搜索结果缓存。

## 7. JSON 与结果契约

原生命令返回 SearchResult 数组，每项有 node 和 score。命令结果和归一化结果采用
frozen dataclass；序列化时才转换为 JSON mapping。

| 类型 | 必要字段 |
|---|---|
| CommandResult | argv、returncode、stdout/stderr bytes、elapsed（原生命令耗时） |
| CodeGraphHit | rank、字符串 symbol_id、name、kind、相对 file、line、score |
| CodeGraphSearchResult | query、hits 元组、route=codegraph-search、command、search_elapsed=command.elapsed |
| IndexInfo | repo、完整 base_commit、root、index_dir、CLI 版本、reused、准备成本 |

原生数组顺序决定 rank（从 1 开始），node.id 保留字符串；name/kind 保留原值；
filePath 归一化为 ROOT 内相对 POSIX 路径；startLine 是 1 起始正整数；score 是有限数值。
不重排、不补齐、不根据 gold 过滤、不把 method 改成 function，不比较跨系统原始分数。
重复项保留原生 K 占位，评分继续按已有去重规则。

node.id/name/kind/filePath 必须非空，startLine 拒绝布尔值；score 拒绝布尔值和非有限值。
允许额外字段并保留完整原始 JSON。路径解析后须仍在 ROOT 内且文件存在，拒绝父目录或
symlink 逃逸。任何一项必要字段非法、stdout 混杂日志或返回数量大于 K，整条 query 为
protocol_error，不跳过坏行后继续评分。转换为 O(K)，不为每个 hit 再读源码或运行 AST。

返回码为 0 且 [] 是正常零命中，参与评分。成功 stderr 中可能存在原生截断提示，保留为
诊断，不能一律视为失败。非零退出即使命令输出可解析 JSON 也记录 command_error。

## 8. 公共评分与报告兼容

将 scripts/evaluation.py 的 gold 校验、_score、_location_metrics 及必要纯函数提取到
retrieval_metrics；将 _trace_coverage、_summarize、耗时汇总及其辅助函数提取到
retrieval_report。原脚本保留同名导入或薄委托，已有行为与测试不变，不从新 runner 反向
导入 scripts，不复制评分实现。本期不顺带重构 Project/LLM 初始化或全部 backend。

双方使用同一 benchmark、样本列表、目标版本、K 和共享 gold：

- 主指标基于 answer；trace_answer、query_plus_trace_answer 和 candidate 标签保持原样。
- 文件、函数、类的 Precision/Recall/F1 和 MRR 与现有实现一致。
- 当前 MRR 是首个命中 gold 文件的原生 hit 排名，不是函数级 MRR。
- K 是原生符号数，文件指标表示 K 个 hit 的文件覆盖，不是 Top K 不同文件。
- 没有可评分函数/类 gold 时对应指标为 null，candidate 不作为负例。
- include_test_files 沿用现役 gold 范围语义，不额外删除返回的测试 hit。
- gold 存在性和 skipped 门禁共用，不按 CodeGraph 的可索引集合裁剪答案。
- Precision/F1 是相对已观察 gold 的指标，不能把未标注结果宣称为已确认错误。

报告沿用 cases → evaluation → routes，以 codegraph-search 为 key；成功结果保留
actual_route、route_fidelity=true、notes、script=""、metrics、hits。新增 search_elapsed
作为计时的规范字段；为复用当前 viewer，CodeGraph 的 elapsed 和 wall_elapsed 都复制
同一个 search_elapsed，并写 latency_scope=cli_command。不能用外围适配耗时填这两个兼容
字段，也不能改动 CodeSense 原有计时字段含义。汇总新增 search_elapsed 的均值/中位数/
nearest-rank P95，旧字段仍可显示同一 CLI 耗时。

失败结果含 error/error_kind、命令耗时（如已启动）、hits=[]，不写 metrics 字段。
失败归类为 input_error、cli_unavailable、version_mismatch、checkout_error、index_error、
index_mismatch、timeout、command_error、protocol_error。索引准备失败时没有搜索耗时，
为 null；不能把准备耗时记成搜索时间。取消保存已完成的部分报告、标记 cancelled 并停止。

## 9. 编排、输出与验收

runner 串行处理，有效 query 只调用一次 CLI；一个 query 或项目失败不影响其他项目。
保存 query_id、repo、完整 base_commit、query、gold、hits、指标、CLI 版本、参数、原始
输出引用；报告记录 benchmark 摘要和实际样本清单。raw 文件按 case 序号命名，不直接把
外部 query_id 当路径。原始 bytes 先计时结束再落盘，UTF-8 解码失败亦保留原始证据。

汇总展示尝试、成功、失败、skipped、零命中数和质量/延迟分布。质量均值沿用成功样本
口径，同时公开失败数；跨系统结论要按 query_id/repo/commit 对齐共同成功样本，不能把
两个独立成功子集的均值当作严格的配对比较。本期生成独立 CodeGraph 报告，不新增跨报告
比较器。复用已有离线 viewer；启动或观察 viewer 的时间不计入搜索耗时。

验收覆盖共享评分的等价迁移、目录隔离/commit 校验、CLI argv、原生顺序和字符串 ID、
空结果、成功 stderr、非法 JSON/字段/路径、非零退出、超时/取消清理、单项目失败继续、
计时排除解码和转换、原始输出留档及旧 viewer 兼容。单元测试不依赖真实 CLI；用本地假
CLI 做 subprocess 集成测试，固定发布版本上的 init/query/status 小样本验证另行记录。

执行实现与验证前激活 conda codesearch，完成 ruff check .、ruff format --check .、pytest。
验收记录：用户手动安装 CodeGraph 1.6.2，已验证 init/status/query、正常命中、零命中、
完整入口报告及跨运行索引复用；未执行完整真实 benchmark。1.6.2 缺少 --local-only，
已按用户确认采用 init ROOT --yes，并忽略整个 projects/。2026-11-02 调整为共享 evaluation/projects/ 的源码缓存。

## 10. 来源与文档权威

- [CodeGraph 官方仓库](https://github.com/colbymchenry/codegraph)：CLI 安装与原生子命令。
- [CLI 源码](https://github.com/colbymchenry/codegraph/blob/main/src/bin/codegraph.ts)：query
  的 path/limit/json 参数、原生结果数组、stderr 截断提示。实施需验证固定发布版本。
- [结果类型](https://github.com/colbymchenry/codegraph/blob/main/src/types.ts)：node.id 为字符串。
- 本地现役依据：scripts/evaluation.py、evaluation/repo_cache.py、evaluation/evaluation_viewer.py。

本文是设计事实来源；evaluation/codegraph/README.md 只提供入口说明，plan 只描述如何实现。
旧草案中工具源码构建、explore、计时包含 Python 转换、复用不匹配 commit 的开发 checkout 的描述均不适用；按 commit 的 evaluation 源码缓存可共用。
