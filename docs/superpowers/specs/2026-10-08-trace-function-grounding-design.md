# Trace Benchmark AST 函数接地设计

> 状态：待审核
>
> 日期：2026-10-08
>
> 范围：在现有命令级 Open-SWE-Traces benchmark pipeline 中，用 base commit
> 源码和 Java AST 为搜索结果补充高置信度函数答案；本阶段不实现 LLM 语义分片

## 1. 背景与目标

当前 pipeline 已识别 `find`、`grep`、`rg` 以及若干显式搜索工具，并使用后续
`view`、`cat`、继续搜索、引用或编辑行为判断某个候选文件是否真正被 Agent 使用。
这套确定性门禁能够产生较可靠的文件级 gold，但函数级 gold 很少：搜索结果通常只有
文件路径或 `file:line`，后续读取到的源码也没有通过 Java AST 映射回方法。

本阶段的目标是保持“一次搜索命令一个 episode”的现有数据模型不变，只补充可验证的
函数级答案：

1. 保持现有文件级 gold / candidate 构造规则不变；
2. 从 gold 文件的后续精确行范围读取中生成待确认函数，并由更晚的实际使用事件确认；
3. 只接受 base commit 中真实存在的函数；
4. 识别 `cd ... && find/grep/rg ...` 形式的搜索命令；
5. 保持现有 query 生成 prompt、JSONL 主结构和 evaluator 评分逻辑不变。

该能力也将作为未来第二阶段“LLM 语义分片 + AST 接地”的公共基础。第二阶段是否实施，
由本阶段生成的 benchmark 质量评估结果决定。

## 2. 非目标

- 不让 LLM 生成、猜测或审核函数答案；
- 不改变当前命令级 episode 的切分方式；
- 不合并同一 trace 中语义相近的多次搜索；
- 不实现完整 trace 压缩或 LLM 语义分片；
- 不把完整文件内的所有函数加入 gold；
- 不把无范围的 `cat/view` 自动解释为某个具体函数；
- 不支持 `git grep`、`fd`、`ag`、`ack` 等新的搜索命令；
- 不把编译、测试或日志管道中的 `grep` 当作代码搜索；
- 不修改 CodeSense 的构建、索引或实际搜索逻辑。

## 3. 设计原则

### 3.1 LLM 与确定性程序继续分工

```text
issue + 搜索前推理 + 搜索动作 --LLM--> semantic query

搜索结果 + 后续使用事件 + base commit Java AST
                                  --确定性规则--> file/function gold
```

LLM 仍然只负责语义化 query。函数答案必须来自可回溯的 trace 事件和 base commit 源码。

### 3.2 高精度优先

宁可保留文件级答案，也不在证据有歧义时填入函数：

- 没有行号、范围或明确函数名的整文件读取，只提供文件级证据；
- 一个读取范围命中的 callable 无论数量多少，都先保留为待确认候选，只把后续确实使用的
  callable 提升为函数答案；
- 搜索结果自身的 `file:line`、声明文本或函数名只能辅助回溯，不能绕过“后续精确读取 +
  更后续实际使用”门禁；
- 新增或重命名、在 base commit 中不存在的函数不得进入本次 episode 的函数 gold。

### 3.3 参数注入

仓库路径不写死在模块中。入口脚本通过现有 `resolve_repo(repo, base_commit)` 获得工作树，
再把函数接地器注入 query mining / supervision 流程。模块 import 时不读盘、不加载 parser。

## 4. 新增组件

新增 `evaluation/function_grounding.py`，提供一个小型、只读的 Java 函数接地器：

```python
class FunctionGrounder:
    def __init__(self, repo_root: Path): ...

    def functions_in_range(
        self, file: str, start_line: int, end_line: int
    ) -> tuple[str, ...]: ...

    def existing_functions(
        self, file: str, functions: Iterable[str]
    ) -> tuple[str, ...]: ...
```

内部复用 `JavaDeclarationScanner.for_java()`，只考虑：

```text
kind in {"method", "constructor"}
```

每个声明保留简单函数名、`line` 和 `end_line`。接地器按文件缓存扫描结果，同一 trace 或
同一仓库中的重复查询不会反复解析同一个 Java 文件。

### 4.1 安全读取

trace 中的文件路径必须：

- 是规范化后的仓库相对 `.java` 路径；
- resolve 后仍位于 `repo_root` 内；
- 指向可读取的普通文件。

路径越界、文件不存在、UTF-8 读取失败或 Java 解析失败时返回空结果，保留原有文件级答案，
不终止整条 trace。

