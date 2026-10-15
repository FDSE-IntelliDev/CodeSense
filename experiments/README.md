# experiments/

每个实验一个目录，**配置和记录都在里面**，结果归档到 `runs/`（不进版本库）。

```
experiments/
└── EXP-0001-<短横线描述>/
    ├── config.yaml      跑什么（把这次实验的全部参数写死在里面）
    └── README.md        为什么跑、结果如何、结论是什么
```

## 命名

`EXP-<四位序号>-<短横线描述>`，序号只增不减。

改过的实验**开新号**，不要原地改旧实验——否则 README 里的结论和配置对不上，
这是实验记录最常见的失效方式。

## 配置要复制不要引用

`config.yaml` 必须是一份**独立的快照**：把参数的实际取值抄进来，
不要写「用默认值」——默认值会变，快照就不再能复现。
那个文件下周就会被改，到时候你没法知道当时到底跑的什么参数。

## 记录写在跑之前

README 里的「问题」和「假设」是**开跑前**写的，不是跑完补的。
跑完再补，写出来的一定是对结果的事后解释。

建议的结构：

```markdown
# EXP-0001-<描述>

## 问题
这次想验证什么？

## 假设
预期会看到什么？为什么？

## 配置差异
和哪个实验对比，只差哪一个变量？

## 结果
（跑完填）

## 结论
（跑完填）假设成立了吗？下一步做什么？
```

## 消融只改一个变量

对照组和实验组之间**只能差一个变量**。同时改两处，结果变了你也不知道是谁的功劳。

## 跑之前确认工作区是干净的

归档里的 `git_dirty` 必须是 `no`。带着未提交改动跑出来的结果，
三个月后没有任何办法复现——你不知道当时那些改动是什么。

## Trace 搜索任务 benchmark 的记录口径

任务级样本由 `scripts/mine_trace_queries.py` 写入独立的
`codesense-task-query.jsonl`：一条 trace 可以产生多条任务记录，每条记录有一条语义
query、片段级 `answer` 和共享的 `trace_answer`。不要与旧的「每个搜索命令一条
query」样本混合计算均值。运行 `scripts/evaluation.py` 前固定仓库 revision、模型、
route、top-20 限制及环境，并预热或复用索引。

对每个 route，实验 README 应记录有效 trace/任务数、每任务平均搜索调用数、
有文件 gold 和函数 gold 的任务占比、跳过原因，以及 file recall、observed file
precision、函数 gold 存在时的 function recall/precision。`candidate_answers`
不是主 gold；共享的 `trace_answer` 是辅助覆盖率，单独报告。

在线时间只围绕每条任务的一次 `Project.search()`：逐条保留 `wall_elapsed`
和 `result.elapsed`，汇总完成任务的均值、中位数及 nearest-rank P95；错误调用
保留耗时但不纳入分布。请求 route 与实际 route 不同时计为 degraded，准确率和
耗时仍保留，同时另报 faithful-only 的耗时分布。索引下载、构建和首次打开属于
离线成本，另列耗时与硬件条件，不能计入在线搜索。

扩大样本前人工抽查少量 resolved Java trace：核对同一目标是否合并、不同目标
是否分开；query 是否在任务开始时可提出且与片段 gold 一致；函数 gold 是否具有
搜索、精确读取、base-commit AST 和更晚独立使用的证据链；其他任务的 event
是否越界进入 query 或 gold。记录错误样本的 `trajectory_id`、任务 ID、问题类型
和处理决定，保留 JSONL/viewer 截图或报告路径，不把未审查样本当作质量结论。
