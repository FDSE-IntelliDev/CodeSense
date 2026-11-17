# Claude Code 搜索 baseline 设计

日期：2026-11-10；验收更新：2026-11-11。状态：已按用户授权完成实现，真实 CLI 契约测试与两条 Qwen 网关小样本通过；完整 benchmark 尚未运行。详见 [验证记录](../../../evaluation/claude/README.md#验证状态)。

配套计划：[Claude search baseline](../plans/2026-11-10-claude-search-baseline.md)。

本日后续用户调整：模型统一 `qwen3.7-plus`；不设置 --tools/--allowedTools 工具白名单，
仅显式禁用 `WebSearch,WebFetch,Bash,PowerShell,Agent,Task,mcp__*,Edit,Write,NotebookEdit`。
命令级细节以 [CLI review](2026-11-10-claude-cli-review.md) 为准；本文已同步移除初稿中保留 Bash 的方案。

## 1. 目标与确认范围

对 benchmark 的每条 query，在对应项目版本的目录内启动一次 Claude Code 非交互搜索，
返回按相关性排序的最多 20 个代码元素，使用现有评测指标比较检索质量和端到端搜索成本。
route 为 `claude-search`。不调用 CodeSense、CodeGraph 或 MCP 辅助检索。

用户已确认：

- Claude 源码单独下载到 `evaluation/claude/projects/`，不复用其他 baseline 的 checkout。
- 按 repo＋完整 base_commit 缓存，首次遇到 query 时检查，缺失才下载。
- 同一 repo＋commit 的所有 query 只读复用同一份干净源码快照。
- Claude 自己读取和搜索源码，不由 evaluator 预先选文件或将整个项目塞入 prompt。

最新工具策略：不设白名单，禁用用户列出的联网、命令执行、子 agent、MCP 和写入工具；
文件工具仍受当前快照的目录边界约束。首期串行处理，避免增加调度变量。

## 2. 方案与取舍

| 方案 | 取舍与结论 |
| --- | --- |
| 共用 evaluation/projects | 复用下载，但 checkout 已可能含有 .codegraph 等产物；用户选择独立缓存 |
| 每条 query 重新下载源码 | 隔离容易，但重复网络、磁盘和准备成本，没有必要 |
| Claude 专属 repo＋commit 快照 | 用户选择；只下载一次，每次独立会话和临时目录，源码保持只读 |

新会话只清空对话上下文，不能阻止自动记忆或磁盘笔记跨 query 传播。因此必须同时隔离
会话、自动记忆、临时文件与可读目录。不能把 chmod、prompt 约束或 cwd 当成文件系统沙箱。

## 3. 目录与模块边界

```text
evaluation/claude/
  models.py           # frozen dataclass 与分类错误
  projects.py         # 专属源码快照获取、身份校验和复用
  invocation.py       # CLI argv、隔离参数与每次调用的环境
  protocol.py         # prompt/schema、CLI JSON 与运行元数据校验
  adapter.py          # Claude CLI 协议、进程生命周期和结果校验
  runner.py           # benchmark 编排和公共评分
  README.md
  projects/
    <owner>__<repo>__<full_commit>/   # 只有目标版本的源码，无 .git 和运行产物
  .metadata/           # 快照来源、commit、文件清单与完整性摘要；不对 agent 开放
  .staging/            # 下载与发布临时目录；不对 agent 开放
  .runtime/            # 每次调用独立的临时状态，结束后清理
  outputs/
    claude-evaluation.json
    raw/               # CLI 原始输出和调用证据；不对 agent 开放
scripts/evaluate_claude.py           # 顶部手动参数、构造对象、调用 runner
```

业务实现属于外部 baseline，按 ARCHITECTURE.md 放在 evaluation，不修改 codesense 检索逻辑。
所有运行目录加入 gitignore，不记录密钥。按 2026-11-16 用户调整，入口采用顶部手动参数→main()→构造函数注入；模型、路径、
版本、预算和超时不进入持久配置文件。默认路径均相对仓库根解析。

## 4. 源码快照生命周期

1. 从当前记录读取 repo 和完整 base_commit，验证 owner/repository 与完整 SHA，拒绝空版本。
   缓存键为规范化的 `(repo, full_commit)`；相同项目不同 commit 必须进入不同目录。
2. 检查 projects 下的对应目录和外部准备记录。两者完整且身份、内容清单一致才复用；
   不能仅凭目录存在就信任。已有目录失配时报告 `snapshot_mismatch`，不覆盖、不切换版本。
3. 缺失时在 staging 下 clone，checkout 请求的精确 commit，并用 Git 核验实际 HEAD。
   不从 CodeSense/CodeGraph checkout 或用户手工项目复制未提交内容。
4. 导出该 commit 的受版本控制文件，排除 .git 和下载过程产生的运行状态。不将 git archive
   的 export-ignore 行为误当成完整源码导出；可以用受控 checkout 的 tracked 文件清单导出。
   目标版本本来跟踪的普通文件予以保留，不擅自根据搜索结果裁剪源码。
5. 校验相对路径、大小写碰撞及 symlink 目标；拒绝快照外的链接。遇到 submodule 或 LFS
   内容不能完成物化时报告明确准备错误，不能将空目录或 pointer 文件当成完整项目。
6. 计算文件清单与摘要，写入 staging 准备记录。通过项目粒度锁与原子发布防止半成品被复用；
   快照已存在但准备记录缺失时视为不完整，不偷偷标为成功。中断仅清理本次持有的 staging。
7. 快照发布后移除写权限；agent 写入工具在固定禁用列表中，restricted 模式也不开放命令执行。
   chmod 是额外防误改措施，不将其宣称为整个 Claude 进程的 OS 沙箱。
8. 同一 runner 内将成功准备与校验结果按缓存键保存，不对每条 query 重新 clone、checkout
   或全量 hash。跨运行首次复用时重新校验文件清单与摘要；本次运行不允许 agent 修改源码。

导出与完整性校验复杂度为源码总字节数 O(S)，每个 repo＋commit 每次评测至多执行一次。
项目下载/导出/校验耗时列为 prepare_elapsed，不计入 Claude 搜索耗时。
本期不实现自动修复缓存、自动更新到新 commit 或缓存回收。

## 5. 每条 query 的信息隔离

- 每条 query 新建进程和 session，不使用 continue、resume、fork-session，不接续上次 transcript。
- 显式设置子进程 `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`、本次 settings.autoMemoryEnabled=false；
  使用独立空 CLAUDE_CONFIG_DIR，禁用自动记忆读写和历史续接。2026-11-16 用户新增 trace 要求：
  默认仅在本条 query 的临时配置中持久化原生 session，退出后归档到 raw，再清理配置；
  SAVE_AGENT_TRACE=False 时使用 `--no-session-persistence`。后续 query 不读取历史归档。
- 关闭用户与项目的自动指令、hooks、skills、插件、MCP、IDE/浏览器及其他自定义扩展。
  本机 2.1.289 支持 `--safe-mode`；其与组织策略的实际组合必须通过启动预检。
- prompt 只包含统一搜索说明、当前 query、输出 schema、预算与当前源码根；不包含 gold、
  issue/trace 补充内容、同项目其他 query、上一轮输出或预先提取的文件名。
- agent 只读当前快照。其他项目快照、metadata、staging、benchmark、outputs、用户记忆、
  Claude 历史会话、其他 query 的临时目录及 CodeSense 工作区均不可读。
- CLI 运行状态使用每次调用独立的临时目录；该目录不复用、不写入源码，并在进程组退出后清理。
- 不设置 --tools 或 --allowedTools，disallowedTools 精确使用用户指定的禁用列表。
  --restricted 保留目录边界，并关闭其模式默认移除的代码执行工具；实际工具清单必须记录。
- CLI 可连接配置的模型 API；不向 agent 提供 WebSearch/WebFetch、MCP 或命令执行通道，
  并检查 API 请求未声明服务端 web_search/web_fetch。不是关闭 Claude 整个进程的网络。
- 不删除或修改用户已有 Claude 记忆、登录凭据和配置。

固定版本原本跟踪的 CLAUDE.md 等文件可以被显式读取，但不自动注入；它们与 commit 一起固定，
不属于前一条 query 产生的记忆。临时笔记与运行状态则必须隔离。

读取限制用 --restricted 与 permissions.blockReadsOutsideWorkingDirectories；cwd 为当前快照，
不使用 --add-dir。源码 symlink 在准备时核验，禁止通向快照外的目标。
这属于 agent 工具访问边界，不是对 Claude 整个进程的挂载隔离；CLI 本身仍需读取程序和认证。
固定版本实施验收必须验证真实越界工具调用被拒绝，不能凭 prompt 或模型口头回答断言隔离。
若组织策略或协议行为使这些边界失效，记录 isolation_error 并停用该条件下的真实评测，
不暗中恢复 Bash、添加工具白名单或改用其他模型。

## 6. CLI、认证和可复现性

本次已核对本机 Claude Code 2.1.289 的 --help。执行前要求精确 CLI 版本匹配；模型用显式
参数指定并记录实际返回模型，不使用用户环境的隐式默认值。不隐藏自动降级或重试。

本次调用只从 CODESENSE_API_KEY 读取 key，映射为子进程的 ANTHROPIC_API_KEY；显式传入
Anthropic-compatible base_url，不继承个人 Claude settings 中的模型或网关选择。
对应 CodeSense 当前北京按量付费服务的默认地址为 `https://dashscope.aliyuncs.com/apps/anthropic`，
使用同地域按量计费的通用 key，不切换 Coding Plan；允许入口显式覆盖为其他兼容地址。
清除冲突的 auth token、OAuth、provider 与 fallback 模型变量，不改动父环境与用户登录状态。
model 固定 qwen3.7-plus，由入口传入适配器并写入报告；不将现有 OpenAI compatible-mode/v1
URL 当成已经验证的 Anthropic Messages URL。Key 不写入 argv、prompt、配置或报告。
认证可用性、模型连通和组织策略分别预检；不能通过使用订阅登录或换模型暗中绕过失败。

命令以 argv 列表、shell=False 执行，cwd 为快照根，query 从 stdin 传入统一模板，
避免 shell 解释和前导连字符歧义。JSON Schema 通过 CLI 显式指定。
预算包括有限的查询墙钟超时、agent 回合上限和可选金额上限；有效值通过入口传入并记入报告。
预算耗尽是明确失败/终止状态，不伪装成正常零命中。一次 query 只启动一次 agent；
Claude 在该进程内自主多步搜索，不等于 evaluator 发起多次 query。

从启动 Claude 前开始计时，到退出并完整收齐 stdout/stderr 原始字节为止。
CLI 启动、模型思考、工具搜索、结构化输出均计入 search_elapsed；下载、快照校验、运行时
准备、Python 解码/校验/评分/落盘不计入。latency_scope 为 `agent_cli_command`，与原生
索引检索的内部耗时区分。记录 token、返回成本、实际模型和会话标识，缺失时为 null。
超时/取消时终止整个进程组，回收所有子进程后再清理运行目录，保留部分输出。

## 7. Top 20 与公共评测

结构化结果为有序 hits 数组，每项包含 `file/name/kind/line/end_line/why`。
kind 为 function/method/class/file；函数和方法使用实际声明名称；文件级结果 name 为空。
同文件多个不同元素可分别占位，K 不是不同文件数。不要求返回虚构分数。
默认 limit=20，最多 20，证据不足允许更少；不重排、不回填，不为凑数编造符号。

解析 CLI 的 structured_output，并检查成功状态、输出字段、数量、重复元素、相对路径边界、
文件存在和行号范围。缺少合法 structured_output、越界路径或坏行均为 protocol_error，
不静默丢弃后评分。报告保留原始结果；每文件行号校验只扫描一次，不对每 hit 重读整文件。
语法合法不证明符号语义正确；首期不借助 gold 修正名称，也不增加另一模型重新排序或修复。

复用 retrieval_metrics 与 retrieval_report：answer 主指标、query_plus_trace_answer、
trace coverage、candidate 标签、文件/函数/类 P/R/F1、文件 MRR 与 @1/5/10/20 口径一致。
file 命中不获得函数/类命中，不将 Top 20 先去重成不同文件再评分。
合法空数组正常评分；失败不带 metrics；missing/skipped/error 不转换成 0。

报告兼容 cases→evaluation→routes，以 claude-search 为 key，保存 repo、完整 commit、
query_id、prompt 版本、快照摘要、CLI/模型版本、工具和隔离策略、预算及原始输出引用。
默认稳定输出 evaluation/claude/outputs/claude-evaluation.json，同路径重跑覆盖；raw 文件
用 case 序号命名，不将外部 query_id 拼接为路径。运行输出不可由 agent 读取。
现有多报告 viewer 增加 Claude 报告配置，沿用按 query_id 对齐及条件不一致提示。

## 8. 验收与实施边界

- 本地 Git fixture 验证：缺失下载、同版本复用、不同 commit 分离、内容失配拒绝、
  中断不发布、tracked 文件导出、symlink/LFS/submodule 不伪装完整、源码只读。
- 假 CLI 的 subprocess 验证：cwd、stdin 与 argv、无历史复用、结构化结果和排序、零命中、
  非法输出、鉴权失败、预算耗尽、超时/取消回收、报告和共享评分。
- 真实 CLI 验证：当前源码可读，写工具及网络/执行工具不可调用；其他项目、benchmark、
  记忆、结果和其他 query 临时文件的工具访问被拒绝。缺兼容网关或 key 时明确未验证，
  不将 fake CLI 的行为当成 Claude 的隔离证明。
- 两条 query 的隔离 canary：前一次临时写入的随机标记在下一次不可读，且未自动出现在
  下一次 prompt/状态中。不以模型回答“没看见”代替文件访问层检查。
- 真实 Claude 小样本先验证协议、工具及目录限制，记录认证/模型限制；不将 fixture 测试称为质量评测。
- 运行代码前激活 conda codesearch；提交前执行 ruff check .、ruff format --check .、pytest。

本次只写设计，不下载项目、不调用模型、不安装依赖、不提交或覆盖现有未提交改动。
源码缓存策略已确认；工具访问边界和认证兼容性在实施预检时验证，无法满足时明确停在
该边界，不把“独立源码目录”宣称为已经完成完整隔离。

## 9. 协议来源

- [CLI reference](https://code.claude.com/docs/en/cli-reference)
- [Memory](https://code.claude.com/docs/en/memory)
- [Headless / structured output](https://code.claude.com/docs/en/headless)
- [Bash sandbox and its scope](https://code.claude.com/docs/en/sandboxing)
- 当前仓库：ARCHITECTURE.md、evaluation/codegraph、evaluation/retrieval_metrics.py、
  evaluation/retrieval_report.py、evaluation/evaluation_compare_viewer.py。

在线文档用于解释协议，本地固定版本 --help 与真实契约验证决定实际支持能力。
设计已通过独立 builder check；检查结果为 nothing important left，不代表运行时隔离已经验证。
