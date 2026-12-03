# CodeSense

把一条自然语言查询编译成一段针对代码库的查询脚本，跑出带证据的结果。

```
自然语言 query  ──编译──▶  QL 脚本（Python）  ──执行──▶  带证据的结果
```

关键词搜索答不了「哪段代码在做限流」这类问题——限流的代码可能一个 `rate` 字都没有。
CodeSense 的做法不是把查询翻译成更多关键词，而是**编译成一段脚本**：脚本里的算子
统一是 `Frag -> Frag`，可以读、可以改一行再跑、可以打断点。

---

## 先跑起来

```bash
pip install -e .                           # 装上 codesense 命令
pip install -e ".[dev]"                    # 外加 pytest / ruff

pytest                                     # 492 passed
```

**先 init，再 query。** 索引像 `.git` 一样落在仓库里，之后从任何子目录都能找到：

```bash
cd ~/src/netty
codesense init                             # 建 ./.codesense/，只需源码
codesense query "写缓冲积压时的背压与流量控制"    # 不用再指路径

codesense info                             # 当前作用域下是哪份索引
codesense query "..." --script             # 连生成的脚本一起打印
codesense query "..." --why                # 每条结果下面挂上证据
```

建索引**不需要**编译目标项目、不需要 LSP、不需要模型文件。
查询**没有 API key 也能跑**，自动降级到不用模型的 lexical 路径。

索引范围以现有本地源码为基础，无 `.git` 也能工作。默认排除 vendor、虚拟环境、缓存、
测试和构建产物等目录；Java 的 example 和 Python 测试文件名另有语言规则。
`.gitignore` 的反向规则可以放行默认排除，例如 `!vendor/`；若只需一个模块，可写：

```gitignore
vendor/*
!vendor/infogami/
```

这只打开 infogami 分支；内部 `.venv`、build、tests 仍过滤。路径也可通过
`codesense init ./repo --include vendor/infogami/ --exclude scratch/` 指定。
目录 include 解除目标及通路上实际生效的阻挡，因此 `*`、`vendor/*`、`vendor/**` 都可按目标
放行；目标以下新命中的默认目录规则、独立文件规则和子目录 `.gitignore` 继续生效。
例如 `*`、`!*/`、`!*.py` 已允许目录进入，include 不会额外取消文件白名单。
默认共享目录规则现在适用于所有语言，包括原 Java 规则没有排除的 vendor/环境目录。
索引范围规则对 tracked/untracked 一致，不改变评估的既有分类和评分规则。
已验证的嵌套仓库按自己的规则裁决：父仓库反向规则不覆盖子仓库自身明确排除，用户可用
CLI include 覆盖软约束；子模块身份本身不豁免默认黑名单。仅作为通路的目录不加载内部规则。

默认 `--submodules fetch` 会利用 Git 元信息补齐范围内缺失的子模块到记录的 commit。
只有路径不存在或完全为空才初始化；已有源码、HEAD 和本地修改不覆盖，不运行项目脚本。
离线索引使用 `codesense init ./repo --submodules local`；`ignore` 则排除已知子模块。
元信息缺失时直接索引本地文件，不猜版本。补全失败会输出路径/原因并保留可索引源码，
报告随索引保存，`codesense info` 和后续查询可见必要警告；查询不联网补全。
更改范围规则后需 `codesense init ./repo --force` 重建，旧索引不会自动增加文件。
新建索引的范围策略版本为 `source-scope:2`；旧报告保留原版本，索引存储格式不变。
禁止的传输报告 `transport_denied`，URL/pin 不足报告 `metadata_insufficient`，二者均不占
初始化名额；只有实际启动初始化才计数，重试只计一次。损坏 Git 元数据仍保留现有源码，
诊断结合本地内容判断是否缺失，并保持进度回调和持久报告一致。
评估脚本本轮未增加策略参数；若它触发默认构建，同样会采用 fetch。离线调用方需明确
传入 local 策略或提前准备符合 runner 复用条件的索引，不能假定下载器已补齐子模块。

