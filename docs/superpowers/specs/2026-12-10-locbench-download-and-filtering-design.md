# `Loc-Bench_V1` 原始数据下载与基础过滤设计

> 日期：2026-12-10  
> 状态：已实现并完成 560 条干跑验收（2026-12-11）
> 关联文档：[面向图结构、零词面重叠与大规模代码库的高难度 Benchmark 构建方案](2026-12-08-hard-graph-and-zero-overlap-benchmark-design.md)、[Claude 基线源码范围对称性设计](2026-12-08-claude-source-scope-symmetry-design.md)

---

## 1. 目标与边界

### 1.1 目标

为 CodeSense 引入公开代码定位基准 **`czlll/Loc-Bench_V1`**（560 条 Python 样本）的前置数据准备能力，提供两段解耦且完全可复现的流水线：

1. **原始数据下载与本地固化（Raw Dump）**：从 Hugging Face 下载 `czlll/Loc-Bench_V1` 全量原始样本并保存为不可变的本地原始 JSON 文件，支持离线重复复用与 SHA-256 校验；
2. **确定性基础过滤与结构化导出（Filtered Raw JSON）**：按可注入的硬过滤门槛筛选出高质量、多文件、非剧透的 `Feature Request` 与 `Performance Issue` 有效候选，输出一份**保留原始字段 + 附带生产文件/函数解析与软诊断标签 + 完整漏斗统计**的 JSON 文件，供下一阶段人工抽检并决定具体评测/加工策略。

### 1.2 明确非目标（留待下一阶段讨论）

本阶段**不做**以下工作，严格把「原始有效样本池准备」与「最终 Benchmark 形态加工」解耦：
- 不调用 LLM 对 `problem_statement` 做改写、摘要或去词面重叠；
- 不克隆目标仓库、不校验 `base_commit` 本地 checkout、不构建 CodeSense 索引；
- 不转换为最终评估 JSONL 的 `answer` / `trace_answer` 评分格式（将在审阅过滤后的原始 JSON 有效 case 后再统一确定方案）；
- 不修改 `codesense/ql/`（保持纯标准库隔离门禁）。

---

## 2. 模块划分与参数流

严格遵守 `AGENTS.md`「业务逻辑放包内、入口脚本不写业务逻辑、模块顶层仅定义」以及仓库手动脚本风格（与 `scripts/evaluation.py`、`scripts/prepare_taskflow_traces.py`、`scripts/mine_trace_queries.py` 一致）：

| 文件 | 职责 |
| :--- | :--- |
| `evaluation/trace_adapters/locbench.py` | **新建**：核心业务模块，包含 `LocBenchFilterConfig`（不可变配置 + 参数校验）、原始数据下载/加载（`download_locbench_raw` / `load_locbench_raw`）、生产 `.py` 文件与 `edit_functions` 解析、确定性过滤漏斗（`filter_locbench_records`）、软诊断标注与 JSON 序列化（`prepare_locbench_dataset`）。所有阈值由调用方显式注入，不在业务代码里写死绝对路径。 |
| `scripts/prepare_locbench.py` | **新建**：薄手动入口脚本（无 `argparse`、不写业务逻辑）；顶部集中定义带注释的可编辑参数常量，运行 `python scripts/prepare_locbench.py` 时构造 `LocBenchFilterConfig` 并调用 `evaluation.trace_adapters.locbench.prepare_locbench_dataset()`，打印漏斗摘要与产物路径。 |
| `tests/unit/evaluation/test_locbench.py` | **新建**：纯离线单元测试（mock HTTP 与本地 fixture，不访问网络），覆盖下载分页、本地复用、每条过滤规则正反例、诊断标签、漏斗守恒及脚本参数透传。 |

---

## 3. Raw Data 下载与本地缓存设计

### 3.1 数据来源与可复现性

