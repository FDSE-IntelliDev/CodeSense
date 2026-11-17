# Claude Search Baseline Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在每条 query 对应的只读源码快照中运行一次 Claude Code，以 qwen3.7-plus 返回 Top 20，并记录检索指标、累计 token 和时间成本。

**Architecture:** 新增独立 evaluation/claude 适配层，按 repo＋commit 在 evaluation/claude/projects 缓存干净源码；CLI 每次独立会话，使用用户指定工具黑名单与当前快照的文件访问边界。复用公共 retrieval_metrics/retrieval_report 和已有 viewer，不改 CodeSense/CodeGraph 搜索或评分口径。

**Tech Stack:** Python 3.10+ 标准库、Git、Claude Code 2.1.289、Anthropic Messages-compatible gateway、qwen3.7-plus、pytest、ruff。首期 macOS/Linux，串行执行，无新增模型 SDK。

**Spec:** [主设计](../specs/2026-11-10-claude-search-baseline-design.md)、[最新 CLI 协议](../specs/2026-11-10-claude-cli-review.md)。工具与模型冲突以 CLI 协议为准；本文已按最新要求展开。

**Status:** 2026-11-11 已按用户后续“可以开始实现了”授权完成实施与验收；保留原有 dirty 工作区，未提交或推送。详细证据见文末执行记录。

**2026-11-16 入口调整：** 按用户要求参考其他 evaluate，移除 argparse，改为脚本顶部手动参数，由 main() 注入原有构造函数；密钥仍只从环境读取。下文 CLI 入口步骤及历史运行命令保留作为原实施记录，当前用法以 evaluation/claude/README.md 为准。

**2026-11-16 trace 调整：** 用户要求保存每 query agent trace，默认启用本条独立 session 落盘并在临时目录清理前归档。原文 no-session-persistence 为历史默认，当前按 SAVE_AGENT_TRACE 开关选择；记忆关闭和跨 query 隔离保持。见 [trace 计划](2026-11-16-claude-agent-trace.md)。

## Global Constraints

- 执行任何 Python/ruff/pytest 前先 `source /opt/anaconda3/etc/profile.d/conda.sh`，再 `conda activate codesearch`；该机器命令只写在执行说明，不写进业务代码。
- 保留现有 dirty 工作区；不清理或覆盖别人的文件，不自动 commit、push 或创建 PR。
- 模型统一 `qwen3.7-plus`，CLI 精确版本默认 `2.1.289`；参数经入口→构造函数注入，不由个人配置、隐式环境或 fallback 改写。
- 唯一 key 来源 `CODESENSE_API_KEY`，只映射到子进程 `ANTHROPIC_API_KEY`，不写入 argv、prompt、配置、异常 repr 或报告。
- `--base-url` 默认 `https://dashscope.aliyuncs.com/apps/anthropic`，对应 CodeSense 当前北京按量付费服务的 Anthropic 入口；可显式覆盖，不继承个人网关，不直接套用 OpenAI `compatible-mode/v1` URL，也不机械改写自定义地址。接口地址已查官方文档，并通过两条真实 Qwen 搜索验证当前账号权限及 schema 兼容。
- 每个子进程显式 `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`，覆盖父环境中的 0；本次 --settings 同时 `autoMemoryEnabled=false`。每条 query 的 CLAUDE_CONFIG_DIR 必须全新且独立，禁止 continue/resume/fork-session，不删除用户原有记忆。
- 不传 `--tools` 或 `--allowedTools`；`--disallowedTools` 精确为 `WebSearch,WebFetch,Bash,PowerShell,Agent,Task,mcp__*,Edit,Write,NotebookEdit`，不自行追加禁用项。
- 保留 `--safe-mode --restricted --setting-sources "" --no-session-persistence --disable-slash-commands --no-chrome --strict-mcp-config --mcp-config '{"mcpServers":{}}' --permission-mode dontAsk --permission-prompts none`。
- `--settings` 仅为本次进程传入 `{"autoMemoryEnabled":false,"permissions":{"blockReadsOutsideWorkingDirectories":true}}`；不写第二份持久配置。restricted 本身也会减少代码执行工具，实际工具清单需留证。
- 快照根默认 `evaluation/claude/projects/<owner>__<repo>__<full_commit>/`；不复用其他 baseline checkout，不保留 .git，不开放 --add-dir，不把整个项目塞入 prompt。
- 默认 `SEARCH_LIMIT=20`，允许 `1..20`；`METRIC_CUTOFFS=(1,5,10,20)` 且不得大于 limit；`QUERY_LIMIT=0` 表示全部。Top K 按元素位置计算，不是不同文件数。
- 初始预算：查询 timeout=300 秒，准备 timeout=1800 秒，项目锁 timeout=30 秒，agent max_turns=40。均支持入口传入；不依赖未知模型价格设置美元预算。
- 每条 query 一次 agent 进程，无 evaluator 自动重试、query 改写、模型 fallback、结果重排或不足补齐。
- `search_elapsed` 为 CLI 起进程到退出并收齐 bytes 的秒数；runtime 对外另记毫秒。下载、准备、解码、校验、评分和落盘不计入。
- 默认稳定报告 `evaluation/claude/outputs/claude-evaluation.json`；失败不带 metrics，缺失计数为 null，不伪造零。
- 所有模块 import 只有定义；新功能完整后再记录 CHANGELOG，源码缓存、raw、runtime 和模型密钥不入 Git。

