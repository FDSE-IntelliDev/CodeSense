# Claude baseline 命令行协议

日期：2026-11-10；验收更新：2026-11-11。模型与工具策略已由用户确认并实现，真实 CLI 本地契约测试与两条 Qwen 网关调用通过。
本机核对版本为 Claude Code 2.1.289。

## 本轮明确要求

- 使用 Claude Code 非交互模式执行当前 query，模型参数统一为 `qwen3.7-plus`。
- 禁止 agent 网络搜索，工具读取范围不得超出 `evaluation/claude/projects/`。
- 原始 JSON 和最终报告包含模型返回 token 用量、CLI 耗时及外部进程计时。
- 保持每个 query 新会话，repo＋commit 专属干净源码只读复用。

记忆相关设置必须显式传入子进程：`CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`，即使父环境中为 0
也覆盖为 1；本次 --settings 同时设 `autoMemoryEnabled=false`。每条 query 使用独立空的
CLAUDE_CONFIG_DIR，不复用 transcript，不使用 continue/resume/fork-session，不删除用户已有记忆。
2026-11-16 新增每 query trace 归档：默认启用临时 session 落盘，按本次 UUID 保存原生 JSONL，
再清理该 query 的配置。归档在源码快照之外，下一条 query 使用新目录；SAVE_AGENT_TRACE=False
时恢复 --no-session-persistence。此开关不启用自动记忆。

## 工具选择与读取边界

用户明确调整为不配置工具白名单：删除 --tools 与 --allowedTools，使用以下黑名单：
`WebSearch,WebFetch,Bash,PowerShell,Agent,Task,mcp__*,Edit,Write,NotebookEdit`。
不自行添加其他 disallowedTools 项。目录、会话和记忆边界仍按已提出的要求保持。
--restricted 保留用于文件工具的工作目录约束；该模式本身也会关闭代码执行工具，
不应将本命令宣称为“默认模式下只减去黑名单”的全部工具集合。固定 CLI 版本下记录实际工具清单。
如果后续要求恢复命令执行，需重新设计 OS 沙箱与网络隔离验证，不能只删除 deny。

`PROJECT_ROOT` 为 `evaluation/claude/projects/<owner>__<repo>__<full_commit>` 的绝对规范路径。
runner 在起进程前验证其位于 projects 根内，并拒绝逃逸的源码 symlink。
在当前快照中设置 cwd，不传 --add-dir；由 --restricted 收紧文件工具的工作目录边界。
这样可读源码范围是 projects 中的当前快照，比开放所有项目更窄。
不用 `Read(路径)` allow 规则单独充当限制：默认允许的读取与 allow 规则不等于闭合白名单。

关闭 WebSearch、WebFetch、命令执行、Agent/Task、MCP、skills 和自定义扩展。
Claude CLI 仍必须连接模型 API，不能使用整体 network=none；禁用的是 agent 搜索/抓取互联网的能力。
程序加载二进制、库与认证是 CLI 自身运行所需访问，不属于 agent 可调用的源码读取工具。
--restricted 本身不是对 Claude CLI 整个进程的文件系统挂载隔离；实施后仍需验证工具级越界拒绝。

## 命令

以下变量由 runner 构造，均不是需要用户维护的配置文件：

- PROJECT_ROOT：上述当前快照绝对路径。
- CLAUDE_BASE_URL：可显式覆盖的 Anthropic-compatible 地址；默认同 CodeSense 北京按量计费
  服务的 Anthropic 入口 `https://dashscope.aliyuncs.com/apps/anthropic`，不继承个人 settings。
- CODESENSE_API_KEY：唯一应用侧密钥来源；映射为本次子进程的 ANTHROPIC_API_KEY。
- QUERY_PROMPT_FILE：本次调用的 prompt 临时文件，或实际实现中直接将 prompt bytes 写 stdin。
- RAW_JSON_FILE / RAW_STDERR_FILE：外部输出目录中的原始证据路径，不在 agent 可读目录中。
- HITS_SCHEMA：下节 JSON Schema，由适配器定义，不要求用户另存配置。
- CLAUDE_SESSION_ID：每条 query 新生成的 UUID，由入口适配层设置，不复用前一条的 ID。
- AGENT_MAX_TURNS：本提案示例为 40，入口顶部 MAX_TURNS 经构造函数传入，再生成 Claude CLI 参数，最终值记入报告。

