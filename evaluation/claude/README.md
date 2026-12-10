# Claude Code search baseline

每条 query 在对应版本源码目录内启动一次非交互 Claude Code，模型统一为 `qwen3.7-plus`。
CLI 默认精确版本 `2.1.289`；返回最多 20 个相关代码元素，复用公共检索评分，不重排或补齐。

## 运行

与 `scripts/evaluation.py`、`scripts/evaluate_codegraph.py` 一样，先手动编辑
`scripts/evaluate_claude.py` 顶部参数块。小样本验证可设置 `QUERY_LIMIT = 2`；
默认 `QUERY_LIMIT = 0` 执行全部 query。激活 `codesearch`，在环境中设置 `CODESENSE_API_KEY`，再运行：

```bash
conda activate codesearch
python scripts/evaluate_claude.py
```

默认 benchmark 为 `outputs/open_swe_traces/codesense-task-query.jsonl`。使用百炼北京普通按量计费
API Key，默认 Anthropic 地址 `https://dashscope.aliyuncs.com/apps/anthropic`，不使用 Coding Plan。
CodeSense 现有 `/compatible-mode/v1` 是另一个协议的入口，不直接复用该 URL。
若使用其他兼容网关，修改顶部 `BASE_URL`；不会读取个人 Claude 配置决定地址或模型。

```python
# 编辑 scripts/evaluate_claude.py 顶部已有的参数，不另建配置文件。
BENCHMARK = "outputs/open_swe_traces/codesense-task-query.jsonl"
BASE_URL = "https://dashscope.aliyuncs.com/apps/anthropic"
MODEL = "qwen3.7-plus"
SEARCH_LIMIT = 20
METRIC_CUTOFFS = (1, 5, 10, 20)
QUERY_LIMIT = 2
OUTPUT = "evaluation/claude/outputs/claude-evaluation.json"
```

其他参数均在同一顶部块中：`CLAUDE_BIN`、`CLAUDE_VERSION`、`PROJECTS_DIR`、
`QUERY_TIMEOUT`、`PREPARE_TIMEOUT`、`LOCK_TIMEOUT`、`MAX_TURNS`、`INCLUDE_TEST_FILES`
和 `SAVE_AGENT_TRACE`（默认 True）。
默认查询/准备/锁超时为 300/1800/30 秒，agent max-turns=40。
`main()` 将手动参数注入对象；key 只从 CODESENSE_API_KEY 注入子进程环境，不进入 argv 或报告。
更小的 SEARCH_LIMIT 需要同时指定不超过它的 METRIC_CUTOFFS；空元组 `()` 禁用多 K。
相对路径相对 CodeSense 仓库根解析，不依赖启动脚本时的 cwd。

## 源码与会话隔离

- `include_test_files=False`（默认严格生产对照）时，导出到独立的 `projects/<owner>__<repo>__<full_commit>__prod/` 目录，复用 `codesense/source/scope.py`（含项目 `.gitignore` 反向放行如 `!vendor/infogami/`）与 `codesense/lang/paths.py::is_test_source` 在物化前裁剪测试文件与默认忽略目录，确保 Claude 与 CodeSense 源码可见性严格对称；`include_test_files=True` 沿用 `<owner>__<repo>__<full_commit>/` 物理隔离，互不覆盖。
- manifest 升级至 v3，记录 `include_test_files`、`source_scope_policy`（`codesense-default:2` / `git-tracked-all`）与 `excluded_file_counts`；`ClaudeRunner` 启动前强校验 `projects.include_test_files == runner.include_test_files`。`include_test_files=True` 继续向后兼容复用合法旧 v1/v2 快照，`include_test_files=False` 严格拒绝复用未裁剪快照。
- 首次 clone/导出指定 commit，按 manifest 校验内容、链接及只读权限；同轮校验一次。
  缺失才下载，缓存损坏或缺 ready manifest 明确报错，不覆盖、不切换 HEAD。
