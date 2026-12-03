# CodeSense 源码发现与索引范围策略

日期：2026-12-02。状态：已按确认范围实施，测试和已知基线问题见实施计划末尾记录。

本稿替代此前“三条评测链路统一下载子模块”的提案。已确认：评估端下载保持原样，
特殊源码结构的发现、按策略补齐和诊断属于 CodeSense 工具的核心索引能力。
预算默认值及具体接口由实施计划细化；不提交或推送。

实施仅覆盖“本轮代码修改范围”；标注为后续扩展的完整性状态机、hash/自动缓存与 generation
发布没有实施。现有解析、图构建和检索算法保留，只接入新的输入清单及范围诊断。

## 目标与方案

输入是用户的本地目录，可能是普通 clone、递归 clone、脏工作树或解压源码。
工具需要说明：哪些源码进入索引、哪些按规则排除、哪些应该进入但不可用。

本轮对齐后的主线是：对已有本地源码，按有效范围规则做项目级完整索引。Git 不是
索引前提，也不是唯一文件清单来源；相关元信息存在时才利用它调整范围或补全源码。
用户已确认保留现有默认索引黑名单，但允许 `.gitignore` 中 `!vendor/` 等有效反向规则
覆盖对应的默认排除。不能将 vendor 永久硬编码为不可索引，也不能默认无条件扫描 vendor。
未来 agent 可通过类似 `codesense index --path path/to/project` 的入口发起索引；该命令为
拟议接口，当前实际入口仍是 init。CLI 和 Python API 必须走同一核心流程。

| 方案 | 判断 |
| --- | --- |
| 评估下载器补齐，工具只扫描目录 | 无法覆盖普通用户本地代码。按用户要求排除。 |
| 工具发现缺失，一律要求手动修复 | 可作为离线模式，但不能提供自动补齐能力。 |
| 工具统一发现、过滤、按策略补齐、索引并报告 | 推荐，CLI、Python API 和评估均调用核心能力。 |

采用 CodeGraph 的分层思路：不通过 import 或 LLM 猜测业务依赖；子模块身份不自动
豁免路径过滤。补齐只针对纳入范围的缺失子模块，不运行包安装、构建或项目初始化脚本。
本次不改 CodeGraph 原生行为、Claude 快照或评估下载逻辑。

## 已核实的现状与改动落点

- `codesense/project.py::Project.build` 是编排入口；commit 参数目前只是元数据。
- `codesense/indexing/pipeline.py::build_index` 按语言扫描和解析。
- `codesense/text/corpus.py::source_files` 逐语言 rglob，再应用 skip_parts/accepts_path。
  `codesense/lang/paths.py` 的 Python 规则按目录名过滤 vendor，不识别子模块。
- `codesense/index.py::IndexMeta` 尚无源码覆盖报告；`Project.open` 当前直接加载。
- CLI init 遇到已有 meta.json 要求 --force；`SearchResult.notes` 已有搜索诊断展示入口。

拟新增核心 SourcePolicy / SourceInventory / SourceReport，位于独立 codesense/source/ 下，
供 text 与 indexing 共同使用，避免 text 反向依赖 indexing。
Project.build 编排，pipeline 消费已决策的文件清单，Index 保存报告，Project.search 传播
覆盖诊断。codesense/ql 保持纯执行层，不读 Git 或调用网络，核心不能依赖 evaluation。

## 本轮代码修改范围：已确认

用户进一步明确“索引能力不变，只改变索引范围”。因此本轮是为既有索引器提供正确的
输入文件集合，复用原来的解析、符号抽取、关系推导、词项构建与检索。本节收敛此前较广的
方案，下面其他章节的缓存/发布等扩展如与本节不一致，以本节范围为准。

