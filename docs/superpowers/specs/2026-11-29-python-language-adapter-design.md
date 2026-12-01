# Python language adapter：面向编辑中源码的静态解析

> 状态：首版已实现；验证结果及已知限制见实施计划的验收记录。
>
> 日期：2026-11-29。
> 修订：2026-11-30，完成代码对照修订、实现与离线覆盖验收。
>
> 用户已选择 tree-sitter，理由是工具供 agent 使用，必须能处理不完整源码。
> 用户在确认共享匹配与语言专属解析的伪代码后，同意进入实施计划设计。
> 具体任务见 [实施计划](../plans/2026-11-29-python-language-adapter.md)。

## 1. 目标与现状

为 CodeSense 增加正式的 Python adapter，让 TaskFlow Python benchmark 通过现有
`Project.build/open/search`、QL 和评测链路使用 Python 源码索引。支持合法基线源码，
也支持 agent 编辑过程中出现的局部语法错误、缺失 token 和文件末尾截断。

设计前 `Language` 扩展点只注册 `JavaLanguage`；本次已注册 `PythonLanguage`。TaskFlow 的
`evaluation/function_grounding.py` 已使用 Python AST 校验 gold，但该能力不提供
核心索引、postings 或关系图，不能反向成为 `codesense/` 的依赖。

截至本次核对，正式 TaskFlow query 文件有 16 条记录，来自 ansible、openlibrary、
qutebrowser，答案既有模块函数，也有 `Application.on_focus_object_changed` 等限定方法名。
该文件的内容是本次验收输入快照，记录数不作为产品代码常量。

## 2. 方案选择

| 方案 | 优点 | 代价与结论 |
|---|---|---|
| Python 标准库 AST | 无新增解析依赖，与当前 gold 校验一致 | 无法对一般语法错误提供局部树；语法能力受宿主解释器约束，本次不选 |
| tree-sitter Python | 保留局部结构，错误节点可定位；延续 Java adapter 体系 | 必须自己定义恢复质量、作用域及名称解析；用户选择此方案 |

复用当前安装的 tree-sitter/tree-sitter-languages 体系，parser 懒加载、可注入。
不执行目标代码，不 import 目标项目，不要求安装目标项目依赖或运行其构建步骤。
不以 `ast.parse()` 成功作为核心检索的前置条件，也不使用会丢失真实行号的自动补源码方案。

首版每次扫描一份输入快照；本次不引入常驻 LSP、编辑器 document session 或跨编辑版本
tree-sitter 增量树缓存。底层支持增量解析不代表本次已经交付文件监听和增量索引。

## 3. 错误恢复的产品契约

“可用”定义为返回可确认的部分结果及诊断，而非为任意损坏文件保证完整符号和正确语义。

| 输入情况 | 声明处理 | 关系处理 |
|---|---|---|
| 正常源码 | 正常提取 | 按静态解析规则解析 |
| 文件其他区域有 ERROR/MISSING | 不影响本区域的完整声明 | 不影响本区域的可靠事实 |
| 声明头完整，函数体局部损坏 | 保留名称、归属、范围和可读取属性，标记 recovered | 只从本地完整且归属明确的子树提取事实 |
| 名称缺失、声明头不完整或 owner 无法确认 | 跳过该声明并记录诊断 | 不从该片段猜出调用、继承等关系 |
| 结尾被截断 | 保留此前可确认的声明；局部损坏部分按上述规则处理 | 不虚构缺失部分 |
| 没有可确认声明 | 文件节点和文件诊断仍可保留 | 可为空，不能宣称“项目中没有这种代码” |

不得用 `root.has_error` 丢弃整个文件，也不得因 class 的函数体有错误而丢弃其中所有
完好的 method。必须检查声明身份必需的 header 字段和直接错误区间，区分 header 错误、
body 错误与其他嵌套声明的错误。跨 ERROR/MISSING 边界的引用片段不参与关系解析。