- 每次启动使用新的 CLAUDE_CONFIG_DIR 与临时目录，显式关闭自动记忆，settings.autoMemoryEnabled=false。
  不续接会话，不改动个人配置/登录/记忆。默认仅在本条 query 的独立配置目录生成 session，
  结束后归档到 raw，再清理临时目录；下一条 query 不读取已归档的 session。
- 使用 safe-mode、restricted 和当前快照 cwd，不传 add-dir；文件工具边界限定为当前快照。
- 不设置 tools/allowedTools 白名单。精确禁用
  `WebSearch,WebFetch,Bash,PowerShell,Agent,Task,mcp__*,Edit,Write,NotebookEdit`。
  restricted 自身也关闭代码执行工具，实际工具能力需在固定 CLI 上验证。
- 准备阶段递归导出子模块：每层目标 commit 的 `.gitmodules` 决定地址，gitlink 决定固定 commit，
  不使用子模块最新 HEAD。多层相对地址按父仓库 URL 解析，同一 URL＋commit 在本次准备中只下载一次。
  主仓库和子模块都使用 no-checkout/object 导出，不运行 checkout filters、项目脚本或 hooks；
  子模块源码位于快照的原相对路径，最终不包含各层 `.git`，所有 query 只读复用。
- manifest v2 与报告的 snapshots.submodules 记录每个子模块的 path/url/commit；合法旧 v1
  快照仍可复用。模块下载、固定版本或元信息失败时不发布部分快照；未物化 LFS pointer 仍拒绝。
  导出不受 export-ignore 影响，完整准备共享同一超时预算。网络下载仅属于准备阶段，不放宽 agent 工具。
- runner 保留 gold 文件存在性检查。构建 benchmark 时的有效答案在同版本完整快照中应可见；
  该检查仍用于发现版本或快照准备异常，不改变答案及评分口径。

这些是 agent 工具权限与状态边界，不等于对 CLI 整个进程的 OS 挂载隔离。CLI 仍需访问程序文件
并连接模型 API。真实越界读取拒绝需通过 CLI 契约测试验证，不能以 fake CLI 单测代替。

## 结果、用量与计时

稳定报告路径是 `outputs/claude-evaluation.json`（相对本目录）；同路径重跑会替换报告。
raw 使用独立 UUID 代，先留存证据再原子发布报告，旧代只在对应报告替换成功后回收。

### 每 query 的 agent trace

`SAVE_AGENT_TRACE = True` 时，每条实际启动的 query 都有独立 `--session-id`，保存 Claude 原生
session JSONL，包括 CLI 记录的用户/assistant 消息、工具调用和工具结果。文件布局例如：

```text
outputs/raw/claude-evaluation/<本轮UUID>/
  000001.stdout.bin
  000001.stderr.bin
  000001.command.json
  000001.session.jsonl
  000002.session.jsonl
```

报告中每个 case 保留 query_id；其 `evaluation.routes["claude-search"].agent_trace` 包含
`session_id`、`path`（相对报告目录）、`status` 和 `error`，`raw.session` 也指向同一文件。
command.json 保存相同的 trace 元数据。status 为 captured、disabled、unavailable 或 not_started，
分别区分已捕获、手动关闭、已启动但文件不可用、尚未启动 query session。

成功、协议失败、预算不足和超时/取消均收集已写出的 session；强制终止时可能只有部分内容，
captured 只表示成功复制文件，不表示本次任务成功或 trace 完整。准备阶段跳过的 query 没有 session。
这里只归档本次 UUID 的原生 JSONL，不复制整个 Claude 配置或认证文件；原生日志里若有较大工具
结果的外部文件引用，其附件暂不归档。该文件用于审计 CLI 记录的执行过程，不保证可独立恢复完整会话。

设置 `SAVE_AGENT_TRACE = False` 可关闭此项，此时传入 `--no-session-persistence`。
自动记忆、文件读取边界和不同 query 的独立配置不受此开关影响。trace 文件读取与归档在搜索计时之后。