## Review Focus

1. API 地址仅支持 OpenAI、模型返回错误或 HTTP 200 内含失败时，必须报告错误，不能把“进程退出 0”当作成功。归属 Task 1/3/6。
2. 目录存在但缺 manifest、快照被改动、父路径或 symlink 逃逸时，拒绝复用和越界读取，不覆盖已有内容。归属 Task 2/6。
3. 管理策略、父仓库发现或动态工具改变实际工作目录/工具集时，必须从真实 CLI 工具调用验证边界，fake CLI 不能当隔离证据。归属 Task 3/6。
4. 多轮缓存 token、缺失 usage、服务端联网搜索计数不能被最后一轮计数或默认零掩盖。归属 Task 1/4/6。
5. 超时、取消、同目录重跑以及无 gold 样本不能遗留子进程、串读上次状态或混入旧 raw 文件。归属 Task 3/4/5。

## File Structure

新增生产文件：

| 文件 | 单一职责 |
| --- | --- |
| evaluation/claude/__init__.py | 包标识，无 IO |
| evaluation/claude/models.py | frozen dataclass、错误分类 |
| evaluation/claude/protocol.py | prompt/schema、结果与 runtime 解析 |
| evaluation/claude/projects.py | Git 下载、导出、manifest、锁与缓存 |
| evaluation/claude/invocation.py | argv、隔离参数、子进程环境和临时运行目录 |
| evaluation/claude/adapter.py | 版本预检、CLI 生命周期与计时 |
| evaluation/claude/runner.py | benchmark 编排、公共评分、报告与 raw 留档 |
| scripts/evaluate_claude.py | argparse、构造函数注入和 main 调用 |
| evaluation/claude/README.md | 运行与真实验证状态 |

定点修改：`.gitignore`、`evaluation/README.md`、`ARCHITECTURE.md`、`CHANGELOG.md`、`evaluation/evaluation_compare_viewer.py`。单报告 runtime 展示定点修改 `evaluation/live_results.py`，不改变既有报告解析语义。

新增测试：`tests/claude_support.py`、`tests/unit/evaluation/test_claude_protocol.py`、`test_claude_projects.py`、`test_claude_invocation.py`、`test_claude_adapter.py`、`test_claude_runner.py`、`tests/unit/test_evaluate_claude_script.py`、`tests/integration/evaluation/test_claude_cli.py`。viewer 扩展放入对应既有测试文件。

## Task 1: 搜索结果与运行统计协议

**Files:** Create models.py、protocol.py、__init__.py；Test tests/unit/evaluation/test_claude_protocol.py；Create tests/claude_support.py 的有效 JSON envelope/source fixture。