用 Python API：

```python
from codesense import Project

p = Project.build("~/src/netty", index_dir="~/.codesense/netty")
p = Project.open("~/.codesense/netty")          # 之后重开，秒级
print(p.search("池化缓冲区的分配与回收").explain())
```

想用 LLM 路径（召回率更高）需要一个 key。端点和模型名也走环境变量，
免得每次查询都重打一遍——**命令行 flag 优先于环境变量**：

```bash
export CODESENSE_API_KEY=sk-...
export CODESENSE_BASE_URL=https://api.openai.com/v1     # 默认就是它
export CODESENSE_MODEL=gpt-4o-mini

codesense query "..."                      # 默认走 codegen 路径
```

> ⚠️ key 只从环境变量或**未被跟踪的 `config.yml`** 读，且 `config.yml` 是相对
> **当前目录**找的。在别的仓库里跑 CLI 时，用环境变量。

---

## 阅读顺序

1. **[HANDOFF.md](HANDOFF.md)** —— 接手要知道的事：怎么跑、哪些约定不能破、接着做什么、
   以及已经踩过的坑。**入组第一天读这份。**
2. **[docs/report-pipeline.md](docs/report-pipeline.md)** —— 现在做成了什么、量到了什么数字。
3. **[docs/design/01-motivation.md](docs/design/01-motivation.md)** —— 为什么不是关键词搜索。
   往后 02–10 是完整设计推导。
4. `codesense/ql/frag.py` —— `Frag` 是唯一的类型，所有算子都是 `Frag -> Frag`。
5. `codesense/project.py` —— 主类，各层串起来的地方。

可视化：`docs/artifacts/codesense-internals.html` —— 索引内部构成、ICF 门槛、
Viterbi 格子、查询漏斗、证据链，每个数字都是 netty 上实测的。

---

## CodeGraph baseline

通过 Python 直接调用固定发布版本的 `codegraph query --json`，实验标识为 `codegraph-search`，
不通过 Agent/MCP，首期不评测 explore。与 CodeSense 共用 `evaluation/projects/` 中的
repo/commit 源码缓存；CodeGraph 索引独立放在项目的 `.codegraph/`，准备记录和报告
分别放在 `evaluation/codegraph/.metadata/` 与 `outputs/`。
搜索只计 CLI 启动到退出并完整接收输出的耗时，解析、评分与 viewer 不计入。

入口说明见 [evaluation/codegraph/README.md](evaluation/codegraph/README.md)，
完整约束见 [spec](docs/superpowers/specs/2026-11-01-codegraph-search-baseline-design.md)，
实施步骤见 [plan](docs/superpowers/plans/2026-11-01-codegraph-search-baseline.md)。
修改 `scripts/evaluate_codegraph.py` 顶部参数后直接运行；已验证 CodeGraph 1.6.2 小样本与索引复用。

---

## 分层

```
codesense/
├── source/            源码范围、文件发现及可选 Git 补全（语言无关）
├── lang/              怎么"读"一门语言        ← 扩展点
│   ├── base.py          Language 协议 + Declaration / Invocation / AnnotationUse
│   ├── java/            scanner（tree-sitter）/ annotations / frameworks
│   └── python/          scanner / scopes / decorators / bindings / relations
├── text/              词怎么工作（语言无关）
│   ├── split.py         Splitter：delimiter + Viterbi 复合词切分
│   └── corpus.py        声明 → 训练语料
├── indexing/          怎么"建"产物
│   ├── pipeline.py      编排（只管顺序）
│   ├── postings.py      PostingTable，声明 → (term, field)
│   ├── graph.py         GraphBuilder + TypeTable，contains / calls 边
│   └── grounding.py     词表接地（lexical / vectors / finetune）
├── ql/                查询层，**契约上只用标准库**
│   ├── frag.py          Frag：带证据的代码子图
│   ├── operators/       eval_unit / hop / reach / only / top / degree / intent
│   ├── compile/         查询规划与脚本生成
│   └── script.py        白名单闸门 + 步数预算
├── llm/               模型适配器（llm → ql 单向依赖）
├── index.py           产物"是"什么（存取 + to_context）
├── search.py          四条查询路径
├── project.py         主类
└── cli.py             命令行（只解析参数）

legacy/                重写前的实现（只读归档，不参与构建/lint/测试）
```