| 功能 | 代码落点 | 本轮改动 |
| --- | --- | --- |
| 源码发现与范围决策 | 新增 source 包 | 统一目录遍历、默认黑名单、ignore/反向规则及路径边界；返回稳定去重的选中文件清单和范围诊断。 |
| 既有路径过滤接入 | text/corpus.py、语言 adapter 的路径策略接口 | 让 !vendor/ 等放行真正生效，避免旧 accepts_path/skip_parts 二次拒绝；只调整文件资格/过滤接口，不改 scan/scan_file 或关系语义。 |
| 既有索引流程接线 | indexing/pipeline.py | 消费统一文件清单并按语言分发，后续解析和图/词项构建算法沿用。 |
| 按线索补全缺失源码 | 新增核心 Git/submodule helper | 仅对选中、源码缺失且有足够信息的子模块按策略获取；已有文件照常进入范围判定，不 reset，不根据 import 判断依赖。 |
| 策略与信息输出 | project.py、cli.py | CLI 参数构造策略并注入；输出排除/补全失败原因，搜索通过既有 notes 展示必要警告，不改检索算法。 |
| 最小范围记录与验证 | 现有 index payload、相关 tests | 保存范围策略版本、有效规则摘要和补全诊断，优先使用既有 payload 的扩展字段，不为此改变 IndexMeta/存储格式。验证范围和既有索引行为。 |

需要特别保护的共享逻辑：lang/paths.py 中 accepts_python_path 被评估数据准备调用，
is_test_source 被评分调用；不直接修改这些函数的既有默认含义以迁就新范围规则。索引侧
通过新的可覆盖路径策略或兼容接口接入，防止这次放行 vendor 顺便改变评估口径。

本轮不包含：新语言/新语法支持、符号抽取和关系推导改造、分词/ICF/词向量训练算法改造、
QL/检索路由/排序/评分改造、评估下载器和其他 baseline 修改、全量内容 hash/自动缓存重建、
generation 发布机制和磁盘格式迁移、独立完整性状态机和严格发布模式。此前相关章节作为
后续扩展设想，不是本次实施清单。基础失败/排除诊断仍必须完成。

CLI 本轮优先扩展现有 init 入口；index --path 是未来 agent 使用形式的示例，不要求本次
另造一套入口。既有索引不会自动包含新放行的文件，策略切换后需显式重新构建；不回填旧索引
元信息来伪装范围已经更新。零支持文件、解析错误等延续既有语义，不在此次重新定义。

验收重点：默认黑名单不丢失，!vendor/ 可覆盖，内部其他过滤保持生效，无 Git 正常扫描，
Git 跟踪状态不改变范围，子模块按范围补全且失败可见，已有源码不覆盖；在同一输入文件集合
上既有解析/关系/检索测试继续通过。范围扩大引起符号数量、图规模和统计值变化属于输入变化，
不意味着本次修改这些计算算法。

## 总流程图

```mermaid
flowchart TD
    A[指定已有源码的本地目录] --> B[加载共享黑名单及可用的本地和祖先规则]
    B --> C[按项目范围及语言规则遍历现有源码 收集可用元信息]
    C --> D[形成现有源码清单 不依赖 Git 跟踪状态]
    D --> E{元信息是否明确指出待补全源码?}
    E -->|否| K[汇总选中的现有及新增源码]
    E -->|是| F{该路径是否在索引范围内?}
    F -->|否| G[记录策略排除 不补全]
    F -->|是| H{信息充分且补全策略允许?}
    H -->|否| I[记录未补全原因及已知缺口]
    H -->|是| J[按明确版本尝试补全]
    J -->|成功| C
    J -->|失败| I
    G --> K
    I --> K
    K --> L[按支持语言分发 解析并构建项目级索引]
    L --> M[汇总索引范围 解析状态及补全诊断]
    M --> P[按现有流程保存索引和范围诊断]
    P --> Q[向 agent 返回结果 搜索携带相关缺口提示]
```

该图是逻辑流程：补全后仅扫描新增源码根，不重新扫描全部项目。现有源码清单始终保留，
补全失败不能丢弃或阻塞其他可索引内容。所有分支收敛后统一发布，不逐 query 准备源码。
元信息的发现不意味着必须联网；已有源码不需要先通过 Git 版本校验才获准进入清单。
新下载内容仍执行相同的路径和语言规则，缺失模块在获取前不能判断内部支持语言。

## 路径过滤：借鉴 CodeGraph，明确覆盖规则

以下为建议的优先级，由高到低；规则作用于规范化的项目相对路径。