**Interfaces:**
- `CommandResult(argv: tuple[str,...], returncode: int, stdout: bytes, stderr: bytes, elapsed: float)`；elapsed 单位秒。
- `ClaudeHit(rank: int, file: str, name: str, kind: str, line: int, end_line: int, why: str)`。
- `ClaudeRuntime(usage: Mapping[str,object] | None, model_usage: Mapping[str,object] | None, duration_ms: float | None, duration_api_ms: float | None, num_turns: int | None, cli_cost_usd_estimate: float | None, session_id: str | None, cli_subtype: str, cli_is_error: bool)`。
- `SnapshotInfo(repo: str, base_commit: str, root: Path, manifest_sha256: str, reused: bool, prepare_elapsed: float)`。
- `ClaudeSearchResult(query: str, hits: tuple[ClaudeHit,...], runtime: ClaudeRuntime, command: CommandResult, prompt_version: str, prompt_sha256: str)`，`search_elapsed` 属性返回 command.elapsed。
- `ClaudeError(kind: str, message: str, *, command: CommandResult | None = None, runtime: ClaudeRuntime | None = None)`。
- `build_prompt(query: str, *, limit: int) -> str`，`build_hit_schema(*, limit: int) -> dict[str,object]`。
- `parse_result(command: CommandResult, *, root: Path, limit: int) -> tuple[tuple[ClaudeHit,...], ClaudeRuntime]`。
- JSON usage/modelUsage 作为不解释其内部语义的 provider 元数据映射保留；其余跨模块数据使用上述 dataclass，序列化发生在 runner。

- [x] **Step 1: 写 protocol 测试。** 测试函数覆盖：`test_order_and_top20_are_preserved`、`test_empty_hits_is_success`、`test_missing_metadata_stays_none`、`test_runtime_comes_from_envelope_not_generated_answer`。fixture 中结构化 hits 可伪造 token=999，但断言 runtime.usage 等于 CLI 外层 usage，不能取模型自报值。

```python
hits, runtime = parse_result(command, root=source, limit=20)
assert [hit.rank for hit in hits] == [1, 2]
assert runtime.usage == envelope["usage"]
assert runtime.duration_ms == envelope["duration_ms"]
assert runtime.model_usage == envelope["modelUsage"]
```

- [x] **Step 2: 运行 RED。** `pytest tests/unit/evaluation/test_claude_protocol.py -v`；预期新模块/接口缺失导致失败，不能是 fixture 路径或环境失败。
- [x] **Step 3: 实现模型、prompt、schema 与解析。** prompt 版本 `claude-search-v1`，只接收 query＋limit，不接收 gold/trace；schema 按 CLI review 精确字段和 additionalProperties=false，maxItems 使用 limit。合法 kind 为 function/method/class/file，file 级 name 为空。按文件分组校验行范围，每文件扫描一次，按 `(file,kind,name,line,end_line)` 检查重复；不排序、不回填、不造 score。
- [x] **Step 4: 加入协议异常与用量测试。** 非 UTF-8、非 JSON、缺 structured_output、超过 K、bool 行号、绝对/父路径、缺失文件、symlink 逃逸、end_line 越界均拒绝；正常 stderr 不自动失败。非零退出或 is_error=true 失败；`error_max_turns` 归为 budget_exceeded。usage/modelUsage 存在正的 web search/fetch 请求计数时为 isolation_error；unknown/null 原样保留，不当零。
- [x] **Step 5: GREEN。** 重跑同一文件。断言 metadata 保留整次 CLI 累计值且不把 input/output/cache 简单相加；没有 usage 不阻止合法结果评分，但标注用量不可用。协议错误保留 command，供后续 raw 留档。
- [x] **Step 6: 评审本任务差异。** 不自动提交；后续任务仅依赖上述接口。

## Task 2: Claude 专属只读源码快照缓存

**Files:** Create projects.py；Test tests/unit/evaluation/test_claude_projects.py；Expand tests/claude_support.py 的本地 Git fixture。

**Interfaces:**
- `ClaudeProjectManager(*, data_root: Path, projects_dir: Path, prepare_timeout: float, lock_timeout: float)`。
- `prepare(repo: str, base_commit: str) -> SnapshotInfo`；`reset_run_cache() -> None`。
- `data_root` 为当前仓库 evaluation/claude，projects_dir 必须在 data_root/projects 内，可取该根本身；.metadata/.staging/.runtime/outputs 不得嵌入 projects。
- 只缓存成功或明确失败的项目准备结果，不缓存搜索答案。