- 默认数据集：`dataset_id = "czlll/Loc-Bench_V1"`、`config_name = "default"`、`split = "test"`（全量 560 条）。
- **两层获取策略（零重依赖）**：
  1. **本地复用优先**：若脚本顶部 `RAW_PATH` 已存在且 `OVERWRITE_RAW = False`，直接读取本地 raw 文件，不发任何网络请求（方便反复改顶部阈值做离线漏斗实验）；
  2. **在线拉取**：使用标准库 `urllib.request` 调用 Hugging Face Datasets Server 分页接口（`https://datasets-server.huggingface.co/rows?dataset=...&config=...&split=...&offset=...&length=100`），同时记录数据源标识，支持有限重试与超时控制；下载完成后原子写入 `outputs/locbench/locbench_v1_raw.json`（先写临时文件再 `replace`，防止中途断网留下损坏缓存）。
  - *备选兼容*：若用户本地已通过 `datasets` 库或手动下载了 JSON / JSONL 文件，直接修改脚本顶部 `RAW_PATH` 指向该文件即可无缝兼容（加载器自动识别 JSON 列表、含 `"rows"`/`"cases"` 包装对象的 JSON，以及逐行 JSONL）。

### 3.2 Raw 文件结构（`outputs/locbench/locbench_v1_raw.json`）

```json
{
  "schema_version": "locbench-raw:1",
  "downloaded_at": "2026-12-10T12:00:00+00:00",
  "source": {
    "dataset": "czlll/Loc-Bench_V1",
    "config": "default",
    "split": "test",
    "endpoint": "https://datasets-server.huggingface.co/rows",
    "num_rows": 560
  },
  "rows": [
    {
      "repo": "...",
      "instance_id": "...",
      "base_commit": "...",
      "patch": "...",
      "test_patch": "...",
      "problem_statement": "...",
      "hints_text": "...",
      "created_at": 1700000000,
      "labels": ["..."],
      "category": "Performance Issue",
      "edit_functions": ["path/to/file.py:ClassName.method"],
      "added_functions": [],
      "edit_functions_length": 3
    }
  ]
}
```

- 读取每条记录时校验必备核心字段存在且类型正确（`instance_id`、`repo`、`base_commit`、`patch`、`problem_statement`、`category`、`edit_functions`），同时**原样保留所有原始字段**（不丢弃 `hints_text`、`test_patch`、`labels`、`created_at` 等，方便后续按需使用）。

---

## 4. 确定性基础过滤规则与 560 条实证校准

### 4.1 过滤配置模型（`LocBenchFilterConfig`）

所有门槛参数通过入口脚本顶部常量 → `LocBenchFilterConfig` 注入，不在过滤逻辑中写死魔法数：

```python
@dataclass(frozen=True, slots=True)
class LocBenchFilterConfig:
    categories: tuple[str, ...] = ("Feature Request", "Performance Issue")
    min_prod_files: int = 2
    min_edit_functions: int = 2
    min_prod_dirs: int = 1
    exclude_traceback: bool = True
    exclude_pr_summary: bool = True
    min_problem_chars: int = 150
    max_problem_chars: int = 2500
    exclude_pasted_target_def: bool = True
    allowed_repos: tuple[str, ...] = ()      # 空表示不限仓库
    max_per_repo: int = 0                    # 0 表示不限单仓条数
```

`__post_init__` 强校验：禁止 `bool` 混入整数参数、非负检查、`min_problem_chars <= max_problem_chars`、`categories` 非空。

### 4.2 逐级过滤规则定义（按顺序串行执行，记录每条被拒样本的首个命中原因）

1. **规则 1：`category` 类别筛选**
   - 默认仅保留 `{"Feature Request", "Performance Issue"}`；
   - 剔除 100% 为单文件修改的 `Bug Report`（242 条）及大量欠定义短句的 `Security Vulnerability`（29 条；如需纳入可修改顶部 `CATEGORIES` 显式放开）。

