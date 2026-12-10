# 索引基础设施增强：`IndexField.PATH` 与有界 `IndexField.BODY` 设计

> 日期：2026-12-08  
> 状态：已实现核心代码与单测（`IndexField.PATH`/`BODY`、`FORMAT_VERSION=4` 兼容读 v3、Python/Java 单遍 AST 抽取与四步字面量过滤）；待重建索引开展离线消融。  
> 关联文档：[docs/TODO.md](../../TODO.md)、[扩展候选池与可选 Snippet Rerank 设计](2026-12-08-candidate-expansion-and-snippet-rerank-design.md)

---

## 1. 背景与盲区实证

现役 [codesense/ql/fields.py](../../../codesense/ql/fields.py) 仅有 7 个索引字段：`name (1.0)`、`annotation (0.9)`、`annotation_arg (0.7)`、`modifier (0.6)`、`signature (0.6)`、`container (0.5)`、`doc (0.3)`。  
在与 Claude Code 逐题对比中，最典型的召回盲区（Case 12、Case 15）来自**核心业务概念不在声明名/签名/文档注释里，而在“文件路径”或“函数体内的标识符与字符串常量”里**。

### 具体案例：`IndexField.BODY` 到底存什么？（以 `qutebrowser/misc/elf.py::_find_versions` 为例）

真实源码（`qutebrowser/misc/elf.py:250-298`）：

```python
def _find_versions(data: bytes) -> Versions:
    """Find the version numbers in the given data."""
    pattern = br'\x00QtWebEngine/([0-9.]+) Chrome/([0-9.]+)\x00'
    match = re.search(pattern, data)
    if match is not None:
        try:
            return Versions(
                webengine=match.group(1).decode('ascii'),
                chromium=match.group(2).decode('ascii'),
            )
        except UnicodeDecodeError as e:
            raise ParseError(e)
    ...
    if match is None:
        raise ParseError("No match in .rodata")
    partial_chromium_bytes = match.group(2)
    ...
```

| 维度 | 现役索引已存内容 | 新增 `PATH` + `BODY` 后补充内容 | 被刻意过滤掉的噪声（不入索引） |
| :--- | :--- | :--- | :--- |
| **`name`** | `_find_versions`, `find`, `versions` | （不变） | — |
| **`signature`** | `data`, `bytes`, `versions` | （不变） | — |
| **`doc`** | `find`, `version`, `numbers`, `data`, `mmap`, `typing` | （不变） | — |
| **`path`（新增）** | **无** | `qutebrowser`, `misc`, **`elf`**（注：`qutebrowser`/`misc` 因全仓高 DF 自动由 ICF 降权，**`elf` 保持极高区分度**） | 扩展名 `.py` |
| **`body`（新增）** | **无** | **① 函数体内语义标识符/异常/属性名**：`parseerror`, `parse`, `error`, `unicodedecodeerror`, `webengine`, `chromium`, `partial_chromium_bytes`, `webengine_bytes`, `chromium_bytes`, `decode`, `ascii`<br>**② 关键字符串/字节字面量片段**：**`qtwebengine`**, `qt`, **`chrome`**, **`rodata`** | 语言关键字（`if`/`try`/`except`/`return`/`None`）、单字符变量（`e`）、转义与正则符号（`\x00`/`[0-9.]+`）、纯数字、高频内置/通用短词（最终仍受 ICF 门槛过滤） |

**直接效果**：面对查询 *"How are QtWebEngine and Chromium version strings extracted from ELF binaries and handled on parse errors?"*，现役索引对 `_find_versions` 几乎只能匹配到泛词 `versions`（因此 `Fn@20 = 0%`）；接入低权重 `PATH` + `BODY` 后，`_find_versions` 同时命中 `elf@path`、`qtwebengine@body`、`chromium@body`、`chrome@body`、`parseerror@body`、`rodata@body`，无需昂贵全量读盘即可直接进入候选池前列！

同理，在 **Case 15（`qutebrowser/mainwindow/statusbar/bar.py::StatusBar._draw_widgets`）** 中：
- 声明名是 `_draw_widgets`（用 `draw` 而非查询词 `render`），但 `PATH` 命中 `statusbar`、`bar`，`BODY` 命中配置键字面量 `statusbar.widgets`（拆出 `statusbar`, `widgets`）与组件类引用，直接补齐命名鸿沟。

---

## 2. 分层架构与契约设计

严格遵守 `ARCHITECTURE.md`：`lang → text → indexing → index artifact → ql/search` 单向分层；`codesense/ql/` 仅感知新的枚举值和字段权重，绝不导入解析器或语言特判。

### 2.1 `codesense/ql/fields.py`：新增字段与保守初值权重

```python
class IndexField(str, Enum):
    NAME = "name"
    SIGNATURE = "signature"
    CONTAINER = "container"
    DOC = "doc"
    ANNOTATION = "annotation"
    ANNOTATION_ARG = "annotation_arg"
    MODIFIER = "modifier"
    PATH = "path"
    BODY = "body"
```