- [x] **Step 1: 写缓存行为测试。** fixture 用 `git init/add/commit` 创建本地两版本，注入/monkeypatch 下载命令，将 GitHub clone URL 映射到本地仓库，不访问网络。明确断言首次准备下载一次、同一对象与新 manager 的复用均不再下载、不同 commit 路径不同、快照没有 .git。

```python
first = manager.prepare("example/demo", commit_a)
second = manager.prepare("example/demo", commit_a)
assert first.root == second.root
assert not (first.root / ".git").exists()
assert clone_calls == 1
assert manager.prepare("example/demo", commit_b).root != first.root
```

- [x] **Step 2: 运行 RED。** `pytest tests/unit/evaluation/test_claude_projects.py -v`；预期 manager 缺失。
- [x] **Step 3: 实现获取、导出与只读发布。** repo 验证 owner/name；commit 只接受完整 40/64 位 SHA 并规范为小写。staging 中 clone --no-checkout，核验请求 commit 对应 commit object，再用 ls-tree 的 tracked blob/mode 清单导出，不用工作目录未跟踪文件，也不受 export-ignore 过滤。批量读取 blob，避免每文件启动 git 进程。
- [x] **Step 4: 实现 manifest 和锁。** 每项目使用 `.metadata/locks/<cache-key>.lock` 的 fcntl 锁，有限 lock_timeout。manifest 记录 schema_version、repo、commit、相对文件清单、Git mode、内容/链接摘要、整体摘要；同轮缓存后避免重复全量校验，跨轮首次复用做 O(S) 完整校验。先发布快照再原子发布 ready manifest；中断造成缺 manifest 的目录明确 snapshot_mismatch，不覆盖。只清理本次创建的 staging；只读普通文件/可执行文件分别保留 0444/0555，目录 0555。
- [x] **Step 5: 加入异常与并发测试。** 缺 manifest、内容被改、额外文件、链接逃逸/循环、大小写碰撞、非法 repo、错误 commit、下载超时、锁等待、半发布中断；全部不覆盖已有缓存。首期检测 gitlink 或未物化 LFS pointer 即报 `snapshot_unsupported_content`，不静默交付空子模块/指针文件；不要自动拉取额外仓库。
- [x] **Step 6: GREEN。** 运行该文件。断言同轮多 query 不重复 hash、下载/导出时间只进 prepare_elapsed；tests 清理只读 fixture 时只恢复自身临时目录权限，不修改外部项目。评审差异，不提交。

## Task 3: CLI 环境、隔离参数与进程生命周期

**Files:** Create invocation.py、adapter.py；Test test_claude_invocation.py、test_claude_adapter.py；Expand tests/claude_support.py 的 fake executable。

**Interfaces:**
- `ClaudeInvocation(*, executable: str, model: str, base_url: str, api_key: str, max_turns: int, runtime_root: Path)`。
- `open(root: Path, prompt: str, schema: Mapping[str,object]) -> ContextManager[InvocationSpec]`；`InvocationSpec(argv: tuple[str,...], cwd: Path, env: Mapping[str,str], stdin: bytes, runtime_dir: Path)`，env 在 repr 中隐藏。
- `ClaudeAdapter(invocation: ClaudeInvocation, *, expected_version: str, query_timeout: float)`；`check_version() -> str`；`search(root: Path, query: str, limit: int) -> ClaudeSearchResult`。
- search 使用 Task 1 的 prompt/schema/parse_result；项目准备独立由 Task 2 完成。

- [x] **Step 1: 写命令和环境测试。** 父环境注入冲突 token、ANTHROPIC_MODEL、fallback/provider 变量、CLAUDE_CODE_DISABLE_AUTO_MEMORY=0 与一个测试 key；断言父环境不变，子进程只使用显式 key/base_url/model，argv 中无 key。断言子进程 disable-auto-memory=1、settings.autoMemoryEnabled=false、两次调用 config_dir 不同；cwd=current snapshot、stdin 只含本条 query。query 含空格、引号、中文、前导 `-` 仍作为 prompt 内容。