名称和 owner 均从语法节点确认，不从 ERROR 节点中的任意 identifier 正则拼出声明。
保留 tree-sitter 原始位置：行号一基、列号零基，列偏移使用 UTF-8 字节口径；
decorator 起始行纳入被装饰声明的展示范围，定义行另保留在扫描事实中供身份与诊断使用。

新增语言中立的 `ScanDiagnostic` / `ScanDiagnostics` 数据类，至少表达
ERROR/MISSING 的位置、恢复声明数和跳过声明数。完整错误区域列表只记录最外层错误节点，
避免同一错误递归重复报告；计数与范围按一次扫描构造。
`ScanResult` 增加默认空的 diagnostics；`Declaration` 增加默认 `complete` 的解析状态。
Python 的 recovered 状态写入 symbol/Element，并在 Hit 中保留；旧索引缺失时默认 complete。
parser 容错状态与边 confidence 分开，不把语法恢复伪装成语义置信度。

诊断按文件进入索引产物，build stats 汇总出完整/局部恢复/失败文件数。词法结果
`why` 或 notes 明确提示 recovered 声明；不只依赖日志。诊断不包含未经请求的整段源码。
仅当 `ctx.parse_diagnostics` 非空时，在原有 SearchResult.notes 末尾追加摘要；无诊断时
不追加占位提示，不移动既有 `notes[0]`。无命中结果时仍可报告索引级解析诊断。

## 4. 声明、属性和作用域

Python 专属语法逻辑放在 `codesense/lang/python/`，建议按 adapter、scanner、decorators、
bindings/relations 分职责组织，具体拆分由实现者决定。

| Python 结构 | 首版映射 |
|---|---|
| class、嵌套 class | `class`，保留基类表达式与限定身份 |
| 模块函数、嵌套函数 | `function` |
| 类体直接声明的函数 | `method`，包括 `__init__`、`__new__`；不强套 Java constructor 语义 |
| async def | 原 function/method kind + `async` modifier |
| 模块级赋值/注解赋值 | `variable`，仅可静态确认的绑定名称 |
| 类级属性 | `field`；不把方法内普通局部变量当成全局可检索字段 |
| 参数、普通局部变量、lambda | 不新增独立检索节点；为作用域、遮蔽和引用解析提供扫描事实 |
| decorator | `AnnotationUse` 与 annotation/annotation_arg postings；保留完整名称和参数文本 |
| staticmethod/classmethod/property/abstractmethod | decorator 信息照常保留；可确认的内建/显式导入别名同时产生对应 modifier |

名称保留 simple name；`container` 是同文件内 lexical owner，如 `Service`、`outer.inner`，
不混入模块目录。完整身份另保留：源码相对路径 + lexical name 是稳定的声明定位键，
模块导入名是辅助解析键。声明唯一键还包含定义的源位置，同一 lexical name 的
条件分支定义、重复定义和 property getter/setter 不能相互覆盖。名称索引保存多值；
若无法由位置和绑定作用域唯一确认关系目标，就记录 ambiguous，不模拟运行时取最后一次定义。
相同简单名称、同名类分属不同文件不能覆盖彼此。
嵌套函数不能误归为类方法；方法内嵌套定义的调用和 decorator 不能被重复计入外层作用域。

`Declaration.qualified_name` / `Element.qualified_name` 固定为文件内 lexical name，
例如 `Outer.Inner.run` 或模块函数 `run`；在 Stage 1 写入后不再变更。
`pkg.mod.Outer.Inner.run` 这类模块全名只作为项目级 PythonBindings 的内部解析键，
不回写已生成的 symbols，也不改变评分需要的 lexical owner。