依赖方向单向：`indexing` 用 `lang` / `text` / `ql` 的类型，反过来都不认识。
`source` 是中性的源码输入层，可由 text/lang/indexing 使用，不反向依赖这些层。

---

## 加一门语言

写一个 adapter 就够了，不用碰 `codesense/indexing`：

```python
from codesense.lang import LANGUAGES, Declaration

class GoLanguage:
    name = "go"
    file_globs = ("*.go",)
    skip_parts = ("/vendor/",)
    indexed_kinds = frozenset({"function", "struct"})
    container_kinds = frozenset({"struct"})

    def scan(self, source: str) -> list[Declaration]: ...
    def expansions(self): return {}      # 没有框架关系就返回空

LANGUAGES.register(GoLanguage())
```

`tests/unit/lang/test_registry.py` 在测试文件里现场定义一个玩具语言并索引它，
**没动 indexing 一行**。这条测试哪天要改 indexing 才能过，就说明扩展点失效了。

目前内置 **Java 和 Python** adapter，均使用 tree-sitter；现有 init/Project API 默认扫描
仓库中两种语言，不要求安装或 import 目标项目的依赖。

Python 支持模块/嵌套函数、类、方法、模块变量、类属性和 decorator。源码局部损坏时保留
能确认的声明，结果通过 `parse_status="recovered"`、`why` 和 notes 披露不完整性；缺 grammar
属于依赖故障，构建会报错，不发布一个空 Python 索引。`qualified_name` 是文件内限定名，
例如 `Service.run`，`container` 保留 lexical owner。

Python 的 annotation postings 表示 decorator 使用，类型提示进入 signature/引用。
确认绑定后才生成 staticmethod/classmethod/property/abstractmethod 等 modifier；框架派生规则
按目标语言隔离。`function` target 包含模块函数和方法，`method` 不包含模块函数，`variable`
包含模块变量与字段。动态导入、运行时重绑定、完整 MRO、复杂接收者类型推断不在首版范围内。

旧 v3 Java 索引可继续读取；需要重建已有普通索引才能获得新增 Python 能力。评测入口会按
整批 repo/commit 的语言需求及 parser 能力版本判断缓存是否需要重建。离线核验入口为
`scripts/validate_python_adapter.py`；先编辑顶部路径参数，输出必须位于输入快照之外且不能覆盖已有报告。
详见 [设计](docs/superpowers/specs/2026-11-29-python-language-adapter-design.md)和
[实施记录](docs/superpowers/plans/2026-11-29-python-language-adapter.md)。

---

## 四条查询路径

| 路径 | 历史 R@100 | 说明 |
|---|---|---|
| `codegen` | 55–58% | 原始 query、算子 spec 和规模信息直接生成脚本，不提供项目词表；支持控制流 |
| `ultra-codegen` | 未评测 | 先复用 planned 的结构化理解，再把 query 与理解结果交给现有 codegen 生成和执行脚本 |
| `planned` | 50–52% | 模型只做 NLP，统计定结构与顺序。计划可在执行前检视 |
| `lexical` | — | 不用模型。查询自己的词 + 接地表。没有 key 时跑的就是它 |

ultra-codegen 是独立 route，不是 codegen 开关：`project.search(query, route="ultra-codegen")`。
正常为理解、生成两轮模型阶段；理解复用代表词表、Pydantic schema 和有限修复，脚本生成不附原词表。
关键词/关系只作提议；调用方显式 target 优先，否则保留抽取 targets（包括空列表）。
理解失败退回普通 codegen；脚本生成/执行失败最终降级 lexical，保留失败脚本、理解记录与诊断。
原三条路径的默认行为不变，API/CLI 默认仍为 codegen；上表历史数字不是本次 Top20 的评测结果。