```bash
(
  cd -- "$PROJECT_ROOT" || exit 1

  unset ANTHROPIC_AUTH_TOKEN CLAUDE_CODE_OAUTH_TOKEN
  export ANTHROPIC_API_KEY="${CODESENSE_API_KEY:?CODESENSE_API_KEY is required}"
  export ANTHROPIC_BASE_URL="${CLAUDE_BASE_URL:-https://dashscope.aliyuncs.com/apps/anthropic}"
  export CLAUDE_CODE_DISABLE_AUTO_MEMORY=1

  claude --print \
    --model qwen3.7-plus \
    --safe-mode \
    --restricted \
    --setting-sources "" \
    --session-id "$CLAUDE_SESSION_ID" \
    --disable-slash-commands \
    --no-chrome \
    --strict-mcp-config \
    --mcp-config '{"mcpServers":{}}' \
    --disallowedTools 'WebSearch,WebFetch,Bash,PowerShell,Agent,Task,mcp__*,Edit,Write,NotebookEdit' \
    --permission-mode dontAsk \
    --permission-prompts none \
    --settings '{"autoMemoryEnabled":false,"permissions":{"blockReadsOutsideWorkingDirectories":true}}' \
    --max-turns "$AGENT_MAX_TURNS" \
    --output-format json \
    --json-schema "$HITS_SCHEMA" \
    < "$QUERY_PROMPT_FILE" \
    > "$RAW_JSON_FILE" \
    2> "$RAW_STDERR_FILE"
)
```

这是供 review 的 shell 等价形式。实际 adapter 使用 subprocess argv 列表与环境字典，shell=False，
cwd=PROJECT_ROOT，stdin 写 prompt，stdout/stderr 捕获 bytes。不会调用 shell 来拼 query。
启动时清除相冲突的个人认证/provider/model 环境，明确注入选定网关与 key；key 不出现在 argv 或报告。
除 agent 回合上限外，外部 runner 还要用有限墙钟超时终止并回收进程组。
不使用 continue/resume/fork-session、fallback-model 或 dangerously-skip-permissions。
组织策略若增加了目录或启用了扩展，必须在预检中发现并拒绝不符合该边界的调用。

## 搜索 prompt 与结果 schema