2. **规则 2：纯生产 `.py` 文件提取与下限（`min_prod_files`）**
   - 从 `patch` 逐行提取 `+++ b/<path>`（忽略 `/dev/null` 并保序去重）；
   - 仅保留满足以下全部条件的生产 Python 文件：
     - 后缀为 `.py`（自动排除 `.pyx`、`.pxd`、`.rst`、`.md`、`.yml` 等非 Python 文件）；
     - 复用 `codesense.lang.paths.is_test_source(path)` 排除测试文件与测试目录（与 CodeSense / Claude `__prod` 口径完全对齐）；
     - 排除非生产辅助目录与脚本：路径段含 `docs`、`doc`、`examples`、`example`、`benchmarks`、`benchmark`、`asv_bench`、`.github`，或文件名为 `setup.py`。
   - 要求 `len(prod_py_files) >= min_prod_files` 且目录跨度 `len({PurePosixPath(p).parent for p in prod_py_files}) >= min_prod_dirs`。

3. **规则 3：生产 `edit_functions` 数量下限（`min_edit_functions`）**
   - `Loc-Bench_V1` 的 `edit_functions` 元素格式为 `<relative_path>:<qualified_symbol>`；
   - 过滤出路径属于 `prod_py_files` 的条目，去重后记为 `prod_edit_functions`；
   - 要求 `len(prod_edit_functions) >= min_edit_functions`（确保样本不仅涉及多文件，且具备明确的函数级真值，避免纯常量/配置改动）。

4. **规则 4：排除 Traceback / 堆栈跟踪（`exclude_traceback`）**
   - 正则检测 `problem_statement` 是否包含：
     - `Traceback (most recent call last)`，或
     - `File "[^"]+", line \d+`。
   - 命中则剔除（避免退化为按堆栈行号直接跳转）。

5. **规则 5：排除 PR 摘要 / 剧透型 Issue（`exclude_pr_summary`）**
   - 检测到以下特征之一即剔除：
     - 首行标题以 `[MRG]`、`[WIP]`、`[PR]` 开头（不区分大小写）；
     - 正文包含典型 PR 模板结构：`#### What does this implement/fix?`、`#### Reference Issue`，或 `Fixes #\d+` / `Closes #\d+`（不区分大小写）。

6. **规则 6：正文长度区间（`min_problem_chars` .. `max_problem_chars`）**
   - 对 `problem_statement.strip()` 计算字符数；
   - 低于 `min_problem_chars`（默认 `150`）通常为欠定义一句话（如 `"Implement CSRF protection"`）；高于 `max_problem_chars`（默认 `2500`，可按需放宽至 `4000`）通常包含大段模板 Checklist、日志或完整代码粘贴。

7. **规则 7：排除代码块中直接贴出目标函数定义体（`exclude_pasted_target_def`）**
   - 提取 `problem_statement` 中所有 Markdown 代码围栏 ```` ```...``` ```` 内的文本；
   - 若围栏代码内出现任一 `prod_edit_functions` 目标短名（长度 ≥ 4）的 `def <name>` 定义，则判定为直接贴出目标源码并剔除。

8. **规则 8：可选仓库白名单与单仓上限（`allowed_repos`、`max_per_repo`）**
   - 默认不启用（先完整保留所有有效候选）；需要聚焦头部大仓或控制索引数量时，可修改顶部 `ALLOWED_REPOS` 或 `MAX_PER_REPO`（按 `instance_id` 确定性排序截断）。

### 4.3 560 条真实数据的漏斗校准实测

已在 2026-12-10 对全量 560 条 `czlll/Loc-Bench_V1` 实测上述默认门槛，留存漏斗如下：

| 漏斗阶段 | 留存条数 | 涉及仓库数 | 类别分布 |
| :--- | :---: | :---: | :--- |
| 0. `Loc-Bench_V1` 全量原始数据 | 560 | 165 | Perf 139 / Feature 150 / Bug 242 / Sec 29 |
| 1. `category ∈ {Feature Request, Performance Issue}` | 289 | 112 | Perf 139 / Feature 150 |
| 2. 生产 `.py` 文件数 `>= 2` | 81 | 59 | Perf 57 / Feature 24 |
| 3. 生产 `edit_functions >= 2` | 72 | 55 | Perf 55 / Feature 17 |
| 4. 无 Traceback | 70 | 54 | Perf 53 / Feature 17 |
| 5. 非 PR 摘要 | 65 | 53 | Perf 52 / Feature 13 |
| 6. 正文长度 `150..2500` 字符 | 54 | 45 | Perf 43 / Feature 11 |
| **7. 未在代码块贴出目标 `def` 定义（默认最终输出）** | **53** | **45** | **Perf 43 / Feature 10** |