route 为 `claude-search`，兼容既有 cases/evaluation/routes、answer、trace 与多 K 指标。
协议 `claude-search-v2` 要求每个 hit 提供相对源码路径、真实声明名、`kind`（`function`/`method`/`class`/`variable`/`field`/`file`）、
1-based 起始行 `line` 与 `why`，顺序即 rank（不再强制要求 `end_line`；若历史或兼容输出携带可选 `end_line`，仅保留合法范围并记录审计告警）。
路径越界、文件缺失或起始行越界仍作为 `protocol_error` 整题拒绝；对 `file` 命中误填 `name`、重复元素或异常可选 `end_line` 做可审计规范化，
并在 `protocol_warnings` 与 `notes` 中如实记录。合法零命中正常评分；失败、跳过与缺失不会变成零分。

每 route.runtime 保存 CLI 外层 usage/modelUsage、duration_ms、duration_api_ms、num_turns、
CLI 成本估算、session_id、请求模型和用量是否可用；不能从模型生成的答案中读取这些统计。
provider 不同的 cache 计数不强行相加，缺失保留 null。第三方模型的美元费用是 CLI 估算，不是结算账单。

search_elapsed（秒）只包起进程到退出并收齐原始 bytes，runtime.search_elapsed_ms 为其毫秒副本。
下载、快照校验和本次运行环境准备单独记录，解码、校验、评分、落盘与 viewer 不计入搜索时间。
latency_scope=`agent_cli_command`，不是纯模型推理或索引检索内核耗时。

现有单报告和多报告 viewer 可查看 runtime。真实工具清单或用量没有足够证据时标注未验证，
不会从配置黑名单或缺失搜索计数推断“已验证未联网”。

## 验证状态

2026-11-11 已完成实现与以下验证：

- 58 项新功能单测通过，覆盖本地 Git、fake CLI、异常/取消、路径边界和报告兼容。
- 2 项真实 Claude Code 2.1.289 + 本地 Anthropic stub 测试通过：实际源码读取、越界读取拒绝、
  工具声明黑名单、Bash 拒绝、独立会话与配置目录、累计 input/cache token 均有执行证据。
- 默认百炼 Anthropic 地址上的真实 `qwen3.7-plus` 两 query 小样本成功，返回 16/13 个元素，
  搜索耗时 68.438/127.478 秒；同一 repo＋commit 只准备一份快照，跨运行完整性校验后继续复用。
  报告在 `outputs/smoke/claude-evaluation.json`，保留实际 usage/cache、CLI 时长与搜索时长。
  两条 CLI usage 均报告 web_search_requests=0、web_fetch_requests=0。
- ruff 检查与格式检查通过。全仓 pytest：1199 passed、1 failed、45 deselected；
  仅有已在实现前复现的 CodeGraph 0.3 秒超时测试失败：
  子进程尚未输出 `partial` 即被终止，未改动该 baseline。

完整 benchmark 尚未运行；两条小样本只验证接入与执行链路，不代表完整检索质量。

2026-11-16 新增 session 归档；已通过真实 Claude CLI + 本地 Anthropic stub 验证：归档内容包含
实际 tool_use/tool_result，session ID 与最终结果一致，第二条 session 不含第一条 query canary。
此次未新增付费模型调用；历史报告不会补出当时未保存的 session。
归档写盘失败的成功/错误分支也已通过故障注入回归及独立复审。最终全仓检查为
1233 passed、1 failed、45 deselected；仍仅上述既有 CodeGraph 超时测试失败，ruff 两项通过。

设计：[主设计](../../docs/superpowers/specs/2026-11-10-claude-search-baseline-design.md)、
[CLI 协议](../../docs/superpowers/specs/2026-11-10-claude-cli-review.md)、
[实施计划](../../docs/superpowers/plans/2026-11-10-claude-search-baseline.md)。