```python
assert argv[argv.index("--model") + 1] == "qwen3.7-plus"
assert "--tools" not in argv and "--allowedTools" not in argv
assert argv[argv.index("--disallowedTools") + 1] == DISALLOWED_TOOLS
assert "--add-dir" not in argv and "--resume" not in argv
assert spec.env["ANTHROPIC_API_KEY"] == test_key
assert spec.env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
assert test_key not in repr(spec)
```

测试文件定义 DISALLOWED_TOOLS 为 Global Constraints 的精确字符串，不从实现导入再自证。

- [x] **Step 2: 运行 RED。** `pytest tests/unit/evaluation/test_claude_invocation.py tests/unit/evaluation/test_claude_adapter.py -v`。
- [x] **Step 3: 实现 invocation。** argv 逐项使用最新 CLI review；model 由入口注入但只接受 qwen3.7-plus。base_url 必须 http(s)、无 URL 内嵌用户凭据。每调用创建独立 runtime/config 与 runtime/tmp，注入 CLAUDE_CONFIG_DIR、CLAUDE_CODE_TMPDIR/TMPDIR 和 disable-auto-memory；不重设 HOME，不读个人 settings。清理冲突的 ANTHROPIC_AUTH_TOKEN、CLAUDE_CODE_OAUTH_TOKEN、ANTHROPIC_MODEL、ANTHROPIC_DEFAULT_*、ANTHROPIC_SMALL_FAST_MODEL、CLAUDE_CODE_SUBAGENT_MODEL、CLAUDE_CODE_USE_* provider 变量，并删除子进程不需要的原 CODESENSE_API_KEY 副本。
- [x] **Step 4: 实现 adapter。** 预检 --version 与 expected_version 精确匹配，缺 CLI/version mismatch 不安装升级。使用 Popen(shell=False,start_new_session=True)、communicate(input=prompt_bytes,timeout=...)；perf_counter 只包起进程到收齐 bytes。构造 CommandResult 后才解析；所有退出路径先 reap 进程组再离开 invocation context。超时/cancel 保存 partial stdout/stderr，取消交给 runner 停止后续 case。
- [x] **Step 5: 加入生命周期和隔离证据测试。** fake CLI 的 --version 分支、success/empty/JSON-error/exit-error/auth-error/sleep-child 分支；断言杀掉孙进程、计时不包含人为慢解析、连续两次 config/temp 不同且不残留、无会话续接、成功 stderr 留存。只验证 adapter 契约，不将 fake CLI 当真实文件权限验证。
- [x] **Step 6: GREEN。** 重跑两个文件。为未知版本或未知关键 flag 组合保留明确 compatibility_error；不重试、不恢复原 settings、不开 bypassPermissions。评审差异，不提交。

## Task 4: 评测编排、公共评分和报告

**Files:** Create runner.py；Test tests/unit/evaluation/test_claude_runner.py。

**Interfaces:**
- `ClaudeRunner(adapter: ClaudeAdapter, projects: ClaudeProjectManager, *, limit: int, query_limit: int, include_test_files: bool, metric_cutoffs: Sequence[int])`。
- `run(benchmark: Path, output: Path) -> Path`；output 为 data_root/outputs 内的具体 JSON 文件。
- 调用已有 `scoreable_locations`、`gold_problems`、`primary_gold_invalid`、`score_query`、`retrieval_stats`、`trace_coverage`、`summarize`，不改算法，不从 codegraph 模块导入其业务对象。

- [x] **Step 1: 写完整报告测试。** 本地 benchmark 包含 success/empty/error/skipped 四种 case，两条成功 query 共用 repo＋commit；断言搜索每有效 case 一次、项目一次下载、route=claude-search、函数/类与多 K 评分来自公共函数，失败无 metrics。

```python
route = report["cases"][0]["evaluation"]["routes"]["claude-search"]
assert route["search_elapsed"] == route["wall_elapsed"] == route["elapsed"]
assert route["runtime"]["search_elapsed_ms"] == route["search_elapsed"] * 1000
assert route["latency_scope"] == "agent_cli_command"
assert route["runtime"]["usage"] == cli_envelope["usage"]
assert "metrics" not in error_route
```