### 4.2 精确读取范围提取

函数候选只从搜索 episode 之后、明确读取该候选文件具体行范围的 assistant 工具动作中产生。
首版支持当前 trace 中已经出现的两类精确读取：

```json
{"command":"view","path":"src/main/java/Foo.java","view_range":[150,180]}
```

```text
sed -n '150,180p' src/main/java/Foo.java
```

单行形式 `sed -n '160p'` 归一化为 `[160, 160]`。命令解析只读取字符串，不执行 trace
命令。`cat`、无范围 `view`、宽泛 `head/tail` 和无法唯一确定文件及行范围的复合命令仍只提供
文件级使用证据。

搜索 event 自身返回的 `Foo.java:160` 不是读取行为，不能直接创建或确认函数候选。它仍保留在
`CandidateLocation` 中供审计，但不会进入函数 gold 计算。

### 4.3 AST 范围接地

对于精确读取得到的 `[start_line, end_line]`，读取 base commit 下的 Java 文件，寻找满足：

```text
declaration.line <= end_line
AND declaration.end_line >= start_line
```

的 callable：

- 一个或多个不同 callable：全部暂存为该次读取的待确认函数，继续扫描后续事件；
- 零个 callable：只保留文件级 `opened` 证据。

范围接地直接使用 base commit 源文件，不依赖 tool output 是否带行号。
读取动作本身只能证明 Agent 使用了文件，不能证明范围内的某个函数就是应被检索到的答案；即使范围
只覆盖一个 callable，也必须由该事件之后的独立使用证据确认。

无 `view_range` 的 `cat/view/read` 仍只证明文件被使用，不推断函数。这样避免把打开整个文件
误解为使用了文件内所有方法。

### 4.4 读取范围函数的后续使用确认

不能仅因为 callable 出现在读取窗口里就把它加入 gold，即使窗口只覆盖一个 callable。
程序为该文件和所属搜索 episode 保存内部待确认记录，并从该读取事件之后继续寻找函数级使用证据：

```python
PendingFunction(
    file: str,
    function: str,
    producer_anchor: int,
    read_event_index: int,
)
```

以下行为可以确认待选函数：

1. 后续搜索动作把该函数名作为关键词或搜索范围；
2. 后续另一个 `view_range` 唯一覆盖该函数；后一个读取事件可以确认前一个读取事件产生的候选，
   但不能用来确认它自己新产生的候选；
3. 后续 assistant 推理明确使用完整路径加函数名，或唯一的文件名加函数名；
4. 后续编辑动作明确修改该函数，且该函数在 base commit 中已经存在；
5. 最终回答以正向语义明确提到对应文件和该函数，且函数通过 base commit 校验。

如果后续分别使用了范围内的多个函数，则这些函数都可以进入该 episode 的函数 gold。范围只包含
一个函数时也应用同一规则：有后续证据才提升；否则仍为文件级答案。未确认函数只存在于内部待确认
集合，不写入公开的 `answer` 或 `candidate_answers`。

下列情况不算后续使用：

- 函数名只出现在 tool output、编译日志、测试日志或宽泛搜索的返回列表中；
- assistant 只提到一个在多个候选文件中都存在的通用函数名，没有文件或类限定；
- patch 或最终回答提到修复中新建、但 base commit 中不存在的函数；
- 只再次打开同一整个文件，没有函数名或更窄的读取范围。

现有“同一文件的后续使用归属最近一次搜索 producer”规则继续生效。如果待确认范围之后出现了一个
更新的搜索 episode，并再次返回同一文件，则再往后的函数使用归属新 episode，不能回填到旧
episode。这避免一份函数证据重复奖励多条 query。

### 4.5 明确函数名校验

现有逻辑从 assistant 引用、搜索动作、编辑内容或最终回答中提取到函数名时，接地器只保留
对应文件在 base commit 中真实声明的名称。函数名沿用现有简单名口径：去掉类前缀和参数签名，
重载按同名处理。

本规则只约束 episode 的 `answer.functions`。现有 `trace_answer` 仍由
`answer_cleaning.clean_record()` 标注 `function_exist`，保持 trace 级辅助答案的历史信息。

## 5. 接入现有 supervision 流程

### 5.1 API 调整

以下函数增加可选的关键字参数，保持现有测试和调用者兼容：

```python
supervise_search_episodes(case, *, grounder: FunctionGrounder | None = None)
mine_queries(case, generator, *, prompt_version=..., grounder=None)
```