| 优先级 | 规则 | 行为 |
| --- | --- | --- |
| 1 | 硬边界 | Git 元数据、工具索引产物、越界路径及越界链接永远排除。 |
| 2 | 显式 exclude | 排除路径及后代，包括已跟踪文件和子模块；优先于 include。 |
| 3 | 显式 include | 放行明确匹配的目标及到达它的通路；不把目录放行传播为整个子树免检。 |
| 4 | 项目级共享默认规则及路径覆盖 | vendor、环境/缓存/产物等先统一判断，Git 反向规则可解除对应排除；任何单语言不能绕过。 |
| 5 | 语言专属软规则 | 如 Java example、Python 测试文件名；在项目级范围内进一步筛选，可被针对该目标的规则覆盖。 |
| 6 | 语言资格 | 仅解析注册 adapter 支持的文件；其余记录 unsupported_language。 |

include 是追加纳入，不是整个项目切换白名单。目录 include vendor/infogami/ 只解除该目标
及必要祖先的软过滤，内部 tests/.venv/build 仍重新匹配；另行明确 include tests/ 才放行测试。
glob include 仅对实际匹配目标生效，不因命中祖先就让所有后代免检。参数 CLI → 构造函数注入，
不新建项目配置文件。原有 adapter 的 accepts_path
混合了语言能力与路径策略，实施时需要拆分/桥接，避免放行后又被旧规则二次排除；
第三方 adapter 的兼容与策略版本必须明确。

与 CodeGraph 的关键差异是：我们建议 include 能覆盖包括 vendor 在内的软过滤，避免
用户写了 include 却仍无法纳入源码；CodeGraph 1.6.2 的 include 不能突破默认目录忽略。
该覆盖能力保留，但按上述目标粒度执行。

共享黑名单由核心范围模块单处维护，适用于所有语言以及未下载模块的范围判断：

```text
vendor _vendor vendored node_modules .venv venv __pycache__
.tox .nox .pytest_cache .mypy_cache .ruff_cache .eggs site-packages
build dist target generated test tests
```

这是对现有分散规则的项目级统一，node_modules 为明确新增项；Java 原先未排除的 vendor/
环境目录会改变默认范围，属于本次范围调整。Java 的 example 不提升为全局规则，Python
测试文件名仍是语言专属规则。共享分类函数保持旧含义，统一的是索引侧规则。

规则匹配与遍历细节：

- 默认目录过滤对 tracked 文件也有效，不能因 tracked 就自动纳入 vendor。
- 文件系统是发现事实来源，tracked 和 untracked 都可纳入；不以 git ls-files 结果替代全局
  遍历。对于索引，默认黑名单和项目路径规则统一作用于本地候选文件，不因是否 git add
  而改变范围。这复用 .gitignore 的模式/反向匹配，不照搬 Git 的 tracked 文件豁免语义。
- 即使没有 .git 或只有空的 git init，也读取项目内现有 .gitignore；它本身就是可用的
  路径规则，不以 Git 仓库完整为前提。根规则与嵌套规则按作用域合并，后匹配规则覆盖
  对应的先前软规则。Git 存在时可额外读取 info/exclude 和适用的全局 ignore，并在报告
  中记录有效规则来源，避免环境差异无从追踪。软规则由低到高为默认黑名单、全局 ignore、
  info/exclude、从 Git worktree 根到所选根的祖先 .gitignore、更近目录的 .gitignore；同一文件内按行序匹配。不存在的
  信息层直接跳过，显式 include/exclude 和硬边界仍按上表执行。
