# 统一事件缓存：实施与验证记录

日期：2026-11-27。对应[设计](../specs/2026-11-27-trace-event-evidence-cache-design.md)与[计划](2026-11-27-trace-event-evidence-cache.md)。

## 实施范围

当前脚本的 sequential 流程使用统一缓存；旧 retrospective 库接口保留兼容行为。
搜索分组仅保留完整搜索配对，多余事件被归一化移除并记录 `non_search_context_removed`。
新增 query 上下文是明确 assistant 文本，与搜索归属和向后标注证据分别保存。

参数仍在入口顶部手动修改。新增组内/搜索后文本共用 12000 字符，搜索后默认两条独立
assistant 消息，遇到下一工具动作提前结束。可能丢掉较远总结，实验时可调整注入参数。
本次在已有脏工作区保留用户修改，未创建分支、提交或推送；审查按本轮文件及备份增量进行。

## 回归与审查

- `ruff check .`、`ruff format --check .` 均通过。
- 相关 175 项测试通过，覆盖缓存失败/空复用、并行反序配对、无 ID 唯一配对、Java 路径与
  编辑后行号、不同符号归属、定向搜索、同调用先搜后读/编辑、上下文预算及片外补标隔离。
- 首次完整 pytest 在沙箱内因本地 HTTP 端口权限失败；允许本地测试操作后运行完整回归。
- 完整运行的 `CodeGraph` 原生 argv 测试曾启动超时，独立重跑通过。
  既有 `test_timeout_kills_child_and_keeps_partial_output` 独立重跑仍失败：0.3 秒内
  子进程尚未打印 `partial`。本轮未改该测试或 CodeGraph 实现。
- 排除上述单个用例后，全仓回归 **1341 passed, 46 deselected**；46 项为默认排除的
  45 项 slow 测试与该超时用例。后新增片外补标隔离测试已包含在 175 项相关测试中。
- 独立只读审查发现的配对、Java 路径/范围、LLM 文件归属、全仓重复搜索、分片边界、
  内部编辑顺序、证据来源和后缀复制问题，均已加入复现或回归检查并修正。
- 正式 TaskFlow 目录原有 7 份 JSONL 校验和全部保持一致。

测试日志保存在 `/private/tmp/codesense-evidence-final-targeted.log`、
`/private/tmp/codesense-evidence-final-pytest.log` 与 `/private/tmp/codesense-evidence-codegraph-retry.log`。

## 真实轨迹的固定响应回放

使用用户原运行日志中的分组，复用 12 条真实 TaskFlow 轨迹及对应本地基线。
**单对抽取采用可检查的固定响应替身，未调用真实模型；下列计数不表示真实 query 产量、
质量、召回或付费模型调用数的提升。** 23 个未入片 episode 保留独立诊断，未擅自增加分片。

| 仓库 | Issue 短 ID | Episode | 入片 Episode | 有符号 gold 的片 | 文件 gold 待补标 | 无后续使用 | 无有效候选 |
|---|---|---:|---:|---:|---:|---:|---:|
| ansible/ansible | 106909db | 5 | 3 | 2 | 0 | 0 | 1 |
| internetarchive/openlibrary | 0dc5b20f | 11 | 8 | 1 | 0 | 0 | 0 |
| qutebrowser/qutebrowser | 0d2afd58 | 6 | 5 | 1 | 0 | 0 | 0 |
| ansible/ansible | 1b70260d | 10 | 4 | 1 | 0 | 0 | 1 |
| internetarchive/openlibrary | 123e6e5e | 9 | 7 | 2 | 0 | 0 | 0 |
| qutebrowser/qutebrowser | 46e6839e | 7 | 6 | 2 | 1 | 0 | 0 |
| ansible/ansible | 395e5e20 | 7 | 6 | 2 | 0 | 1 | 0 |
| internetarchive/openlibrary | 1be7de78 | 5 | 4 | 1 | 0 | 0 | 0 |
| qutebrowser/qutebrowser | 479aa075 | 4 | 2 | 1 | 0 | 0 | 0 |
| ansible/ansible | 48915637 | 6 | 4 | 1 | 0 | 1 | 0 |
| internetarchive/openlibrary | 25858f9f | 4 | 3 | 1 | 0 | 2 | 0 |
| qutebrowser/qutebrowser | 52708364 | 11 | 10 | 2 | 0 | 0 | 0 |
| 合计 | 12 条 trace | 85 | 62 | 17 | 1 | 4 | 2 |

24 个分片中，17 个可得到符号，1 个需要既有批量符号补标，4 个缺后续使用，2 个缺有效候选。
85 个 episode 中 50 个有候选。替身共响应 145 次单对请求，缓存复用 147 次；
这些数字只用于核对解析不会按分片重复调用，不能外推真实模型的费用。

逐 episode 的调用、返回、候选、分片归属、解析状态及错误，以及逐片使用事件列表见
[离线审计 JSON](/private/tmp/codesense-evidence-replay/audit.json)。
可复现脚本为[本地固定响应回放](/private/tmp/codesense-evidence-replay.py)。

Open Library `123e6e5e` 的独立搜索片 `[15,16]` 用事件 18、23、30、44 的后续使用得到
`scripts/affiliate_server.py` 内 `get_pending_books` 和 `process_amazon_batch` 两个基线符号。
固定 query 为 “How do the affiliate queue and batch processor share responsibility for lookup and import staging?”。
该 query 是回放夹具，不是模型质量评测结果。首次搜索 cutoff 仍为 15，query 引用为 issue-only 的 `[]`；
后续工具证据仅用于标注，不会作为搜索前已知内容。
[完整回放样本](/private/tmp/codesense-evidence-replay/sample.jsonl)保留实际 prompt 与调用级证据。

无使用样例可在审计 JSON 的 Ansible `395e5e20` 与 Open Library `25858f9f` 分片中查看，
它们仍被保留为候选而不会仅凭重复搜索输出提升为 gold。

## 当前边界

- 未重跑真实模型，也未向外部服务发送轨迹；真实 query 质量及实际样本数量尚待实跑确认。
- 动态 shell/Python 编辑的内部顺序无法可靠核验时，等待独立后续操作；简单 `sed -i` 可结合
  顺序 diff 确认。多目标读输出不能唯一归属时保守丢弃，可能降低召回。
- LLM 解析只接收单对调用/输出，但 query 生成会看到本片观察用于总结；cutoff 与引用校验
  可阻止非法事件引用，仍需抽样审核自然语言是否暗含未来事实。