未注入 grounder 时维持当前行为，便于 dry-run、单元测试和仓库解析失败时降级。

### 5.2 文件候选解析

`parse_episode_candidates()` 继续解析路径、行号和声明文本，但在严格模式下只使用路径参与文件级
gold / candidate 划分：

1. 搜索结果中的函数名和行号保留在内部候选上供审计；
2. 它们不能直接进入 `answer.functions`；
3. 文件仍按现有后续 `opened` / `searched` / `edited` / `referenced` 证据分为 gold 和 candidate；
4. `find`、`grep -l` 和普通文件列表继续产生文件级候选。

不要求修改输出 JSON schema；`CandidateLocation` 仍是内部对象。

### 5.3 UsageEvidence 函数选择

候选文件被后续行为确认成文件 gold 后，函数必须按以下顺序产生：

1. 在搜索 episode 之后找到该文件的精确行范围读取；
2. 用 base commit AST 将范围映射为一个或多个 `PendingFunction`；
3. 在 `read_event_index` 之后找到对 pending function 的实际使用；
4. 再次校验函数存在于 base commit；
5. 只有通过全部步骤的函数进入 `answer.functions`，否则 functions 为空。

搜索 event 自身的行号、声明或函数名，以及读取事件自身，都不能替代第 3 步的未来使用证据。

现有 `opened`、`searched`、`edited`、`referenced` kind 不扩展，JSONL schema 不增加新的
必填字段。证据仍可通过 `event_index`、原始 `source_events` 和候选行号回溯。

### 5.4 最终回答补全

`_add_final_answer_function_evidence()` 在 grounder 存在时，必须过滤 base commit 中不存在的
函数。未注入 grounder 时保持当前兼容行为。

## 6. 仓库解析与数据流

当前脚本在 `mine_queries()` 完成后才解析仓库并执行 `clean_record()`。AST 接地需要在
supervision 阶段读取源码，因此调整为：

```text
TraceCase
   |
   +--> resolve_repo(repo, base_commit) --> repo_root
   |                                      |
   |                                      +--> FunctionGrounder（按 repo/commit 缓存）
   |
   +--> mine_queries(case, grounder=...)
             |
             +--> supervise_search_episodes(case, grounder=...)
             +--> LLM query generation
             +--> PreparedQuery
   |
   +--> clean_record(row, same repo_root)
   +--> JSONL
```

`scripts/mine_trace_queries.py` 只负责编排：

- 继续按 `(repo, base_commit)` 缓存 `repo_root`；
- 同一 key 同时缓存一个 `FunctionGrounder`；
- 仓库解析失败时记录现有 `repo_resolve_failed:*`，以 `grounder=None` 降级生成文件级结果；
- `clean_record()` 复用同一个 repo root，不重复 clone 或 checkout；
- dry-run 默认不解析仓库，维持低成本 prompt 预览。

## 7. Shell 搜索识别修复

`_contains_search_command()` 继续只解析字符串，绝不执行 trace 命令。它将识别 shell 控制符
分隔的命令段：

```text
cd /workspace/repo && grep -R "Retry" src/main/java
cd /workspace/repo && find src/main/java -name '*.java'
cd /workspace/repo; rg "PageRequest" src/main/java
```

只在命令开头或 `&&`、`||`、`;` 之后识别 `find`、`grep`、`rg`。不把 `|` 后面的 grep
识别为代码搜索，因此下面的日志过滤保持非搜索：

```text
mvn test | grep ERROR
```

JSON 字符串、Python literal 和已知 `command/cmd/shell` 字段仍沿用现有递归解包逻辑。

## 8. 失败与降级语义

| 情况 | 行为 |
|---|---|
| 缺少 base commit | 不创建 grounder，维持文件级结果 |
| repo checkout 失败 | 记录原因，继续无 AST 接地 |
| Java 文件不存在 | 保留文件答案，函数为空 |
| Java 文件解析失败 | 保留文件答案，函数为空 |
| 搜索结果有 `file:line`，但没有后续精确读取 | 保留文件答案，函数为空 |
| 精确读取范围不在任何 callable | 保留文件答案，函数为空 |
| view range 覆盖一个或多个 callable，后续未使用 | 保留文件答案，函数为空 |
| view range 覆盖一个或多个 callable，后续使用其中部分 | 只加入有使用证据的函数 |
| 函数只存在于修复后版本 | 不加入 episode 函数 gold |

任何单文件失败都不能丢弃整条 episode 或 trace。

## 9. 测试策略