- [x] **Step 2: 运行 RED。** `pytest tests/unit/evaluation/test_claude_runner.py -v`。
- [x] **Step 3: 实现串行 runner。** 起进程前验证选中 query_id 唯一且非空，保留输入顺序；repo/commit/query/answer 输入异常有独立状态。无有效 gold 继续沿用 skip 门禁；项目准备、CLI 预检与搜索分阶段记错。每个成功结果保持原排序，file hit name 为空以避免虚构符号分；不向 agent 传任何评分字段。
- [x] **Step 4: 实现报告与留档。** 兼容 config/cases/evaluation/routes/summary/trace_coverage，保存 benchmark_sha256、完整 sample_ids、environment、snapshots 和每 route.runtime：原始 usage/modelUsage、CLI 时长、turns、成本估算、session_id、请求模型与 model_verified 状态。config 包含精确 CLI、model、网关非敏感 URL、黑名单、restricted、prompt/schema 摘要和预算。缺 usage=null；额外模型使用显式 model_mismatch，不悄悄当 qwen 成功。实际工具清单只有在真实 CLI 请求证据可取得时才填入 tool_manifest，否则标注 toolset_verified=false，不从禁用列表推断“实际已验证”。统计可另加 claude_runtime_summary，禁止改变共享质量均值口径。
- [x] **Step 5: 实现稳定输出和取消。** 报告路径保持稳定；raw 使用 `raw/<report.stem>/<run_uuid>/<六位case序号>.*`，内部 UUID 是证据代际标识，不改变用户指定输出文件。为本次 run 建独立 staging，先发布完整 raw 代，再原子替换引用它的报告；这样报告发布中断也不会引用混合代的 raw。仅在新报告成功发布后删除该报告自身旧代，不清理其他报告证据。外部路径或 symlink 逃逸拒绝。取消保存已完成和被取消 case，run_status=cancelled；记录 requested_sample_ids 与 processed_sample_ids，不能把未处理项说成已完成。
- [x] **Step 6: 加入异常测试并 GREEN。** 重复 ID 起进程前失败、optional gold 非 list 的兼容归一化、坏缓存影响本项目但其他项目继续、预算失败、取消、原始 stdout 是 0-exit error envelope、无 metadata、只读快照下存在性预检不写盘，以及同输出目录重跑的 raw 清理。调用 `read_evaluation_report` 验证可读；评审差异，不提交。

## Task 5: 入口、viewer 与使用文档

**Files:** Create scripts/evaluate_claude.py、evaluation/claude/README.md；Modify .gitignore、evaluation/README.md、ARCHITECTURE.md、evaluation/evaluation_compare_viewer.py、evaluation/live_results.py、CHANGELOG.md；Test test_evaluate_claude_script.py 及既有 viewer 测试。