统一 prompt 说明当前工作目录就是目标版本源码。要求通过本地源码完成当前 query，
返回按相关性排序的最多 20 个代码元素，逐个给出可核验的源码位置；不足时如实返回。
只提供当前 query，不附加 gold、其他 query 或历史结果；不要求模型自己估算 token、时间或费用。

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": ["hits"],
  "properties": {
    "hits": {
      "type": "array",
      "maxItems": 20,
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": ["file", "name", "kind", "line", "end_line", "why"],
        "properties": {
          "file": {"type": "string", "minLength": 1},
          "name": {"type": "string"},
          "kind": {"type": "string", "enum": ["function", "method", "class", "file"]},
          "line": {"type": "integer", "minimum": 1},
          "end_line": {"type": "integer", "minimum": 1},
          "why": {"type": "string", "minLength": 1}
        }
      }
    }
  }
}
```

数组顺序就是 rank。file 为相对当前项目的路径，runner 校验文件存在、解析后仍在当前快照内、
line <= end_line <= 文件行数，以及元素不重复。file 级命中的 name 为空。
--json-schema 控制的是 structured_output，不覆盖 CLI 外层结果元数据。
第三方模型的结构化输出工具兼容性需要小样本验证；不支持时报告 protocol_error，不静默
降级成自由文本解析，也不修改 query 自动重跑。

## Token 与时间契约

原始 --output-format json 输出完整留存，不只取 structured_output。
最终报告在 hits 外增加 runtime 对象，字段来自 CLI/runner，而非模型生成：

| 最终字段 | 来源与语义 |
| --- | --- |
| model_requested | 固定 qwen3.7-plus |
| model_usage | CLI modelUsage 完整内容；保留实际模型、按模型 token 与估算成本 |
| usage | CLI usage 完整内容，保留 input/output/cache 计数与服务端工具统计 |
| duration_ms | CLI 自报总耗时，保留原值 |
| duration_api_ms | CLI 自报 API 耗时，保留原值，不擅自声称是纯推理时间 |
| search_elapsed_ms | runner perf_counter，从起 Claude 进程到退出并收齐原始输出 |
| prepare_elapsed_ms | 下载、快照校验与临时运行环境准备，独立记录 |
| num_turns | CLI 自报 agent 回合数 |
| cli_cost_usd_estimate | CLI total_cost_usd，第三方模型下可能未知或不准确，不当成结算金额 |
| cli_is_error / cli_subtype | CLI 返回状态；结合退出码判定成功 |

usage 中 input_tokens、output_tokens、cache_read_input_tokens、cache_creation_input_tokens
原样保存；不假设不同 provider 的缓存 token 口径可直接相加。若提供总量，必须标注采用的
provider 口径。缺失字段保存 null 并标注 unavailable，不填 0。
统计是整条 agent 调用的累计值，不能仅使用最后一次模型响应的 usage。
如 CLI 的聚合值不能在固定版本上证实，就以 stream-json 的逐轮记录核对后再决定汇总方式。

除工具黑名单外，验收检查发往网关的 tools 声明不含服务端 web_search/web_fetch，
并检查可取得的原始响应/server_tool_use 搜索计数。发现实际联网搜索即本条违反协议，
不作为有效检索样本。不能只依赖模型口头声称没有搜索。

## 模型名称与网关

按用户最新要求固定 --model qwen3.7-plus，与 scripts/evaluation.py 的 MODEL 一致，不自动替换或回退。
ANTHROPIC_API_KEY 指定认证，ANTHROPIC_BASE_URL 指定模型请求地址，它们本身不选择模型。
模型由 --model 显式选择；也可使用 ANTHROPIC_MODEL，但本设计只保留 --model 一个模型来源。
这些 export 放在子 shell 中时只影响该次调用及其子进程；Python 实现通过独立 env 字典达到同样效果。
网关必须支持 Anthropic Messages API 和 qwen3.7-plus 的工具调用/结构化结果。
现有 scripts/evaluation.py 的 BASE_URL 为 OpenAI-compatible 的 compatible-mode/v1，
不能在未验证协议兼容时直接复用为 ANTHROPIC_BASE_URL；模型名相同不代表两个协议的 URL 相同。
2026-11-10 已核对阿里云 Base URL 总览：北京按量计费的 OpenAI 入口为
https://dashscope.aliyuncs.com/compatible-mode/v1，对应 Anthropic 入口为
https://dashscope.aliyuncs.com/apps/anthropic。二者属于同一地域、同一按量计费服务；
使用匹配的百炼通用 API Key，不需要切换 Coding Plan 或使用其专属 Key。
2026-11-11 已通过该地址完成两条真实 qwen3.7-plus 搜索，当前账号权限、工具调用与 schema 输出已验证；完整 benchmark 尚未运行。
实现只把官方确认的 Anthropic 地址作为入口默认值，不机械改写用户传入的第三方 URL。
请求名称、返回名称和时间共同记录，别名不等于冻结权重。
本次发现进程环境与个人 Claude settings 中的网关不同，实际调用必须显式注入网关，
不让本机个人配置决定本实验的目标服务。未检查或输出任何密钥。

## Review 与实施状态

用户已明确模型改为 qwen3.7-plus，并删除工具白名单，只使用指定 disallowedTools。
主设计以本文件的最新模型与工具策略为准；[实施计划](../plans/2026-11-10-claude-search-baseline.md)已完成执行。
固定版本参数、结构化工具、实际越界读取拒绝、工具声明黑名单、Bash 拒绝和累计 token 已通过本地 stub 验证。
真实 Qwen 两条调用均成功，CLI usage 的 web search/fetch 计数均为零；证据范围与限制见
[验证记录](../../../evaluation/claude/README.md#验证状态)。

## 来源

- [Claude CLI reference](https://code.claude.com/docs/en/cli-reference)
- [Permissions and working-directory boundaries](https://code.claude.com/docs/en/permissions)
- [Headless JSON output](https://code.claude.com/docs/en/headless)
- [Result and ModelUsage types](https://code.claude.com/docs/en/agent-sdk/typescript)
- [Model selection](https://code.claude.com/docs/en/model-config)
- [Gateway configuration](https://code.claude.com/docs/en/llm-gateway)
- [Auto memory switch](https://code.claude.com/docs/en/memory)
- [百炼 Base URL 总览](https://help.aliyun.com/zh/model-studio/base-url)
- [百炼 Claude Code 按量接入](https://help.aliyun.com/zh/model-studio/claude-code)
