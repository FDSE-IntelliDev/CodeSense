# Claude 每 query session 归档

用户要求同时保存每条 query 调用 Claude 的 agent trace，例如对应 session 文件。
采用原生 session JSONL 归档，保留既有最终 JSON 协议与计时；相比改用 stream-json，避免改变
结果解析协议，且直接提供用户需要的 session 文件。固定 Claude Code 2.1.289 已通过本地
Anthropic stub 验证：移除 --no-session-persistence 后，独立配置目录生成 session JSONL。

## 设计

- 入口顶部 SAVE_AGENT_TRACE 默认 True，经 main() 注入 ClaudeInvocation；False 时继续使用
  --no-session-persistence。每 query 分配独立 --session-id 和全新配置、临时目录。
- 自动记忆始终关闭，不传 continue/resume；历史 trace 留在只读源码快照之外，不供后续 query 读取。
- 在子进程退出或 kill/reap 后、临时目录清理前，仅按本次 UUID 收集原生 session JSONL。
  不复制整个 Claude 配置、不记录环境或认证内容；拒绝 symlink、歧义路径，缺失明确记录。
- CommandResult 携带可选 trace，runner 在搜索计时结束后写入每 query 的 raw 文件：
  000001.session.jsonl。报告记录路径、session ID、捕获状态；command.json 也记录状态。
- 正常、协议错误、预算不足、超时与取消都保留已有 trace；被强制终止时文件可能不完整，
  不伪造完整 trace。目录准备/版本预检未进入 query 时没有 query session。
- 原 raw 分代和报告原子发布规则不变；同一报告重跑后旧代仍按已有规则回收。

## 实施与验收

- [x] 先写回归测试：成功、多 query 隔离、禁用、失败/超时、缺失/越界 trace。
- [x] 实现 invocation、adapter 捕获和 runner 归档/报告，入口注入开关。
- [x] 真实 CLI 本地 stub 验证 session 内容、累计用量与跨 query 隔离。
- [x] 更新 README、原设计中的会话持久化约定与 CHANGELOG。
- [x] codesearch 环境运行相关测试、ruff check/format 和完整 pytest；区分既有失败。

## 验收记录（2026-11-16）

- Claude 相关单测与新增归档失败回归通过；2 项真实 CLI 本地 stub 测试通过，验证原生
  JSONL 含 tool_use/tool_result、session ID 一致、下一 query 不含上一条 canary。
- 独立评审发现可选 session 写盘失败会覆盖成功结果或原始错误；已用成功/错误两分支
  故障注入先复现、再修复并通过。复审 31 项定点测试通过，无剩余重要发现。
- ruff check . 与 ruff format --check . 通过。最终 pytest：1233 passed、1 failed、
  45 deselected（37.55 秒）；唯一失败为既有 CodeGraph 的 0.3 秒 timeout partial-output 测试。
- 仅归档原生 session JSONL，不复制完整配置/认证或大型工具结果附件，不保证完整可恢复会话。
  此次未调用付费模型；既有未保留 session 的历史调用无法补录。未提交或推送。