> 备选放宽对照（均只需修改顶部常量即可离线重跑切换）：
> - 若将 `MAX_PROBLEM_CHARS` 放宽至 `4000`：**60 条**（51 仓：Perf 49 / Feature 11）；
> - 若将 `MIN_PROD_FILES` 放宽至 `1`（保留单文件多函数 `edit_functions >= 2`，长度 `150..4000`）：**123 条**（73 仓：Perf 78 / Feature 45）。

### 4.4 软诊断标签（只标注不硬删，服务下一阶段讨论）

对每条通过硬过滤的有效样本，自动计算并写入 `derived.diagnostics`，便于下一步人工挑选、分级或决定是否需要清洗：
- `prod_py_files: list[str]` — 提取出的纯生产 `.py` 文件列表；
- `non_prod_patch_files: list[str]` — 原 patch 中被剔除的非生产/非 `.py` 文件（便于审计）；
- `prod_dir_count: int` — 生产 `.py` 文件跨越的不同目录数；
- `prod_edit_functions: list[str]` — 落在生产 `.py` 文件内的 `edit_functions`；
- `prod_added_functions: list[str]` — 落在生产 `.py` 文件内的 `added_functions`；
- `problem_char_count: int` — 正文字符数；
- `has_code_fence: bool` — 正文是否含代码围栏；
- `has_file_stem_overlap: bool` — 正文是否直接提及任一生产 `.py` 文件的非泛化 stem（长度 ≥ 4，排除 `init`/`main`/`base`/`utils`/`core`/`api`/`views`/`models`）；
- `leaked_symbol_names: list[str]` — 正文中直接出现的目标函数/方法短名（长度 ≥ 5，排除通用词如 `__init__`/`setup`/`update`/`parse`/`validate`/`handle`）。

---

## 5. 输出 JSON 文件契约（`outputs/locbench/locbench_v1_filtered.json`）

输出为单个结构清晰、UTF-8 编码、可读缩进的 JSON 文件，同时完整保留每条通过样本的原始记录字段：

```json
{
  "schema_version": "locbench-filtered:1",
  "generated_at": "2026-12-10T12:05:00+00:00",
  "source": {
    "dataset": "czlll/Loc-Bench_V1",
    "config": "default",
    "split": "test",
    "raw_path": "outputs/locbench/locbench_v1_raw.json",
    "raw_sha256": "<sha256-of-raw-file>",
    "total_raw_rows": 560
  },
  "filter_config": {
    "categories": ["Feature Request", "Performance Issue"],
    "min_prod_files": 2,
    "min_edit_functions": 2,
    "min_prod_dirs": 1,
    "exclude_traceback": true,
    "exclude_pr_summary": true,
    "min_problem_chars": 150,
    "max_problem_chars": 2500,
    "exclude_pasted_target_def": true,
    "allowed_repos": [],
    "max_per_repo": 0
  },
  "summary": {
    "total_raw_rows": 560,
    "kept_count": 53,
    "rejected_count": 507,
    "unique_repos": 45,
    "category_counts": {
      "Performance Issue": 43,
      "Feature Request": 10
    },
    "repo_counts": {
      "UXARRAY/uxarray": 3,
      "modin-project/modin": 3,
      "pandas-dev/pandas": 3
    },
    "funnel": [
      {"stage": "raw_total", "remaining": 560},
      {"stage": "category", "remaining": 289},
      {"stage": "min_prod_files", "remaining": 81},
      {"stage": "min_edit_functions", "remaining": 72},
      {"stage": "exclude_traceback", "remaining": 70},
      {"stage": "exclude_pr_summary", "remaining": 65},
      {"stage": "problem_length", "remaining": 54},
      {"stage": "exclude_pasted_target_def", "remaining": 53}
    ],
    "rejection_reasons": {
      "category": 271,
      "min_prod_files": 208,
      "min_edit_functions": 9,
      "exclude_traceback": 2,
      "exclude_pr_summary": 5,
      "problem_length": 11,
      "exclude_pasted_target_def": 1
    }
  },
  "cases": [
    {
      "instance_id": "pandas-dev__pandas-29944",
      "repo": "pandas-dev/pandas",
      "base_commit": "...",
      "category": "Feature Request",
      "problem_statement": "...",
      "raw": { "...完整保留 Loc-Bench_V1 原始全部字段..." },
      "derived": {
        "prod_py_files": [
          "pandas/plotting/_core.py",
          "pandas/plotting/_matplotlib/core.py"
        ],
        "non_prod_patch_files": [],
        "prod_dir_count": 2,
        "prod_edit_functions": [
          "pandas/plotting/_matplotlib/core.py:MPLPlot.__init__",
          "pandas/plotting/_matplotlib/core.py:MPLPlot._setup_subplots",
          "pandas/plotting/_matplotlib/core.py:MPLPlot._get_ax"
        ],
        "prod_added_functions": [],
        "diagnostics": {
          "problem_char_count": 417,
          "has_code_fence": false,
          "has_file_stem_overlap": false,
          "leaked_symbol_names": []
        }
      }
    }
  ]
}
```