**Interfaces:**
- `build_parser() -> argparse.ArgumentParser`；`main(argv: Sequence[str] | None = None) -> int`。
- 参数：--benchmark、--base-url(default https://dashscope.aliyuncs.com/apps/anthropic)、--model(default/only qwen3.7-plus)、--claude-bin(default claude)、--claude-version(default 2.1.289)、--projects-dir、--output、--query-timeout、--prepare-timeout、--lock-timeout、--max-turns、--search-limit、--metric-cutoffs、--query-limit、--include-test-files。
- 相对路径按代码仓库根解析；项目和报告路径不得扩大规定安全根。默认 benchmark 与现行 CodeGraph 入口一致；其余默认值见 Global Constraints。
- 单报告与对比 viewer 的 route 详情只读展示 runtime，不调用模型或重算分数。

- [x] **Step 1: 写入口与旧报告兼容测试。** 断言参数全部注入正确对象、切换 shell cwd 不改变数据根、默认使用官方北京按量计费 Anthropic 地址；显式空 base_url 或缺 key 不起 CLI/下载，显式第三方 URL 原样传入，无 import IO，limit/cutoffs 非法早失败。viewer 遇到旧报告缺 runtime 仍正常，新报告原样展示 token/cache/time，null 不显示成 0。
- [x] **Step 2: 运行 RED。** `pytest tests/unit/test_evaluate_claude_script.py tests/unit/evaluation/test_live_results.py tests/unit/evaluation/test_evaluation_compare_viewer.py -v`。
- [x] **Step 3: 实现 main。** 无业务检索逻辑；读一次 CODESENSE_API_KEY，初始化 manager/invocation/adapter/runner。错误不打印 key 或完整 env。支持 --help 不要求 key、不启动进程。无自动安装或猜测网关。
- [x] **Step 4: 实现 viewer 定点扩展。** 对比 REPORTS 增加 Claude 的稳定报告路径；详情折叠展示 runtime，保留计时 scope 不一致时不比较速度的行为。所有模型/provider/query/错误文本用 textContent 渲染；reader 不丢弃已有 runtime。若目前配置默认报告不存在，沿用现有 missing-report 行为，不伪造成功。
- [x] **Step 5: 文档与忽略项。** gitignore 增加 /evaluation/claude/projects/、.metadata/、.staging/、.runtime/、outputs/；README 给完整参数命令和 base_url 协议要求、缓存只读、工具黑名单及指标解释。记录结构化输出与真实访问限制的验证状态。完整功能实现/或方案确认后一次更新 CHANGELOG，不挪动已有条目或重写其他修改。
- [x] **Step 6: GREEN。** 重跑 Step 2，追加 `pytest tests/unit/evaluation/test_evaluation_viewer.py -v`。用当前数据的只读 fixture 验证三报告对齐，不读取真实模型 key；评审差异，不提交。

## Task 6: 真实 CLI 契约、网关小样本与最终验收

**Files:** Create tests/integration/evaluation/test_claude_cli.py；Expand tests/claude_support.py 的本地 Anthropic HTTP/SSE stub；Update README 中验收状态。

**Interfaces:**
- `LocalAnthropicStub` 为测试 fixture：记录请求 model/tools，返回可控 Read/Glob/Grep tool_use 与最终结构化结果，提供上下文关闭服务。不访问互联网，不记录认证头。
- 真实 CLI 测试标记 slow，缺固定版本 CLI 或本地端口权限时明确 skip 原因；fake executable 单测保持默认可运行。
- 真实 Qwen 小样本通过已实现入口运行，CODESENSE_API_KEY 配齐并确认使用默认北京按量计费地址或显式 --base-url 时运行，不借用个人订阅、Coding Plan 或换模型。地址确认不等于调用已验证。

- [x] **Step 1: 先建立测试服务与 RED。** 真实 CLI 指向 loopback stub，用测试 key；stub 校验 model=qwen3.7-plus，工具声明无黑名单项，且没有 evaluator 额外发出 query。服务强制请求一次合法读取和一次越界读取，检查真正的 tool_result，而非让模型口头承诺。未实现契约或限制失效应 fail，环境不可用应 skip 并报告。
- [x] **Step 2: 验证目录与工具隔离。** 实际验证目标快照可读与同级外部文件读取被拒绝；stub 强制请求 Bash，确认不会执行，并核对 tools 声明无 WebSearch/WebFetch/Bash/Write/Agent 等黑名单工具。两个调用使用不同 config/temp；第二条请求不含首条 query canary，个人 Claude 配置不受修改。路径与 symlink 变体另由单测覆盖，不宣称已逐项执行所有真实 CLI 越界路径/禁用工具组合。
- [x] **Step 3: 验证累计 token 与 JSON。** stub 返回两轮不同 usage/cache 计数，比较 CLI 最终 usage/modelUsage 与逐轮证据，确认整次调用口径；缺字段保留 null。测试服务端搜索声明/正计数使本条 isolation_error。若 CLI 缺少足够证据，明确记录未验证项，不捏造实际工具清单或搜索次数。
- [x] **Step 4: 在已配置网关上执行两 query 小样本。** 同 repo＋commit 一次下载，确认 Anthropic 协议、qwen 工具调用、schema 输出、runtime 字段、只读访问与二次独立会话。示例命令如下；网关、benchmark 由执行者显式提供，不写死地址，不把 key 放命令行。

```bash
python scripts/evaluate_claude.py \
  --base-url "$CLAUDE_BASE_URL" \
  --benchmark "$CLAUDE_SMOKE_BENCHMARK" \
  --model qwen3.7-plus \
  --query-limit 2 \
  --output evaluation/claude/outputs/smoke/claude-evaluation.json
```

如果网关/模型不支持结构化输出或 flags 不兼容，保留原始失败并停止本条件下的真实评测；不暗中换模型、改白名单、移除 restricted 或自动重试。

- [x] **Step 5: 运行规定检查。** 在 codesearch 环境顺序运行以下命令；先检查定点失败，再跑全仓库门禁。无实际检索算法改动，不额外运行所有真实 LLM slow 测试。

```bash
pytest tests/unit/evaluation/test_claude_protocol.py tests/unit/evaluation/test_claude_projects.py tests/unit/evaluation/test_claude_invocation.py tests/unit/evaluation/test_claude_adapter.py tests/unit/evaluation/test_claude_runner.py tests/unit/test_evaluate_claude_script.py -v
pytest tests/integration/evaluation/test_claude_cli.py -m slow -v -rs
ruff check .
ruff format --check .
pytest
```

预期：定点单测通过；真实 CLI 集成逐项 PASS 或明确环境 SKIP；ruff/format 通过；默认 pytest 无新增失败。若发现既有失败，保留复现与工作区基线证据，不把环境失败或既有偶发失败当作新实现已验证。

- [x] **Step 6: 最终差异与文档自查。** 检查无 secrets/缓存/raw 入 Git，无 codesense→evaluation 依赖，无 import IO；核对所有接口命名、默认路径、latest model 请求和时间单位。README 写出本次真实执行结果，区分 fake CLI、本地真实 CLI stub、真实 Qwen 网关和完整 benchmark；不宣称未运行的完整质量结果。不自动 commit/push。

## 计划自检记录

- 覆盖：源码缓存、会话/记忆/目录边界、精确黑名单、固定模型、网关认证、Top20、usage/time、公共评分、稳定报告、viewer、取消与验收均有任务归属。
- 依赖：Task 1 定义数据/协议，Task 2 定义快照，Task 3 依赖 Task 1，Task 4 组合 1/2/3，Task 5 接入入口与展示，Task 6 做真实契约和最终门禁。
- Scope：不实现 Docker/Bash OS 沙箱、自动 LFS/submodule 下载、历史迁移、CLI 安装、模型价格表或新检索算法。
- 交接风险：已由官方文档确认同 CodeSense 服务的 Anthropic 按量计费地址；当前账号的 key/model 权限、工具调用及 schema 已由两条实际搜索验证，未将小样本结果外推到完整 benchmark。
- 已在本会话逐项实施并完成独立代码评审；路径边界 symlink、非对象 manifest 和准备阶段取消三项发现均有回归测试并已修复。

## 执行与验收记录（2026-11-11）

- Task 1–5 已完成；功能单测 58 项通过，包含协议、Git 快照、进程回收、取消、报告原子发布与 viewer。
- Task 6 本地真实 CLI 契约测试 2 项通过，使用 loopback Anthropic stub 与测试 key，无付费模型调用；实际覆盖范围已在 Step 2 中按执行证据更新。
- 真实网关：Claude Code 2.1.289、qwen3.7-plus、默认百炼 Anthropic 地址；两条同 repo＋commit 的 query 在 max-turns=40 下成功，返回 16/13 项，搜索耗时 68.438/127.478 秒。
- 预算探测：首次 max-turns=8 两条均返回 budget_exceeded，随后显式按设计默认 40 回合重新运行；没有 evaluator 自动重试或模型 fallback。
- 快照跨运行复用、无 .git、临时状态清理、报告 reader 与生成证据密钥扫描均通过。真实报告在 evaluation/claude/outputs/smoke/claude-evaluation.json（Git 忽略）。
- ruff check 与 ruff format --check 均通过。最终全仓 pytest：1199 passed、1 failed、45 deselected（32.14 秒）；仅原有 CodeGraph 的 0.3 秒超时输出测试失败，实现前与独立复跑均可复现，未改动其代码或测试来消除失败。
- 完整 benchmark 未执行；未提交、推送或变更其他 baseline 算法。