词法包含链与名称可见性链分开：`ScopeFact.parent_id` 只记录前者。
函数/lambda 体内的非限定名向外查找时跳过 class 作用域；类体顶层表达式可先查自身
class 的绑定，再跳过外层 class 查 enclosing function/module。`self.helper()`、
`cls.helper()`、`S.helper()` 使用限定成员解析，不用裸名查找替代。
例如模块函数 `helper` 与 `S.helper` 同时存在时，`S.run` 内的裸 `helper()` 指向模块函数；
模块没有该绑定时不能回退到兄弟方法。上述规则遵循
[Python 名称解析规则](https://docs.python.org/3.11/reference/executionmodel.html#resolution-of-names)。

decorator、默认参数和基类表达式使用定义处的外层求值环境，函数体才进入新函数 scope；
方法的参数不能遮蔽定义处 decorator。函数局部绑定影响整个函数块，不能因使用位置在
赋值之前而回退到全局同名 import；类体和模块定义处还要考虑绑定先后与条件歧义。
参数事实保留 positional/vararg/keyword_only/kwarg 槽位，只有首个位置参数可以支持
self/cls 接收者推断；拼写相同的 *self、keyword-only self、**self 不提供此证据。
删除使用独立 deletion 绑定事实，区分模块/类命名空间移除后的外层回退与函数局部未绑定。
class suite 中 global/nonlocal 写入影响其目标命名空间，不能让后续 decorator 读取旧别名。
该失效规则同样用于跨文件导出解析；未知值绑定不能借用 enclosing owner 的声明身份。

list/set/dict comprehension 与 generator expression 使用独立的非检索作用域，迭代变量
不泄漏到外部；第一个 iterable 在外层环境求值。`ScopeFact.deferred` 默认 None，沿用
作用域种类的求值时序；推导式显式 False，生成器显式 True。walrus 写入最近的外围
非推导式作用域，lambda 开启独立局部环境。多候选源码根中某一模块缺少导出时，仍保留
该不确定分支，不能仅因另一路有符号就宣称唯一解析。

signature 提取参数、默认值、返回类型等声明头信息，不包含整个函数体；支持多行 header。
docstring 取所属声明体第一条字符串表达式；缺失或损坏时可为空，不调用目标解释器求值。
decorator 参数是可检索词法信息，不执行表达式或声明某个自定义 decorator 等同内建修饰符。

## 5. 必需的语言中立接口补齐

现有 `scan(source)` 没有文件路径；`RelationContext` 只有 declarations。
这不足以可靠处理 Python 相对导入和没有声明的模块。补齐采用通用接口，不在 indexing
里写 `if language == 'python'`，也不把 Python import 逻辑塞入 QL。

### 5.1 文件上下文

保留 `Language.scan(source)` 和 Java/toy adapter 兼容性，增加可选通用 hook：

```text
scan_file(source, *, path: str) -> ScanResult
```

`path` 是仓库相对 POSIX 路径。pipeline 优先调用提供此 hook 的 adapter，否则调用原 scan。
这不是在每个查询传本机绝对路径，也不依赖进程工作目录。

`ScanResult` 可追加默认空的作用域、import bindings、调用/引用事实等 frozen 数据类字段。
字段按跨模块需要定义，保留 source span、lexical owner 与“无法解析”的事实；不用可变 dict
或持有整棵 tree-sitter tree 的全项目缓存传递信息。
绑定事实另保留默认 false 的 conditional 和默认空的 imported_module：条件导入不提供
确定的 decorator 身份；`import pkg.sub` 实际导入 pkg.sub，但本地绑定 pkg，二者必须分开。
显式别名绑定完整模块值，from-import 保留模块部分及独立相对层级；图解析与名字查找分别
消费实际导入模块和本地绑定身份，不能为其中一方丢失另一方的信息。

### 5.2 项目级关系上下文

`RelationContext` 追加默认空的文件记录，每项包含 file symbol ID、相对路径、声明 ID 映射
和本文件 ScanResult。文件节点已存在后统一提供，Java 原有 `context.declarations` 不变。

提供可选 `derive_graph(context) -> RelationBatch` hook：adapter 若提供，负责本语言除
`in_file` 之外的图关系；否则继续走既有 GraphBuilder + derive_relations。
两条路径互斥，防止 Python 已精确解析的 calls 又被全项目同名回退额外污染。
`in_file`、边合法性校验、去重、序列化和统计仍由通用 indexing 管理。
对提供 derive_graph 的 adapter，从 Stage 1 起就不构造 GraphBuilder，也不调用
observe/observe_file/build。其合法边按最终去重结果进入 `Stats.relation_counts`，
所有边的总数进入 `Stats.edges`；旧 GraphBuilder 的 calls/imports 等计数保持原有口径，
不将它们误当成 Python 关系总数，也不重复累计两条路径的统计。

这是对现有文件/作用域事实不足的扩展，不是复制第二套索引或执行器。Java 默认行为保持。

### 5.3 两阶段时序

Stage 1 的顺序为：单次 parse → 收集 frozen 原始事实 → 单文件绑定归一化 → 返回最终
ScanResult → `_symbol_row` 与 `language.annotation_terms` → symbols/postings。
单文件名称解析放在 Python 包的 scopes 模块，由 decorator 解析和项目级绑定共同复用。
`AnnotationUse.canonical_name` 及内建 decorator/modifier 身份必须在此阶段根据本文件
imports、作用域和局部绑定算定；无法确认时保留原始拼写和空 canonical_name。

Stage 2 在全部文件扫描完成、文件 ID 已分配后构建 PythonBindings 并 derive_graph，
只返回 RelationBatch，不修改 Declaration、symbols 或 postings。因此本次不承诺通过
项目内跨文件 re-export 追补 Stage 1 的 decorator canonical 身份。

## 6. 首版关系解析边界

先构建每文件的 lexical scope、名称绑定表、项目 module 索引和类成员表，再批量解析使用点。
通过词典查找候选，不逐个使用点扫描全项目全部声明。

| 关系 | 首版行为 |
|---|---|
| contains | 同文件内真实 lexical owner → 子声明，支持嵌套函数；不靠全项目简单 owner 名连边 |
| in_file | 通用 pipeline 生成声明 → 文件 |
| imports | 文件 → 项目内被导入声明；导入模块本身时为文件 → 模块文件 |
| references | 完整表达式中可确定的声明/模块引用，以及成功 calls/imports 派生的广义引用；动态属性不乱连 |
| calls | 同作用域/外层可见函数、导入别名、可确定类成员及 self/cls 成员；记录解析来源 |
| extends | 静态可定位的直接基类；无法定位的外部基类只保留声明信息和诊断 |
| overrides | 单一可确认继承目标下的方法覆盖；多重继承存在目标歧义时首版保守跳过，不模拟完整动态 MRO |

绝对/相对导入、`as` 别名、包 `__init__.py` 和常见 src/lib 布局必须有测试。
模块索引基于 RelationContext.files 的路径集合识别 package_dirs，空文件或 ERROR-only
的 `__init__.py` 同样构成包标记；不硬编码 ansible 或其他 benchmark 仓库。
源码根只取仓库根及路径上最外层常规包的父目录，并记录 `package_boundary` 推断来源。
检查全部祖先包目录，中间无 init 的 namespace 段不能使检查提前停止；例如
`pkg/__init__.py` 与 `pkg/ns/sub/__init__.py` 共存时必须保留 `pkg.ns.sub`。
先确定完整父包边界，再相对于候选根生成模块名，不只保留最内层包，也不生成所有路径后缀。

例如 `lib/ansible/utils/json.py` 的 ansible、utils 均含 `__init__.py` 时，可生成
`ansible.utils.json` 和仓库根视角的 `lib.ansible.utils.json`，不生成 `utils.json` 或
`json`；包的 `__init__.py` 映射到包名。真正位于候选根的项目 `json.py` 可以解析，
不靠标准库名称黑名单排除。

没有 `__init__.py` 本身不足以证明目录是源码根：namespace package 也没有该文件。
推断根是静态布局假设，不等于已知运行时 sys.path；保留根到文件之间的 namespace
路径段，不任意提升其子目录。无可确认根时 unresolved，多根或 namespace 解释产生
不同目标时 ambiguous；不以 import 拼写反推根，不执行安装配置。包结构的语义依据见
[Python 导入系统](https://docs.python.org/3.11/reference/import.html#packages)。
`from x import *`、运行时修改 sys.path、动态 import、反射、monkey patch 不承诺解析；
`super()` 与复杂 factory/链式返回值仅在可静态唯一确认时产生边。

每条解析成功且通过合法性校验的 calls/imports，同步产生相同 source、target、site、
confidence、provenance 的 references，仅 kind 改变，与 Java 约定一致。包括 module import
的文件 → 模块文件引用。原始引用与派生引用统一按 `(source_id, target_id, kind)` 去重，
保留更高 confidence，平局沿用稳定排序；未解析或有歧义的事实不制造引用边。

Python 的 imports 同时具有 file→declaration 与 file→file 两种端点形态。通用 QL
关系端点投影需按物理 kind 支持两种形态，统计校验与执行共用映射：
模块目标由候选声明的 owner file 表示，声明目标保留自身。硬 result-bound imports
也使用相同映射，不能只修软 Boost 而让硬投影遗漏模块导入。
Java file→declaration 行为及一跳原始 `project()` 语义保持。

软 references 也支持文件目标：保留既有声明→声明、文件→声明两层，增加声明→文件、
文件→文件两层；文件目标映射回候选声明的 owner file，执行与接地统计共用同一分层。
此映射表示模块层引用证据，不声称导入模块精确引用其中每个函数；不能只增加图边却让
relation_endpoint_strata、校验或 Boost 漏掉模块引用。

硬结果投影仅在 edge 元组包含 imports 时使用共享 `resolve_result_endpoint`；其它元组
仍发射现有 `project(..., direction=...)`。helper 对每种 edge 独立执行：imports 的 anchor
按 owner file 扩展，references/calls 等使用原始 anchor，再用 Frag 并集合并证据。
source 结果反向查 imports，anchor 保留自身声明/文件并加入 owner file；target 结果先取
anchor 的 owner file（文件自身保留）再正向查 imports。返回真实物理端点，由公共 target
约束，不隐式展开模块内全部声明。boosted anchor 同样处理；重复 kind 不重复执行。
软关系的文件角色映射不改变硬 references-only 的一跳语义。

confidence 表示静态解析强弱：精确 lexical/import identity 与 self 成员解析使用可解释
的 provenance；有多个候选或遮蔽冲突的事实先跳过，不用任意全项目同名候选补齐召回。
具体 confidence 数值由实现者沿用现有同类常量，并在测试锁定，本文不宣称其概率意义。

## 7. 跨语言 satisfier 兼容性

当前 `AnnotationSatisfier` / `ModifierSatisfier` 的执行逻辑只读取通用 postings、
expansion、字段权重和 symbol，不导入 Java。`AnnotationUse` 本身也明确覆盖 Python
decorator。但现有示例、默认权重和 framework expansion 主要以 Java 为依据，新增
Python 不能只让字段名相同就宣称语义兼容。

| 层次 | Python 接入契约 |
|---|---|
| 通用匹配器 | 复用现有 lexical/annotation/modifier 执行和证据模型，不复制 Python 专属 satisfier |
| annotation 字段含义 | Python 存 decorator 使用，不把参数/返回值的 type annotation 填进该字段；type hint 进入 signature 和可确认的 references |
| decorator 名称 | 保留完整语法名、使用位置和可确认的导入身份；`@cache`、`@functools.lru_cache`、别名与 `@app.route` 不仅凭尾部词相同就断言语义等价 |
| decorator 参数 | 由 Python adapter 从 tree-sitter 节点提取并分词，不复用 Java 参数正则；不得执行 decorator factory；支持 Unicode 和不完整参数诊断 |
| framework expansion | Java 规则仅作用于 Java 目标；Python 首版不套用 Spring/JPA 的 meta-annotation 规则，不假定任意 decorator wrapper 都具有 Java 元注解的传递语义 |
| modifier | Python 输出 `async` 以及绑定可确认的 `staticmethod/classmethod/property/abstractmethod` 等事实，不根据名称习惯制造 public/private/synchronized/native；内建名被遮蔽时不误判 |
| 权重 | 现有 0.9/0.7/0.6 是兼容的默认初值，不宣称已经适配 Python；本次不为 Python 全局改掉 Java 权重，调整须可注入并由后续评测支持 |
| 查询理解 | annotation 在 Python 上解释为 decorator 使用；类型注解不等同 decorator。`target=annotation` 的既有 Java annotation_type 含义不能自动等同 Python 装饰器函数定义 |

混合项目的扩展规则必须具备目标语言作用域。仅按 `@name` 合并多个 adapter 的 expansion
不充分：例如 Java 的 `@RequestMapping -> @GetMapping` 规则不应命中 Python 同名
`@GetMapping`。首版为语言提供的 expansion 保留目标语言元数据，在 TermResolver 的
surface/posting/symbol-set 解析和实际 satisfier 执行中一致应用；不能只在最终 hits
上过滤，否则分组、关系与规模统计仍会受到其他语言污染。

旧 expansion 缺少语言元数据时，纯 Java 索引按原有口径读取；新建混合索引不得把
Java framework 派生项存成无作用域规则。Python 导入绑定能确认时额外索引 canonical
decorator 身份，原始拼写继续作为词法证据；未确认时保留语法事实，不生成框架语义蕴含。
对相同原始 decorator 名的跨语言直接词法检索仍可返回两种语言，作用域限制针对
语言/框架特有派生规则，不强行把所有普通词汇检索拆成两个引擎。

`LexicalSatisfier` 的默认字段覆盖面与 annotation/modifier 独立信号可能重合，沿用现有
基线但不把重复信号称为相互独立的证明。planned 目前只自动构造 lexical 和全局
annotation，这个既有限制必须明确：新增 Python scanner 不会自动补出逐 unit 的
modifier IR；本次只保证已有接口能正确消费 Python 事实，不顺带完成上一轮所有组件设计。

本节新增验收项：Python decorator 命中 annotation 字段而非普通同名函数；type hint
不被当成 decorator；遮蔽的 `staticmethod` 不产生错误 modifier；Python 自定义
decorator 不触发 Spring/JPA 扩展；混合项目中 Java 扩展只命中 Java、Java 原结果不变；
编译期接地统计与执行使用同一作用域；索引保存重载后该隔离仍成立。

## 8. 索引、查询和评测接线

1. 注册 PythonLanguage；懒加载 parser，不在 import 时解析文件或加载 grammar。
2. `.py` 首版必需；`.pyi` 不作为第一轮 benchmark 的独立答案来源。
   排除测试、venv、缓存、构建和 vendored 目录；规则由 adapter 描述，保持确定扫描顺序。
3. name/signature/doc/container/annotation/annotation_arg/modifier 复用现有 postings。
   Python 不借用 Java Spring/JPA expansion；自定义 decorator 不被默认赋予框架语义。
4. 保留 qualified identity、container 与解析状态至 Element/Hit；新字段默认值兼容旧调用者。
   Element 新增的 qualified_name/parse_status/definition_line，以及已有 language，同步
   加入脚本只读属性白名单；内部属性和任意方法访问仍受原沙箱约束。
   `scripts/evaluation.py::_hit_dict` 显式保留 Hit 的 container/qualified_name/language/
   parse_status，覆盖最终 hits 和 primary/backfill，不能以 asdict 的可用性代替实际落盘验证。
5. `function` target 扩展为真实 function + 既有 method/constructor；`method` 不额外包含
   模块 function。`variable` target 可匹配 Python variable 与既有 field；Java 原先行为不丢失。
   schema、compiler PROMPT 和 codegen 的 target 清单同步；文件输出识别支持
   `find python files ...`，并保持普通处理文件的函数查询不被误判为 file target。
6. 索引记录实际扫描的语言，而非把所有已注册 adapter 都写入语言身份；混合项目加载时
   合并各语言 expansion，不能因 `java, python` 不等于单语言注册名而丢掉 Java framework facts。
7. 本次新增字段保持可选，维持现有 format v3 的 Java 索引可读；另加默认空的解析能力
   版本元数据，用于记录 adapter 与 grammar 版本。复用 Python 缓存时必须核对实际语言和
   对应能力版本，缺失元数据的旧空 Python 索引重建；纯 Java 老索引不因此全量失效。
   此处只做本能力必需的失效检查，不顺带重做整个评测缓存系统。
   evaluation 在 `_select_records()` 后、首次 `_open_project()` 前，按相同规范化的
   `(repo, base_commit)` 聚合整个所选候选流中 answer/trace_answer/candidate_answers
   的语言需求，再检查缓存；不能只看该组第一条记录。QUERY_LIMIT 按非 skipped 数计，
   预聚合允许包含最终未执行的候选，避免简单切前 N 条漏掉后续 Python 需求。
8. 评分在 Python 文件中保留 `Class.method` / `outer.inner`；命中从 name+container 得到
   lexical name，其他 baseline 已提供限定名时直接使用。Java 简单名口径保持。
   对 Python 不用一个同名方法替代另一个类的方法；限定 gold 遇到仅有歧义简单 hit 时不计命中。
   非空 qualified_name 优先，其次已有的限定 name，再用 container+name；类命中也保留
   nested class 的 owner。`_location_metrics` 与 `_prefix_metrics` 共用身份提取逻辑，
   覆盖总指标、at_k、primary/trace/augmented，不能只修其中一条评分路径。
   旧报告四个元数据字段缺失时按空串读取；核心 Hit 缺 parse_status 默认 complete，
   旧报告的空状态不当成已验证完整。序列化和重载后指标须与 runtime Hit 一致。
9. Python `test_*.py`、`*_test.py`、`test.py`、`conftest.py` 与测试目录按统一规则排除。
   trace_search 挖掘、adapter、公共评分复用同一 helper，保留现有 Java 规则及评分侧的
   测试文件显式纳入选项。conftest.py 相较旧挖掘规则是新增排除；已有 gold 不改写，验收报告分类冲突。
10. 沿用现有 CLI 和 evaluation 入口；不把脚本顶部 benchmark 路径擅自切换，也不启动付费
    模型评测。测试通过直接调用 adapter/Project 和离线 gold 覆盖完成。

## 9. 验收

### 9.1 解析器与错误恢复

- class、普通/async 函数、方法、嵌套声明、多行 signature、docstring、带参 decorator。
- 两个不同文件的同名类、同文件多个类的同名方法，以及局部遮蔽。
- 文件末尾未完成函数、缺冒号的函数、方法体 `answer =`：完好兄弟声明可检索，
  错误片段不会生成虚构符号；recovered 状态和文件诊断可以从索引/结果读取。
- UTF-8 标识符、非 ASCII 注释/字符串，真实位置不因切片或补源码发生移动。
- 缺名称、只有 ERROR、空文件：不崩溃，不能以“文件无错误”伪装失败。

### 9.2 索引与关系

- 两到三个文件组成的包：相对/绝对 import、as 别名、__init__、module import。
- 深层常规包的 json/logging/types 不劫持顶层导入；真实顶层同名模块仍可解析；
  空 __init__ 也保留边界，多根歧义与 namespace 证据不足不猜测。
- 方法及嵌套函数的裸 helper 跳过 class；类体、decorator 和默认参数的定义处环境正确；
  不运行 Stage 2 即可得到 canonical decorator postings 和正确 modifier。
- 验证 contains/in_file/calls/references/imports/extends/overrides 的正反例、site、provenance。
- calls/imports 派生 references 保持全部来源元数据，反向查询找到调用方/导入方且不重复计数。
- 多重继承歧义、同名不同文件、未知对象动态属性不产生错误确定边。
- 保存/重载索引结果一致；Python-only 与 Java/Python 混合项目都可加载与查询。
- Python function target 不被 Java aliases 过滤掉；Java 原有结果保持。
- 硬 imports 端点、软关系统计与直接图查询的物理端点口径一致。
- references 的文件目标在软校验/Boost 生效；硬 references-only 仍为原始一跳，混合
  imports/references 不共享扩展 anchor；Plan 与脚本的节点、证据、boost 一致。

### 9.3 Benchmark 接入

- 固定 TaskFlow query 文件与 repo/base_commit，只读核验当前 gold 的文件、类、函数限定名
  与扫描器输出对应；报告缺失声明、归属不匹配及恢复状态，不把“解析成功”当成召回成功。
- 对完整源码，将现有 AST gold 校验结果作为独立位置对照，不让 AST 拒绝编辑中源码的核心查询。
- 用确定性的 lexical/手写 QL 样例覆盖模块函数、decorator、调用方和所属文件返回；
  不宣称离线符号覆盖证明语义检索质量提升。
- Python 同名方法不能产生虚假的 function recall；Java 原评分样例不变。
- runtime Hit 经实际 `_hit_dict`、JSON 保存/重载后，最终与 primary/backfill 元数据完整；
  总指标与各 at_k 的函数/类身份一致，旧报告字段缺失不冒充限定方法。
- 同 repo/commit 的 Java-first/Python-later 记录首次 open 即要求两种语言；不同 commit
  分别聚合，筛选与 skipped/QUERY_LIMIT 不造成漏检。

### 9.4 仓库检查

运行前激活 conda `codesearch`。按修改范围先执行 Python scanner/relations/index/search/
metrics 测试，再执行 `ruff check .`、`ruff format --check .`、`pytest`；涉及检索与分词路径
再按贡献规范执行相关 slow/golden 测试。环境限制和已有失败单独记录。
既有未提交代码与 benchmark 产物保持；不提交、推送或改写现有源码快照。

## 10. 实施顺序建议

先补 frozen 扫描上下文和诊断契约、确定错误恢复样例，再实现 Python scanner/decorator；
之后做项目级绑定与关系，最后接 function targets、限定名评分和真实 benchmark 离线验收。
每步先写有意义的失败测试。具体任务、接口和命令见[实施计划](../plans/2026-11-29-python-language-adapter.md)。

## 11. 本次边界

本次交付是可复用的 Python 静态解析与查询接入，不仅是为 TaskFlow 几个名字写特殊规则。
不包含运行时类型推断、完整 Python 类型检查、字段 reads/writes、数据流 flows_to、动态
分派精确求解、LSP 服务或增量索引服务。此前审计的 planned 短路、评分加成等问题不在
本设计中顺带重写；新增代码不得依赖它们的错误行为，相关已有风险在验收时单独说明。

## 12. 2026-11-30 代码对照修订归属

| 审查项 | 设计契约 | 实施任务 |
|---|---|---|
| Hit 手写序列化、总指标/at_k、批前语言聚合 | 第 8 节身份落盘、共享评分与缓存需求 | 8、10 |
| 模块名不跨已有包边界剥离 | 第 6 节候选根、namespace 限制 | 4 |
| Python 名称查找与 Stage 1/2 归属 | 第 4 节、第 5.3 节 | 1–4、8 |
| calls/imports 派生 references | 第 6 节同源元数据与统一去重 | 5、6 |
| imports 硬投影、混合 edge 与脚本兼容 | 第 6 节独立分支和原始一跳边界 | 9 |
| references 文件目标的软关系映射 | 第 6 节四类物理端点 | 9 |
| prompt、白名单、notes、路径规则、统计与依赖方向 | 第 3、5、8 节及实施计划 | 3、6、8–11 |

本节只记录已确定的方案修订，不表示实现、测试或 TaskFlow 实测已经完成。