建议初始权重（所有权重均可通过 `FieldWeights` 构造函数注入消融，**绝不反超 `name`/`signature`**）：

| 字段 | 权重 | 定位 |
| :--- | :---: | :--- |
| `name` | `1.0` | 主标识信号 |
| `annotation` / `annotation_arg` / `modifier` / `signature` / `container` | `0.9 / 0.7 / 0.6 / 0.6 / 0.5` | 保持既有权重不变 |
| `doc` | `0.3` | 声明注释 |
| **`path`（新增）** | **`0.25`** | 文件/目录上下文锚点（高频公共目录如 `lib`/`src`/`pkg` 由索引 ICF 自然压低，不维护硬编码目录停用表） |
| **`body`（新增）** | **`0.18`** | 函数体弱语义补漏信号（严格低于 `doc`/`path`，只做补盲与多词互证，防止长函数体压过精准函数名） |

### 2.2 `IndexField.PATH` 抽取规则（语言无关，`codesense/indexing/postings.py`）

- 作用对象：**文件节点（`kind="file"`）** 以及该文件内的**所有声明节点**（继承所属文件相对路径，低权重 `0.25`）。
- 切词规则（纯复用 `codesense/text/split.py`）：
  1. 取仓库相对 POSIX 路径（如 `qutebrowser/misc/elf.py`）；
  2. 去掉末段扩展名（`elf.py` → `elf`；跳过 `__init__` 等无信息占位 stem）；
  3. 按 `/` 分段后对每段执行 `split(segment)` 并去重保序，产出 `(term, "path")`；
  4. **不维护硬编码语言目录黑名单**（遵守 `docs/TODO.md` 2026-12-04 约定：`src`/`lib`/`pkg`/`internal` 等目录在全仓出现于几乎所有文件，ICF 自动趋近于 0，零语言特判）。

### 2.3 `IndexField.BODY` 抽取规则（语言 Adapter 负责 AST 提取，`postings.py` 统一入库）

#### 1. 通用扫描事实扩展（`codesense/lang/base.py`）

在 `Declaration` 新增默认空的可选字段（完全向后兼容未实现该字段的旧 adapter）：

```python
body_identifiers: tuple[str, ...] = ()
body_literals: tuple[str, ...] = ()
```

- 拆成 `body_identifiers` 与 `body_literals` 而非单个字符串的原因：
  - 标识符走 `split(ident)`（按驼峰/下划线切词并保留 `casefold` 完整形式，如 `ParseError` → `parseerror`, `parse`, `error`）；
  - 字符串/字节字面量走清洗后的 token 提取（去除转义序列 `\x00`/`\n`、正则元字符、格式化占位符 `%s`/`{}`、纯数字，再按非字母数字分隔符切词并走驼峰/下划线拆分）。

#### 2. AST 提取范围与“关键字符串/片段”确定性筛选算法（Python & Java tree-sitter scanner）

> **核心设计原则（两阶段分工，不靠主观业务词表）**：扫描单文件时**绝不试图用硬编码业务词典猜测哪个词“关键”**——“关键与否”本质上是全仓统计问题，由检索期的 **ICF（逆文档频率）** 裁定。扫描期只做 $O(L)$ 的**确定性形态清洗与噪声拦截**，挡掉明显不是代码/领域符号的垃圾文本，让合法的技术词片进入倒排后由 ICF 自动拉高稀有专词（如 `qtwebengine`、`rodata`、`statusbar`）、压死全仓高频词（如 `error`、`match`、`ascii`）。

- **归属边界（不跨嵌套声明重复计账）**：
  - 扫描函数/方法 `F` 的函数体时，遇到嵌套 `def` / `class`（Python）或匿名/内部类（Java），**不把内层声明体的词项重复归给外层**（每个声明只负责自身直接执行体）；
  - 对于 `class` 节点，仅抽取类体顶层直接语句/常量赋值/类属性默认值，不重复吸收全部子方法体（避免上帝类 `body` 词项爆炸）。
- **① 标识符抽取（`body_identifiers`）**：
  - 白名单 AST 节点：调用目标、属性访问（`obj.attr`）、类型注解/异常类名、有意义的局部/属性赋值名；
  - 过滤：长度 `< 2` 的单字符名（如 `e`、`i`）、语言关键字与固定接收者（`self`/`cls`/`this`/`super`/`None`/`True`/`False`）。