- 只有默认黑名单排除父目录时，已读规则中的后代反向目标可建立定向通路：例如 vendor/*
  加 !vendor/infogami/ 只允许经过 vendor 找到 infogami；其余兄弟不纳入。目录决策须区分
  收录、仅下钻、拒绝。若 .gitignore 显式 vendor/ 且未撤销，则后代反向规则不能穿透；
  仍需先按 Git 语义重新放行父目录。两种来源不能扁平合并为同一个不可解释的 ignore 结果。
- 默认目录规则可被有效 !vendor/ 覆盖，但
  !vendor/ 只解除 vendor 这一层排除，不解除其内部 .venv、build、tests 等其他适用规则。
  默认目录过滤在每一级重新判定；不能把父目录的放行结果缓存为整个子树免检。
  反向规则放行后仍须经过语言资格判断，不能使未支持的语言获得解析能力。
- 子模块与已初始化嵌套 Git 仓库都先经过范围判定。被忽略的嵌套仓库可由有效反向规则或 include 放行，
  不另设含义相近的 includeIgnored 参数。普通嵌套仓库只使用本地内容，不自动 clone。
- 未初始化模块也能依据 gitlink 路径先判定范围；不能因 vendor 目录被剪枝而遗漏“被排除的
  子模块”诊断。规则判定后可以安全剪枝，避免为了记录过滤再遍历全部忽略目录。
- 未下载模块使用项目级规则判断是否纳入，不能把“Java 未排除 vendor”作为下载许可。
  仅下钻的祖先目录本身也不作为补全对象。
- 元信息和已有规则在决定剪枝前读取；不能先按 vendor 硬编码跳过，再去找 !vendor/。
  若父目录不能进入，不能依赖该目录内部未读取的 .gitignore 来自我放行。
- Git 子目录调用继承 worktree 到所选根 parent 的祖先规则；保留每条规则原始基准坐标，
  `/` 锚定规则和 info/exclude 仍相对其所属 worktree，不能误锚到所选子目录。只读祖先元信息
  不授权遍历或下载兄弟源码；无 Git 时也不向任意父目录搜寻规则。

规则决策示例：

| 本地信息 | 索引结果 |
| --- | --- |
| vendor 已存在，无放行规则 | 默认黑名单生效，不进入索引。 |
| 根 .gitignore 有 !vendor/ | 进入 vendor 遍历，索引其中满足其他规则的受支持源码。 |
| vendor/* + !vendor/infogami/，父目录仅被默认规则排除 | 定向进入 infogami；其余 vendor 分支继续排除。 |
| 显式 vendor/ + !vendor/infogami/，未放行父目录 | 仍排除，不能穿透显式忽略的父目录。 |
| --include vendor/infogami/ | 纳入该模块，但其内部 tests/.venv/build 继续过滤。 |
| vendor/infogami 是子模块，但没有放行 | 子模块身份不自动越过 vendor 黑名单。 |
| !vendor/ 且 vendor 内另有 build/.venv | 内部产物、环境继续由各自规则排除。 |
| 无 Git，但存在 .gitignore 的 !vendor/ | 同样放行，不要求先 git init。 |
| !vendor/ 放行后又命中 exclude | 显式 exclude 获胜。 |

## 子模块身份、准备与本地代码保护

Git index 的 stage-0 gitlink（mode 160000）提供路径和期望 commit，工作树 .gitmodules
提供路径及 URL。记录 staged/unstaged 元数据变化；冲突 stage 或映射缺失不猜测版本。
相对 URL 按 Git 父仓库 remote 语义解析，缺少解析依据时报告 metadata_error。
当前分支无 tracking remote 或 HEAD detached 时回退 origin；无 remote 不猜本地上游。
同时支持 URL 和 SCP 写法，不能直接用 urllib.urljoin 拼接 Git 相对路径；解析后的实际 URL
及本地 override 都需校验，并在 Git 传输层限制协议，避免配置改写绕过检查。
元数据字段缺失首先作为补全诊断；只有导致明确待纳入源码无法获取时才形成覆盖缺口。
已有本地源码不会因缺少 URL/pin 被剔除，已排除模块也不因 URL 不可解析而拖累完整性。

| 状态 | 默认行为 |
| --- | --- |
| 路径被过滤 | excluded_by_rule；既不下载，也不扫描已初始化内容。 |
| 路径内已有源码，不论初始化状态 | 按统一规则索引现有文件；可读取时附加 HEAD/脏状态，不以此作为索引前置条件。 |
| 选中、源码缺失且可安全初始化，fetch 模式 | 下载记录的固定 commit；成功后递归发现。 |
| 选中且源码缺失，local 模式 | 零网络，记录 missing_local，整体覆盖 partial。 |
| 残缺初始化、非空冲突或不可写 | 不覆盖用户内容；索引其中已有可读源码，记录补全受阻及确知的缺口。 |
| 下载失败 | 记录模块路径、阶段和错误，继续处理其他可用源码。 |

建议 submodules=fetch 为默认；local 用于离线，ignore 显式排除全部子模块。
测试使用受控本地 fixture 或 local，不能意外联网。评估 runner 本轮不新增参数；若它调用
核心默认构建仍会采用 fetch，离线调用方必须显式选 local 或先准备满足其复用条件的索引，
不能宣称评估脚本已经支持该开关。
已有模块实际 HEAD 不等于父 gitlink，不意味着本地代码不可用；本工具面向开发工作树，
应索引本地实际内容。tracked 文件的本地删除也是工作树状态，不作为待恢复文件。

仅对确认源码缺失、选中且可安全初始化的路径执行固定版本初始化，语义类似
`git submodule update --init --checkout -- <path>`，然后自行递归；不用 --remote、force 或
对整个项目直接 --recursive，避免切换已有模块。初始化会写入子模块目录和必要 Git 配置，
这是 fetch 模式明确允许的索引准备行为。
这里“源码缺失”严格限于路径不存在或目录完全为空；只含残缺 .git/隐藏文件也属于非空，
不自动初始化。实际写入前在锁内重验；已有可读文件按范围索引，补全受阻另行诊断。

准备要求：

- 写入前校验模块路径、父路径链接与项目边界；用户索引仓库子目录时，不处理兄弟目录。
- 禁用目标项目 hooks、自定义 update 命令和执行型 ext 协议，subprocess 参数列表执行，
  不拼接 shell。保留正常用户认证能力，URL/错误输出脱敏，不下载其他包依赖。
- 注入总准备预算、单模块超时、深度和数量上限；初版串行、项目级锁，取消传播到 Git
  子进程。临时失败至多重试一次且共享总预算。超限也计覆盖缺口。
- 同一构建对同一模块失败去重；下次显式构建可重试。open/search 不自动联网。

无 Git 的目录正常扫描，成功时也可 coverage=complete，不能因为没有版本控制信息就
标记 unknown。只有 .gitmodules、无可验证 gitlink 时，不猜测 pin、不自动下载，记录
补全线索信息不足；本地文件照常索引。仅当元信息明确声明了范围内缺失源码时报告该具体
缺口；元信息缺少某些字段本身不否定已完成的本地扫描。已在本地的模块无需可验证 pin。
Git 元数据读取可越过源码根边界以识别所属仓库，其内容绝不成为索引文件。

## 覆盖、诊断和搜索输出（完整性状态机为后续扩展）

构建状态和覆盖分开：

| 字段 | 值及含义 |
| --- | --- |
| build_status | published / failed，是否发布本次索引。 |
| coverage | complete：本地选定范围已扫描解析，且无明确待纳入缺口；partial：存在具体遗漏或处理失败；unknown：旧索引缺乏本次扫描证据。 |
| freshness | current / stale / unchecked，相对于最近一次本地校验，不表示持续监视。 |

partial 的来源包括选中模块缺失、准备失败、读取失败或整文件解析失败。AST 恢复与现有
parse_status 另行报告，不能混称下载缺口。排除目录与不支持语言不算失败；complete
不等于全仓库所有语言均被索引。已知缺口存在时 coverage 优先为 partial。
全局索引指统一覆盖所选范围的现有源码，不是证明任意代码包都拥有完整开发依赖。
无 Git、没有子模块线索、未做任何下载均是正常路径，不构成缺口或构建失败。

默认 best effort 发布 partial，并显著警告；require_complete 拒绝 partial/unknown，
返回本次失败报告并保留旧索引。可支持文件为零时发布明确的 empty 索引，不能伪装错误。

持久化 source-report.json，与索引 generation 绑定：记录规则、模块路径、脱敏 URL、
expected/actual commit、dirty、decision、状态、索引/排除计数、失败阶段、reason_code、
退出码、脱敏 stderr、重试与修复建议。单文件排除只计数和保留样例，避免报告失控。
耗时区分 discover/prepare/parse/persist，不混入每个 query 的搜索耗时。

构建 stderr、Python 回调和计划新增的 JSON 输出消费同一报告。info 可展示全部模块，
计划新增 --json。每次 Project.search 向 notes 及结构化 source_coverage 投影简要状态，
包含空结果与 --script，避免 agent 错把“有缺口且无命中”当成“代码不存在”。
不因覆盖状态改变路由或评分。索引记录缺口后，即使源码后来补齐，旧索引也不能去掉该警告。

示例 agent 可见诊断：

```text
index coverage: partial
vendor/infogami: included, fetch_failed (network_unreachable)
expected commit: c50a56933bbf0aec7a746a0cac2aefedb669cca4
该模块未纳入本次索引，相关搜索可能漏检；修复网络后重新构建。
```

建议退出码：0=已发布，包括带显著警告的 partial；1=构建或严格模式失败；2=参数错误。
自动化应读取 coverage；严格失败时即使不发布，也返回/写出本次报告。

## 身份、缓存和性能（自动缓存与发布机制为后续扩展）

源码身份不能只看主仓库 commit：包含实际输入文件的相对路径与内容摘要、主仓库实际
HEAD、递归模块 expected/actual commit 和可用状态、有效过滤规则、语言/parser 和策略版本。
摘要计算复用解析所读字节；枚举一次，按语言分发，稳定排序，模块边界去重，不重复全树 rglob。
所有根合并同一项目图和词项统计，保留完整相对前缀，不为每个模块建独立检索库；跨模块关系
仍受 adapter 现有语义限制，初版不增加来源权重或增量图更新。

构建结束核验源码/Git 状态，检测并发修改最多重试一次，仍不稳定则报告 source_changed，
不发布。不承诺对任意正在写入的目录提供原子源码快照。

Project.open 只读加载，freshness=unchecked；建议新增 check_sources() 做本地校验，
不下载。严格复用判断比较内容摘要，O(源码总字节数)；stat/Git 只能作轻量提示。搜索不逐次
全盘 hash。CLI init 保留显式重建约定，但已有索引提示要包含覆盖摘要和重建建议。
若评估层继续仅按 commit 复用旧索引，会绕过该能力；后续应调用核心校验或显式重建，
这属于索引 API 接入，评估下载逻辑仍保持不变。

新索引与报告按 generation 暂存，通过单个活动指针发布，防止逐文件替换错配或损坏旧索引。
旧 v3 索引可读，缺失覆盖证据时为 unknown；不得只补 metadata 就声称旧索引已覆盖子模块。
目录布局与 API 兼容迁移由实施方案确定。

## OpenLibrary 的预期行为

| 情况 | vendor/infogami 的结果 |
| --- | --- |
| 默认规则，无放行 | excluded_by_rule(vendor)，无需下载；报告该模块不在范围。 |
| !vendor/ 或显式 include 放行，未初始化 | fetch 固定 pin；成功后索引支持的源码。 |
| 已放行，但网络失败 | fetch_failed，整体 partial；搜索提示可能漏检。 |
| 已放行，源码本地有修改 | 使用实际源码，不重置，记录 dirty。 |
| 放行后又命中显式 exclude | exclude 获胜，不下载、不索引。 |

vendor/js/wmd 若放行并成功下载，但只有当前不支持的 JS，则报告 unsupported_language，
不是下载失败。这两种来源应让 agent 和审核者清楚区分。

## 实施验收要点

普通目录、仅 git init、完整 clone 对同一源码及规则应产生一致范围；验证无 Git 也读取
.gitignore，!vendor/ 真正放行且内部其他过滤继续生效，tracked/untracked 不改变范围。
本地 Git fixture 验证：两级子模块、相对 URL、固定 pin、vendor/ignore/negation/include/
exclude 优先级、已初始化零 fetch、本地修改不覆盖、冲突路径/链接边界、失败重试、离线、
只读、超限、取消、严格失败保留旧索引。另验证普通目录、嵌套仓库、第三方语言 adapter、
重复枚举、整文件解析失败与 AST 恢复区别、旧索引覆盖 unknown、模块补齐后旧索引 stale、
搜索所有输出路径的缺口提示、源码并发修改和发布中断。

实施后按仓库要求运行 ruff check、ruff format --check、pytest。本设计阶段只改本文档，
不重跑评估、不依赖真实网络成功。预算初始数值、源码模块拆分及迁移细节留给实施方案；
默认值只在 SourcePolicy 一处维护，CLI 注入覆盖，不硬编码机器路径或代理端口。

参考：[Git 子模块模型](https://git-scm.com/docs/gitsubmodules)、
[submodule update](https://git-scm.com/docs/git-submodule)、
[.gitmodules](https://git-scm.com/docs/gitmodules)、
[CodeGraph 1.6.2 扫描器](https://github.com/colbymchenry/codegraph/blob/6560052a6f856855d3f71eee838fd66ccfa4285d/src/extraction/index.ts)。

审阅记录：此前 builder check 未指出本次审核发现的多语言共享范围冲突。本轮已对照实际
代码和快照修订共享黑名单、局部反向通路、include 粒度、祖先规则与补全边界；处理理由及
具体验证记录见实施计划的“2026-12-02 审核意见处理记录”。修改边界不变，产品代码尚未实施。