两个脚本型 route 共用候选 Top20、静态修复及 lexical 去重补齐；公开 limit 为 0..20。
开启 judge 时复用原 intent 与新增候选判断规则，执行开始后不盲目重试付费脚本。

对照基线：只用查询里的字面词，R@100 是 **0%**。

---

## 产物

索引是一个**目录**而不是单文件，因为三份产物的生命周期不同：

| 文件 | 内容 | 什么时候要重建 |
|---|---|---|
| `meta.json` | 索引了什么、什么时候、用什么建的 | 每次 |
| `index.json` | 符号表 + 倒排 + 边 | 源码变了 |
| `expansion.json` | 词表接地（通用词 → 项目实际写法） | 接地策略变了 |

分开的好处：重跑接地不用改写 58 MB 的符号表，重扫源码不用丢掉花了几分钟算出来的接地表。
`meta.json` **最后写**——它的存在标志目录完整，所以中途崩溃留下的是"加载失败"
而不是"能加载但在骗你"。

netty 实测：**21 秒**，42 221 符号、603 733 posting、120 322 边。

---

## 外部依赖

建索引**不需要**编译目标项目，不需要 LSP，也不需要模型文件——AST 里免费的类型信息
就能把调用边的唯一解析率做到 44%。

可选：

| 用途 | 依赖 |
|---|---|
| LLM 查询路径（codegen / ultra-codegen / planned / intent） | 一个 OpenAI 兼容端点 + key |
| 向量接地（`--strategy vectors`） | `gensim` + 一份 fastText `.bin`（如 `cc.en.300.bin`，7 GB，约 8 GB 内存） |
| 轻量微调（`--strategy finetune`） | 100～300MB 紧凑基础包，默认 2GB 内存预算 |
| 完整初始化（`--finetune-profile full_force`） | 完整 fastText 只在子进程加载，导出后训练紧凑 Word2Vec |
| 危险完整续训（`--finetune-profile warn_full`） | 约 15～25GB 内存，必须显式确认 |

三种微调 profile 都把项目模型保存到 `.codesense/embedding/project.model`。
**查询时只读接地表，不加载 embedding 模型。**

---

## 日常命令

```bash
pytest                          # 全部（跳过 slow）
pytest tests/unit               # 只跑快的
pytest -m slow                  # 需要重依赖或要花钱的
ruff check . --fix
ruff format .
```

提交前这三条要过：`ruff check .`、`ruff format --check .`、`pytest`。
详见 [CONTRIBUTING.md](CONTRIBUTING.md)。

**源码全英文，文档全中文**——这是刻意的。

---

## 已知问题

- **`652a37f` 里有明文 API key，且已在远端**。历史没重写，需要去控制台吊销重发。
- `tests/fixtures/ql/mini_index.json` 早于注解/修饰符抽取，导致 gap1 / gap3
  两条缺口测试对着旧产物断言——实际上这两项**已经进索引了**（netty 上
  34 228 条 annotation posting、54 546 条 modifier posting）。
- **`lexical` 路径只能处理与代码库同语言的查询。** 它匹配的是查询自己的词，
  中文查询在英文代码库词表里一个词都命中不了（会明确报 `no word in the query
  appears in this project's vocabulary`）。跨语言那一跳必须走 LLM 路径。
- benchmark 里 netty-backpressure 六条路径、三次采样全 0%。
- 接地的 subseq 规则噪音多过信号。netty 实测：`recycling → ring`
  （`ring` 是 io_uring 的 BufferRing），把无关的类拖进前 6。
- **给模型词表是必要条件，不是充分条件。** 查「零拷贝的文件传输」时，`region`
  （df=224，排名 358）就在送给模型的 1200 词里，模型仍然选了 `transfer`，
  于是前 5 条全是 HTTP 的 `setContentTransferEncoding`——它不知道 netty
  把零拷贝写成 `FileRegion`。

完整清单见 [HANDOFF.md](HANDOFF.md#5-接着做什么)。
