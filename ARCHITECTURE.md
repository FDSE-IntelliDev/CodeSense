# 架构约定

> 这份文档解释 CodeSense **为什么这样分层**，以及每条规则拦住了哪种常见写法。
> 通用写法规范见组内 [DEV-COOKBOOK](https://github.com/FDSE-IntelliDev/DEV-COOKBOOK)，
> 这里只写与本项目结构相关的部分。
>
> 想知道「做成了什么、量到了什么」看 [docs/report-pipeline.md](docs/report-pipeline.md)；
> 想接手看 [HANDOFF.md](HANDOFF.md)。

---

## 一张图

```
                 目标代码库
                     │
   ┌─────────────────┴─────────────────┐
   │  lang/       按语言解析成 Declaration        ← 扩展点
   │  text/       标识符切分（delimiter + Viterbi）
   │  indexing/   postings / graph / grounding
   └─────────────────┬─────────────────┘
                     ↓
         <index>/  meta.json · index.json · expansion.json
                     │
   ┌─────────────────┴─────────────────┐
   │  自然语言 query                             │
   │        ↓  llm/     读懂查询（可选）         │
   │        ↓  ql/compile   规划 + 生成脚本      │
   │        ↓  ql/script    白名单闸门 + 步数预算 │
   │        ↓  ql/operators 执行：Frag -> Frag   │
   └─────────────────┬─────────────────┘
                     ↓
              带证据的结果
```

两段的分界是**索引产物**。离线那段可以重跑而不影响已有查询，在线那段除了产物什么都不需要。

---

## 各层职责

| 层 | 能做 | 不能做 |
|---|---|---|
| `lang/` | 解析源码，产出 frozen 声明、作用域、绑定与关系事实 | 不接触倒排表、图存储和查询执行 |
| `source/` | 本地文件范围、忽略规则、源码清单及按策略补全 Git 子模块 | 不解析源码，不构图或检索，不依赖 evaluation |
| `text/` | 切标识符、建语料。**语言无关** | 不认识任何具体语言 |
| `indexing/` | 建符号表 / 倒排 / 边 / 接地表 | 不查询；不认识 LLM |
| `ql/` | 执行查询算子、编译脚本 | **只用标准库**；不认识 indexing、llm |
| `llm/` | 调模型：读懂查询、生成脚本、意图判定 | 不定结构、不定顺序（那是统计的事） |
| `index.py` | 产物的存取与 `to_context()` | 不建产物 |
| `search.py` / `project.py` | 编排 | 不含算子逻辑 |

依赖方向单向：`indexing → lang / text / ql`，`llm → ql`。反过来一律不行。
`source` 是中性的输入层：text/lang/indexing 可使用它，source 不反向导入这些层或 ql。

---

## 模型与统计的分工

这条是整个系统最容易做错的地方，两个极端都试过：

| 做法 | R@100 |
|---|---|
| 让模型决定一切（分几个单元、什么顺序、偏好什么种类） | 21% |
| 完全不让模型碰结构 | 47%，但图信息完全用不上 |
| **模型提议，统计校验，统计参数化** | 50–58% |

所以现在是三段而不是二选一：

- 模型做**阅读理解**：挑词、打分、按语义分组、指出有没有「A 调用 B」这层意思、写判定标准
- 统计做**校验**：分组要过凝聚度检查，关系要过边密度检查（编造的关系 lift 只有 0–0.03x，
  真实的有 1.32–4.75x）
- 统计做**优化**：种类偏好、执行顺序压根不问模型

`codegen` 路径是这条原则的另一种实现：把**带 df 的词表**也给模型，让它自己排顺序——
它于是拥有和规划器一样的依据。

---

## 几条硬约定

这些都有测试机械强制，不是口头约定。

### 1. `codesense/ql/` 只用标准库，且不导入任何其它 codesense 子包

强制：`tests/contract/test_ql_isolation.py`

破坏它的写法看起来都很无害（「从 indexing 借个函数」）。但那一层是纯逻辑，
一旦引入第三方依赖，「能不能跑测试」就和「装没装齐环境」绑死了。
需要旧实现的某个能力时，正确做法是**照着设计文档重新实现**，
或把它明确提升为共享基础设施（那就要先从白名单放行并说明理由）。

### 2. import 不产生任何副作用

强制：同上。

不该读盘、不该读配置、不该连网。破坏它的写法看起来完全无害——模块级常量里塞一个
`load_config()`、默认参数写成 `def f(m=BASE_MODEL)`——但后果是没有配置文件就连
import 都失败，于是不需要配置的纯逻辑也跟着没法测。

### 3. 参数走流水线，密钥走环境

阈值、路径、模型名、超参全部是**流水线参数**：命令行 → 构造函数注入，不落配置文件。
配置文件会变成第二处事实来源，「到底生效的是哪个值」就说不清了。

只有 API key 例外：它不能当命令行参数（会进 shell 历史和进程列表），
所以从 `CODESENSE_API_KEY` 读，回落到未被跟踪的 `config.yml`。
`LlmConfig.__repr__` 永远不打印它——它会出现在日志、异常栈、`pytest -v` 里，
而那正是最容易被复制粘贴出去的地方。

> ⚠️ 历史遗留：`652a37f` 里明文写着 dashscope 的 key，**已经在远端**。
> 代码里清掉了，但那个 key 必须去控制台吊销重发。

### 4. 加一门语言不需要改 `indexing`

强制：`tests/unit/lang/test_registry.py` 在测试文件里现场定义一个玩具语言并索引它。

这条测试哪天要改 `codesense/indexing` 才能过，就说明扩展点失效了。

### 5. 生成的脚本必须与 `Plan` 等价

强制：`tests/unit/ql/compile/test_emit.py` 真跑一遍生成的脚本，断言和执行 `Plan` 结果相同。

一旦分叉，脚本就成了一份看着像那么回事的假文档——比没有更糟，因为人会照着它推断系统行为。
写这条测试之前踩过两次：`only(kind=...)` 被渲染成硬过滤而计划里是偏好加权，
`Cohere` 在脚本里当场重排而计划里只标记邻域。两次都是脚本比计划筛得更狠。

### 6. 数据用 dataclass，不要用 dict 传

跨模块流动的数据结构写成 `frozen=True` 的 dataclass。
拼错 key 的 dict 不会报错，只会返回 `None`，然后在很远的地方炸。
要「改」一个不可变对象，用 `dataclasses.replace(obj, field=新值)` 造新的。

### 7. 不可靠的信号加权，可靠的信号才过滤

反复吃过亏的一条：

- 模型给的**种类**不可靠——问「实体字段上的校验约束」，它给的 kinds 里偏偏没有 `field`，
  硬过滤会把答案全删光。所以 `kind` 是**偏好不是过滤**。
- **图约束**说的是两个单元之间的关系，不是对候选集的过滤。硬过滤会杀掉只命中一侧的答案，
  而那恰恰是最常见的情形。所以是**加成**。
- 查询单元之间**取并集不取交集**。「同时含有 performance 和 disk 关键词的元素」几乎不存在；
  实测 netty 零拷贝查询里 gold 全在一个单元内，交完一个不剩。

---

## 什么时候该拆文件

| 信号 | 处理 |
|---|---|
| 一个类超过 200 行 | 大概率承担了多个职责，拆 |
| 一个函数超过 50 行 | 提取子函数 |
| 一个文件超过 500 行 | 按职责拆成子模块 |
| 改一个功能要同时改三个文件 | 抽象错了，重新划分边界 |

按这把尺子，当前有一个超标：

| 文件 | 行数 |
|---|---|
| `codesense/indexing/grounding.py` | 535 |

它同时装着三件事——lexical 规则、向量空间的加载与微调、两者的合并——
按职责拆成 `rules.py` / `vectors.py` / `merge.py` 是下一步该做的。

---

## 核心与脚手架的边界

`codesense/` 是研究要做的那件事本身。围着它转的东西各自一个顶层目录，
**刻意不随核心发布**：

| 目录 | 内容 |
|---|---|
| `evaluation/` | benchmark、gold 与评测脚手架；外部 baseline 适配也放在这里 |
| `experiments/` | 每个实验一个目录：配置 + 记录 |
| `scripts/` | 入口脚本，**只做参数解析和调用** |
| `data/` | 查询集、标注、prompt（大文件不进版本库） |
| `legacy/` | 重写前的实现，只读归档，不参与构建 / lint / 测试 |

`pyproject.toml` 里 `include = ["codesense*"]`——其余都不打包。

CodeGraph search baseline 的入口说明在 `evaluation/codegraph/README.md`，调试脚本为
`scripts/evaluate_codegraph.py`。
Claude Code baseline 则独立位于 `evaluation/claude/`，入口 `scripts/evaluate_claude.py`
使用顶部手动参数，经 main() 注入构造函数。它使用独立 `evaluation/claude/projects/` tracked 源码快照，
不会读取或写入 CodeSense/CodeGraph 索引；原始输出、manifest 和临时配置均在快照之外。
每条 query 新进程、禁用自动记忆并限制文件工具到当前快照，公共评分与报告仍在 evaluation 层。
其 Python 适配和运行产物属于 evaluation，与 CodeSense 共用 evaluation/projects/ 中
按 repo/commit 缓存的 checkout；CodeGraph 索引在项目 .codegraph/，CodeSense 索引在
projects/.indexes/，两者独立。CodeGraph 准备记录和输出保留在 evaluation/codegraph/。公共 retrieval_metrics/retrieval_report 由 evaluation 内两套 runner 共享，不能让 codesense
反向依赖外部 baseline。完整约束见
[spec](docs/superpowers/specs/2026-11-01-codegraph-search-baseline-design.md)。
用户明确要求 CodeGraph 和 Claude 调试入口参考 scripts/evaluation.py 使用顶部手动参数；这是这些
评测入口的局部例外。main() 仍将参数注入构造函数，evaluation 业务模块不读取脚本全局值，
核心 CLI 的参数规则保持原样。

---

## 待办

见 [HANDOFF.md](HANDOFF.md#5-接着做什么)。摘要：

1. 重建 `tests/fixtures/ql/mini_index.json`——它早于注解/修饰符抽取，
   导致两条缺口测试对着旧产物断言
2. 查清 netty-backpressure 为什么六条路径全 0%
3. 收紧接地的 subseq 规则（噪音多过信号）
4. gap2（字段读写边）要新写；gap4（数据流边）是唯一需要**新建分析能力**的一项