- **② 关键字符串/字节字面量筛选（`body_literals`，四步确定性流水线）**：
  1. **AST 位置与长度/句长门禁**：
     - 跳过 docstring（已归 `IndexField.DOC`）；
     - 剥离首尾引号及前缀（`b`/`r`/`f`/`u`）后，原始长度 `< 3` 或 `> 160` 字符直接丢弃（过滤单字符分隔符、空串与大段 HTML/SQL/长帮助文本）；
     - 跳过完整 URL（匹配 `https?://`）与空白分词超过 `10` 词的纯自然语言长日志/报错句（技术配置键、协议头、正则标记、段名通常都是短串）。
  2. **转义与格式/正则语法清洗**：
     - 移除常见转义序列（`\x[0-9a-fA-F]{2}`、`\u[0-9a-fA-F]{4}`、`\[nrt0abfv\\'" ]`）；
     - 移除格式占位符与正则字符类（`%[sdifr]`、`\{[^}]*\}`、`\[[^\]]+\]`）。
  3. **分隔符切分与形态校验**：
     - 按非字母数字下划线字符（`/`、`.`、`:`、`-`、空白、括号等）切分候选片，再经 `codesense/text/split.py` 拆驼峰/下划线；
     - 形态门槛：必须含至少 1 个 ASCII 字母（排除纯数字/版本号 `6.2`）、长度在 `3..40` 之间、非长度 $\ge 16$ 的纯十六进制哈希/UUID 串、不在极小英文虚词表（`the`/`and`/`for`/`not`/`with`/`from`/`that`/`this` 等）中。
  4. **单声明预算配额（`BODY_TERM_LIMIT = 48`）与优先排序**：
     - 同一声明内去重后最多保留 **48 个唯一词项**：前 32 槽位优先给 `body_identifiers`，剩余槽位分配给 `body_literals`；
     - 在 `body_literals` 内部，**优先保留来自“技术结构形态”的片段**（原字面量含驼峰、下划线、点号 `.`、斜杠 `/` 或冒号 `:`，如 `QtWebEngine/…`、`statusbar.widgets`、`.rodata`、`multipart/form-data`），再保留普通短词，最终检索时由全仓 ICF 决定区分度。

#### 3. 确定性筛选正反例走查

| 原始函数体字面量 | 流水线处理过程 | 产出 `body` 词项 / 处置结果 |
| :--- | :--- | :--- |
| `br'\x00QtWebEngine/([0-9.]+) Chrome/([0-9.]+)\x00'` | 去 `\x00` 与 `([0-9.]+)` → 得 `QtWebEngine`, `Chrome`（含 `/` 与驼峰特征，高优先级） | **`qtwebengine`, `qt`, `webengine`, `chrome`** |
| `"No match in .rodata"` | 长度 19、4 词 ≤ 10；去虚词 `no`/`in`；`.rodata` 含点号前缀 | `match`, **`rodata`**（检索期 `match` 被 ICF 压低，**`rodata` 高分脱颖而出**） |
| `"statusbar.widgets"` / `"multipart/form-data"` | 含 `.` / `/` / `-` 技术键特征，高优先级切分 | **`statusbar`, `widgets`**, **`multipart`, `form`, `data`** |
| `"https://github.com/python/typeshed/issues/1467"` | 命中 URL 规则 | **整条丢弃** |
| `"0f01c69f1e2528b935359cfe578530722bca2c59"` | 长度 ≥ 16 纯十六进制哈希 | **整条丢弃** |
| `"Please check your network configuration and retry the operation later"` | 11 词纯自然语言提示句（`> 10` 词） | **整条丢弃** |

### 2.4 `TermResolver` 与索引版本兼容

- **`FORMAT_VERSION` 升级**：索引格式号递增（如 `v3 → v4`），旧索引加载时保持向后可读（缺少 `path`/`body` posting 时权重查表自然得 0），同时在 `meta.json` 显式标记格式版本提示重建即可获得新字段能力。
- **`TermResolver` 零改动兼容**：`TermResolver` 与三层去重（单词内 → 单 satisfier 内 → 跨 unit 间）天然按 `(symbol_id, field, landed_term)` 独立工作，新增 `path`/`body` 字段后自动享受去重、ICF 过滤与子词封顶，无需特判。

---

## 3. 风险控制与离线消融验证计划

| 潜在风险 | 缓解机制 | 验证方法 |
| :--- | :--- | :--- |
| `body` 词项拉大索引体积、拖慢 `Project.build` 与 `TermResolver` | 单声明硬上限 `48` 词 + 过滤超长字面量 + 单次 AST 扫描无二次遍历 | 记录 `ansible` / `openlibrary` / `qutebrowser` 三仓重建耗时与 `index.json` 体积增量（目标体积增长 `< 35%`，单 query `lexical` 延迟 `< 50ms`）。 |
| 低权重 `body`/`path` 引入长尾误匹配压低精度 | 初值严格设低（`path=0.25`, `body=0.18`），且可通过 `FieldWeights(path=0.0, body=0.0)` 零成本关闭 | 固定现有 TaskFlow Python v3（16 题）与 Open-SWE Java（12 题）脚本，做 **4 组正交离线重放消融**：`baseline` / `+PATH` / `+BODY` / `+PATH+BODY`，严格验收 `Fn@20`、`Cls@20`、`MRR` 与 `File F1` 净收益，特别核查 Case 12 (`elf.py`) 与 Case 15 (`statusbar`) 的具体排名跃升。 |
| 已有 `only(..., file=...)` 与 `IndexField.PATH` 语义混淆 | 明确分工：`IndexField.PATH` 是软词法加权信号，`only(file=...)` 仍是硬路径过滤；同步更新 `codegen` Prompt 避免滥用 `file=` | 保留既有 `test_select.py` 与 `test_codegen_prompt.py` 全量契约测试。 |
