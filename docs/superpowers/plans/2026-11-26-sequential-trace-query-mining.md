# 逐切片 Query 生成实施计划

> 后续更新：共享事件缓存、向后取证和新增 assistant 上下文已按
> [2026-11-27 计划](2026-11-27-trace-event-evidence-cache.md)实施。

> **For agentic workers:** Use superpowers:executing-plans to implement task-by-task and verify before completion.

**目标** Open-SWE 和 TaskFlow 按切片顺序生成 query 与摘要，自动导出带基线答案的正式样本。

**设计** [逐切片 Query 生成设计](../specs/2026-11-26-sequential-trace-query-mining-design.md)

## 任务 1 · 保存切片搜索时点并裁剪上下文

- [x] 写回归用例，覆盖并行切片共用同一搜索事件、事件编号稀疏以及较早切片的晚到结论。
- [x] 在 `evaluation/models.py` 和 `evaluation/task_segmentation.py` 中保留已配对搜索的首个事件编号。按原 `task_index` 完成后续处理。
- [x] 在 `evaluation/task_context.py` 中校验摘要证据 ID，按每片截止点选择已经发生的事实和行动。去重和字符预算采用确定性排序，最终按时间渲染。
- [x] 用 `pytest tests/unit/evaluation/test_task_segmentation.py tests/unit/evaluation/test_query_mining.py` 验证。

## 任务 2 · 共享挖掘流程直接生成正式样本

- [x] 增加 Python 真实形状 fixture，先写失败测试。用三片交叠轨迹分别覆盖文件级补标、有证据但无 gold 的摘要，以及越界引用和畸形模型输出。
- [x] `evaluation/query_mining.py` 增加逐片模式，复用分段、监督、批量补标和 `PreparedQuery` 构造。原有 API 的旧模式用于重放与回归。
- [x] 从 Open-SWE 原始消息按编号取得 `reasoning_content` 和显式 `think`，从 TaskFlow 的 `TraceEvent.text` 取得可见说明。保留切片中已配对的工具归属。
- [x] 每片把摘要和 query 独立校验。摘要的证据范围以当前可见切片为准，query 引用只接受截止点前真实呈现的事件。记录 prompt、上下文、摘要、来源和统计。
- [x] 跑 query mining、TaskFlow adapter 和语义 pipeline 的定向回归。

## 任务 3 · 两个入口、真实小样本与全仓回归

- [x] 以测试确保 Open-SWE 和 TaskFlow 均从各自现有输入进入逐片流程。测试输出全部指向临时目录。
- [x] `scripts/mine_trace_queries.py` 保持手动配置，两个数据源都直接输出正式 query JSONL。移除旧的人工绑定、审阅导出和相应设置。
- [x] 更新 `evaluation/README.md` 和变更记录。试跑使用独立于原 benchmark 的输出路径。
- [x] 用两个来源的本地原始样本回放逐片 prompt 和基线校验，记录调用数、跳过原因和使用前序发现的样本。通过现有 viewer 的本地 API 读回 3 条样本。
- [ ] 使用已配置模型试跑。自动审批拦截了向外部模型服务发送轨迹与代码，待明确授权后再检验生成质量。
- [x] `ruff check .` 和 `ruff format --check .` 通过。移除人工审阅流程后，全仓 `pytest` 通过 1308 项，45 项按默认配置排除。

## 任务 4 · 识别并抽取复合搜索调用

- [x] 并行调用回归覆盖复合命令的分片识别、单对抽取、空结果和片内使用证据。
- [x] 识别未被引用的 `&&` 和白名单子命令，保留原调用与结果的配对。独立命令继续采用原解析策略。
- [x] 对复合搜索配对逐一抽取文件、函数和类，按基线声明与片内后续使用校验，并保留切片级符号补标。
- [x] 更新运行说明、设计文档和变更记录。Open Library 离线回放可用事件 15 → 16 分片并写出基线校验通过的样本。Ruff 检查通过。一轮全仓 pytest 通过 1316 项。最终检查中已有 CodeGraph 超时测试出现波动，单独重跑通过。