- 可选 `REJECTED_OUTPUT`（设为空字符串 `""` 或 `None` 时不输出）：将全部被过滤样本的轻量审计清单（`instance_id`、`repo`、`category`、`rejected_by`、`prod_py_files_count`、`prod_edit_functions_count`、`problem_char_count`）单独输出，方便人工抽检是否存在规则误杀。

---

## 6. 手动入口脚本参数区设计（`scripts/prepare_locbench.py`）

与 `scripts/evaluation.py`、`scripts/prepare_taskflow_traces.py` 保持一致，所有可调参数集中在文件顶部并写清注释，修改后直接运行 `python scripts/prepare_locbench.py`：

```python
# 手动编辑以下顶部参数后直接运行 `python scripts/prepare_locbench.py`。
# 相对路径统一相对仓库根目录解析，不写单机绝对路径。
DATASET = "czlll/Loc-Bench_V1"                      # Hugging Face 数据集 ID
DATASET_CONFIG = "default"                          # 数据集 config 名
SPLIT = "test"                                      # 数据集 split（全量 560 条）
RAW_PATH = "outputs/locbench/locbench_v1_raw.json"  # 原始数据缓存路径；已存在则默认复用
OVERWRITE_RAW = False                               # True 时忽略本地缓存强制重新下载
OUTPUT = "outputs/locbench/locbench_v1_filtered.json"   # 过滤后的原始有效 case JSON 输出
REJECTED_OUTPUT = "outputs/locbench/locbench_v1_rejected.json"  # 留空 "" 则不输出被拒清单

# 基础过滤门槛（注入 evaluation.trace_adapters.locbench.LocBenchFilterConfig）
CATEGORIES = ("Feature Request", "Performance Issue")  # 保留类别（默认剔除单文件 Bug 与欠定义 Security）
MIN_PROD_FILES = 2                                     # 生产 .py 变更文件数下限（改为 1 可放宽单文件多函数）
MIN_EDIT_FUNCTIONS = 2                                 # 落在生产 .py 内的 edit_functions 数量下限
MIN_PROD_DIRS = 1                                      # 生产 .py 跨越目录数下限（2 以上强制跨目录）
EXCLUDE_TRACEBACK = True                               # True 剔除含 Traceback / 报错行号栈的 Issue
EXCLUDE_PR_SUMMARY = True                              # True 剔除 [MRG]/[WIP]/PR 模板类剧透 Issue
MIN_PROBLEM_CHARS = 150                                # 正文最小字符数（剔除欠定义一句话）
MAX_PROBLEM_CHARS = 2500                               # 正文最大字符数（可放宽至 4000 保留偏长需求）
EXCLUDE_PASTED_TARGET_DEF = True                       # True 剔除代码块内直接贴出目标 def 定义体的 Issue
ALLOWED_REPOS: tuple[str, ...] = ()                    # 仓库白名单，空元组表示不限仓库
MAX_PER_REPO = 0                                       # 单仓库最多保留条数，0 表示不限
```