实现严格采用 TDD，每个行为先写失败测试。

### 9.1 `FunctionGrounder` 单元测试

- 单行读取位于方法体内时返回方法名；
- 单行读取位于构造器内时返回构造器名；
- 嵌套 callable 选择最小跨度声明；
- 行号只位于类或字段时返回空；
- range 只覆盖一个 callable 时返回该函数；
- range 覆盖多个 callable 时返回全部待确认函数；
- 路径越界、文件不存在和不可解析源码安全降级；
- 同一文件只扫描一次。

### 9.2 supervision 单元测试

- `grep` 的 `file:line` + 后续整文件打开不能直接产生函数 gold；
- 搜索结果直接包含函数声明也不能绕过精确读取和未来使用门禁；
- `view_range` 或 `sed -n` 的文件和行范围可以生成 pending functions；
- `view_range` 只覆盖一个 callable、但没有未来使用时仍只保留文件；
- 后续另一个 `view_range` 可以确认较早范围中的唯一 callable；
- `view_range` 覆盖多个 callable 时，后续搜索其中一个函数只提升该函数；
- 后续分别使用多个范围内函数时允许提升多个函数；
- 函数名只出现在后续 tool output 时不算使用证据；
- 新搜索再次返回同一文件后，后续函数使用不回填旧 episode；
- 无范围的整文件 `cat/view` 不加入所有函数；
- 最终回答中的新增函数被 base-commit grounder 拒绝；
- 未注入 grounder 时保持现有行为。

### 9.3 搜索命令识别测试

- 直接 `find/grep/rg` 仍识别；
- `cd ... && find/grep/rg` 识别；
- `cd ...; rg ...` 识别；
- Bash JSON 包装仍识别；
- `mvn test | grep ERROR` 不识别；
- 普通 `cat/view` 不识别为 query episode。

### 9.4 脚本集成测试

- `_run_cases()` 在 mine 前解析 repo 并注入 grounder；
- 同一 `(repo, commit)` 的多条 case 复用 root 和 grounder；
- resolve 失败时降级且继续写出 query；
- 写出的 `answer.functions` 与 `function_exist` 标注一致。

### 9.5 完整验证

提交前运行：

```text
ruff check .
ruff format --check .
pytest
```

另外重新生成一个小样本 benchmark，比较修改前后：

- query 数量；
- 含函数 gold 的 query 数量和比例；
- AST 接地函数总数；
- 因歧义保持文件级的数量；
- base commit 中不存在的函数数量。

该对比只作为质量报告，不把具体数量写成测试中的固定阈值。

## 10. 影响文件

预计新增：

- `evaluation/function_grounding.py`
- `tests/unit/evaluation/test_function_grounding.py`

预计修改：

- `evaluation/trace_search.py`
- `evaluation/query_mining.py`
- `scripts/mine_trace_queries.py`
- `tests/unit/evaluation/test_trace_search.py`
- `tests/unit/evaluation/test_query_mining.py`
- `tests/unit/test_mine_trace_queries_script.py`

如实现不需要，不新增 schema 或 viewer 改动。

## 11. 验收标准

1. `cd ... && find/grep/rg` 能形成搜索 episode，日志管道 grep 不会；
2. 搜索结果自身的行号、声明和函数名不能直接产生函数 gold；
3. 后续精确读取范围映射出的 callable 只有经过更晚的实际使用事件确认后才能产生函数 gold；
4. 单函数或多函数范围均只提升后续确实使用的函数；未确认、整文件读取和解析失败保持文件级；
5. episode 函数 gold 全部存在于对应 base commit 文件；
6. 无 grounder 的旧调用保持兼容；
7. benchmark JSONL 主 schema、query prompt 和 evaluator 评分逻辑不变；
8. `ruff check .`、`ruff format --check .`、`pytest` 全部通过；
9. 生成一份小样本前后对比，供决定是否进入第二阶段 LLM 语义分片。

## 12. 第二阶段触发条件

本 spec 不实现第二阶段。完成阶段一后，由人工 review 新 benchmark；如果仍出现以下问题，再单独
设计 LLM 语义分片：

- 同一搜索意图被拆成多条重复 query；
- 辅助文件频繁被当成 primary gold；
- 修改后验证搜索仍形成大量无价值 query；
- 函数答案虽然增加，但与 query 的语义目标仍明显错配。

第二阶段必须复用本阶段的 `FunctionGrounder`，LLM 只负责分片和 primary/supporting 事件选择，
不得成为最终函数答案的可信来源。