---

## 7. 测试与验收计划

1. **纯离线单测（`tests/unit/evaluation/test_locbench.py`）**：
   - 分页下载聚合、空页停止、原子写入以及本地 `raw_path` 存在时跳过网络请求（`overwrite=True` 时强制重下）；
   - 7 条过滤规则的逐条正反例：
     - 类别过滤；
     - 生产 `.py` 提取（正确剔除 `tests/`、`test_*.py`、`docs/`、`examples/`、`asv_bench/`、`setup.py`、`.pyx`/`.rst`/`.yml`）；
     - `prod_edit_functions` 仅统计落在生产 `.py` 中的函数；
     - Traceback 拦截、PR 摘要拦截、正文长度上下限、代码块 `def <target>` 剧透拦截（普通 prose 提及不误杀）；
   - 软诊断标签准确性（`has_file_stem_overlap`、`leaked_symbol_names`、`prod_dir_count`）；
   - 漏斗守恒断言：`summary["kept_count"] + summary["rejected_count"] == summary["total_raw_rows"]`、`sum(rejection_reasons.values()) == rejected_count`；
   - 手动入口脚本 `scripts/prepare_locbench.py` 顶部参数透传与非法参数（负数 / `min > max` / `bool`）抛 `ValueError`；
2. **仓库门禁**：
   - `conda run -n codesearch pytest tests/unit/evaluation/test_locbench.py tests/contract/test_ql_isolation.py -q`
   - `conda run -n codesearch ruff check .` 与 `conda run -n codesearch ruff format --check .`
3. **真实端到端干跑验收**：
   - 运行 `python scripts/prepare_locbench.py` 生成 `outputs/locbench/locbench_v1_raw.json`、`outputs/locbench/locbench_v1_filtered.json` 与 `outputs/locbench/locbench_v1_rejected.json`（不提交 `outputs/` 产物），核对 560 → 53 漏斗并抽检有效 case，进入下一阶段“如何处理这些有效 case”的讨论。

## 8. 实施与实际验收（2026-12-11）

- 已实现下载/加载、统一生产路径判定、过滤与诊断、原子导出，以及顶部参数手动入口。`codesense/ql/` 无改动，未调用 LLM、克隆仓库或生成评估答案。
- 真实下载 560 条；漏斗为 **560 → 289 → 81 → 72 → 70 → 65 → 54 → 53**，与设计校准一致。保留 **45 个仓库**，其中 `Performance Issue` 43 条、`Feature Request` 10 条；被拒 507 条，每条只记录首个拒绝原因。
- Raw SHA-256：`360706426c3a89674d818bba59d4e8302818a89060cbd98d48185376258ed2dc`。重复运行确认 raw 字节不变；通过注入遇到请求即报错的 opener 验证零网络复用，逐条核对保留 case 的 `raw` 与原始记录完全一致。
- 三份 JSON 均写入已忽略的 `outputs/locbench/`。被拒清单用于可选误杀抽检，**不是人工填写或审核后才运行的生产步骤**。
- 实施细化：PR/WIP/MRG 的非括号标题标记要求词边界，避免误杀 `Provide`/`Prevent`/`Problem`；服务器声明总行数但提前返回空页、总行数变化或单元格被截断时拒绝落盘，防止保存不完整的 raw 缓存；输出路径互异校验先于下载，避免覆盖原始输入。
- 独立代码审查后补强：下载时在发布缓存前校验必备字段，响应提供 `row_idx` 时逐条核对连续偏移，拒绝重复页或跳页并保留旧缓存；JSONL 只按 LF 分行，保留字符串内部的 Unicode 行分隔符。
- 验证：64 项 LocBench 离线测试、4 项 QL 隔离检查及全仓 Ruff lint/format 通过。全仓 pytest 中另有 4 项非本次改动文件的失败（CodeGraph 0.3 秒超时测试、三项手动入口默认路径断言）；本轮保持现有调试参数与检索评测实现不变。
