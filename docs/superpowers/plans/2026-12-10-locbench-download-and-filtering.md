# `Loc-Bench_V1` 原始数据下载与基础过滤实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. 配套设计文档见 [2026-12-10-locbench-download-and-filtering-design.md](../specs/2026-12-10-locbench-download-and-filtering-design.md)。未获用户授权前不自动提交或推送。

**Goal:** 为 `czlll/Loc-Bench_V1` 建立可复现的原始数据下载与确定性基础过滤流水线：
1. 在 `evaluation/trace_adapters/locbench.py` 实现零重依赖的分页原始数据下载（原子落盘 `locbench-raw:1`）、多格式本地原始文件加载复用、以及严格参数校验的 `LocBenchFilterConfig`；
2. 复用 `codesense.lang.paths.accepts_python_path` / `is_test_source` 实现生产 `.py` 文件与 `edit_functions` 提取，完成 7 级确定性过滤漏斗（类别、生产 `.py` 文件数、生产 `edit_functions` 数、无 Traceback、非 PR 摘要、正文长度区间、代码块未贴出目标 `def` 定义）及可选仓库白名单/单仓上限，并为保留样本附加只标注不硬删的软诊断标签；
3. 输出带完整 `raw` 字段、`derived` 生产信息与诊断、`funnel` / `rejection_reasons` 统计及 `raw_sha256` 追溯的 `locbench-filtered:1` JSON 文件（支持可选 `REJECTED_OUTPUT` 误杀抽检清单）；
4. 提供零业务逻辑的薄手动入口脚本 `scripts/prepare_locbench.py`，顶部集中定义带注释的可编辑参数（与 `scripts/evaluation.py`、`scripts/prepare_taskflow_traces.py` 风格一致），运行时显式注入 `LocBenchFilterConfig` 与 `prepare_locbench_dataset()`；
5. 通过纯离线单元测试、QL 隔离门禁、Ruff 检查，并在真实 560 条 `Loc-Bench_V1` 数据上完成端到端生成核验（产物写入 gitignored `outputs/locbench/`）。

**Architecture:** 严格遵守 `ARCHITECTURE.md` 与 `AGENTS.md`：`codesense/ql/` 零改动且保持纯标准库（由 `tests/contract/test_ql_isolation.py` 强制门禁）；下载、校验与过滤业务逻辑收敛在 `evaluation/trace_adapters/locbench.py`（与 `open_swe_pairs.py`、`open_swe_traces.py`、`taskflow.py` 对齐）；`scripts/prepare_locbench.py` 仅放顶部手改参数与转发调用；本阶段不做 LLM 改写、仓库克隆、索引构建或评估 `answer` 格式转换。

**Tech Stack:** Python >=3.10（conda `codesearch`）、标准库 `urllib.request`/`json`/`re`/`hashlib`/`dataclasses`/`pathlib`、`pytest`、`ruff`。

---

## Global Constraints

- 运行测试与检查前激活 conda 环境 `codesearch`（如 `conda run -n codesearch ...`）。
- `codesense/ql/` 不做任何修改；完成后必须通过 `pytest tests/contract/test_ql_isolation.py`。
- 模块顶层只放定义，不执行读盘、发请求或 `print`。
- 所有过滤门槛、路径、仓库白名单均经入口脚本顶部常量 → `LocBenchFilterConfig` / 函数参数注入，不在业务逻辑里写死绝对路径或不可覆盖的魔法数。
- 下载写盘采用「同目录临时文件 + `Path.replace()`」原子替换，避免中断留下半截损坏缓存；默认存在 raw 缓存即复用，仅当 `OVERWRITE_RAW = True` 时覆盖重下。
- 单元测试 100% 离线执行（通过注入 `opener` / 构造本地 JSON/JSONL fixture 测下载与加载，严禁在单测中访问外网）。
- 严格 TDD：每个 Task 先写失败测试并运行确认失败，再做最小实现直至绿灯；全部完成后执行 `ruff check .`、`ruff format --check .` 及相关测试。
- 不提交 `outputs/` 产物；仅在全部验收通过且获授权后更新 `CHANGELOG.md`；不自动 commit 或 push。

---

## 文件与职责清单

| 文件 | 操作与职责 |
| :--- | :--- |
| `evaluation/trace_adapters/locbench.py` | **新建**：`RAW_SCHEMA_VERSION`（`"locbench-raw:1"`）、`FILTERED_SCHEMA_VERSION`（`"locbench-filtered:1"`）、`DEFAULT_DATASET`（`"czlll/Loc-Bench_V1"`）、`DEFAULT_SPLIT`（`"test"`）、`DEFAULT_ENDPOINT`、`LocBenchFilterConfig`、`download_locbench_raw()`、`load_locbench_raw()`、`extract_patch_files()`、`is_prod_python_path()`、`filter_locbench_records()`、`prepare_locbench_dataset()`。 |
| `scripts/prepare_locbench.py` | **新建**：薄手动入口脚本（无 `argparse`），顶部集中定义带注释的可编辑参数并调用 `prepare_locbench_dataset()`，打印漏斗摘要与输出路径。 |
| `tests/unit/evaluation/test_locbench.py` | **新建**：纯离线单测，覆盖 `LocBenchFilterConfig` 校验、分页下载/重试/原子写/本地复用、多格式加载、生产 `.py` 判定、7 级过滤正反例、软诊断标签、漏斗守恒、被拒清单导出与脚本顶部参数透传。 |

依赖顺序：`Task 1 → Task 2 → Task 3 → Task 4 → Task 5`。

---

## Task 1：配置模型、分页下载与本地多格式加载

**Files:**
- Create: `evaluation/trace_adapters/locbench.py`, `tests/unit/evaluation/test_locbench.py`

**Interfaces & Exact Semantics:**
- `LocBenchFilterConfig`（`frozen=True, slots=True`）：
  - `categories: tuple[str, ...] = ("Feature Request", "Performance Issue")`
  - `min_prod_files: int = 2`
  - `min_edit_functions: int = 2`
  - `min_prod_dirs: int = 1`
  - `exclude_traceback: bool = True`
  - `exclude_pr_summary: bool = True`
  - `min_problem_chars: int = 150`
  - `max_problem_chars: int = 2500`
  - `exclude_pasted_target_def: bool = True`
  - `allowed_repos: tuple[str, ...] = ()`
  - `max_per_repo: int = 0`
  - `__post_init__` 强校验：所有整数字段禁止 `bool` 且必须 `>= 0`；布尔字段必须为 `bool`；`categories` 去空白后非空；`min_problem_chars <= max_problem_chars`。
- `download_locbench_raw(raw_path, *, dataset=DEFAULT_DATASET, config_name="default", split=DEFAULT_SPLIT, endpoint=DEFAULT_ENDPOINT, page_size=100, timeout=30.0, max_retries=3, overwrite=False, opener=None) -> Path`：
  - 若 `raw_path.is_file()` 且 `not overwrite`：直接返回 `raw_path`，不调用 `opener`；
  - 否则循环分页请求 `{endpoint}?dataset=...&config=...&split=...&offset=...&length=...`（支持 `urllib.parse.urlencode` 编码与 `max_retries` 有限重试）；从每页 `rows[i]["row"]` 解包记录，遇到空页或达到 `num_rows_total` 时停止；
  - 组装 `locbench-raw:1` 顶层对象，经同目录临时文件原子 `replace` 写入 `raw_path`。
- `load_locbench_raw(raw_path: Path) -> tuple[list[dict[str, object]], dict[str, object]]`：
  - 返回 `(rows, source_meta)`；
  - 兼容 3 种本地原始输入形态：
    1. `locbench-raw:1` 或含 `"rows"` / `"cases"` 列表的 JSON 对象；
    2. 顶层 JSON 数组 `[...]`；
    3. 逐行 JSONL 文件；
  - 校验每条记录包含必备字段 `instance_id`、`repo`、`base_commit`、`patch`、`problem_statement`、`category`、`edit_functions`（缺失或类型错误抛 `ValueError`，指明行号/索引）；
  - 计算 `raw_sha256`（对 `raw_path` 原始字节做 SHA-256）并写入 `source_meta`。

- [x] **Step 1: 写失败测试。** 创建 `tests/unit/evaluation/test_locbench.py`：
  - `test_filter_config_validates_types_and_bounds`（验证负数、`bool` 充当整数、`min_problem_chars > max_problem_chars`、空 `categories` 均抛 `ValueError`）；
  - `test_download_locbench_raw_paginates_writes_atomically_and_reuses_cache`（注入 fake `opener` 返回 2 页共 3 条，验证生成 `locbench-raw:1`；二次调用 `overwrite=False` 不再调用 `opener`；`overwrite=True` 触发重下）；
  - `test_load_locbench_raw_accepts_wrapped_json_list_and_jsonl_and_computes_sha256`；
  - `test_load_locbench_raw_rejects_missing_required_fields`。
- [x] **Step 2: 运行确认失败。** `conda run -n codesearch pytest tests/unit/evaluation/test_locbench.py -q`。
- [x] **Step 3: 最小实现。** 在 `evaluation/trace_adapters/locbench.py` 实现 `LocBenchFilterConfig`、`download_locbench_raw`、`load_locbench_raw`。
- [x] **Step 4: 验证绿灯。** `conda run -n codesearch pytest tests/unit/evaluation/test_locbench.py -q`。

---

## Task 2：生产 `.py` 提取、7 级过滤漏斗与软诊断标签

**Files:**
- Modify: `evaluation/trace_adapters/locbench.py`, `tests/unit/evaluation/test_locbench.py`

**Interfaces & Exact Semantics:**
- `extract_patch_files(patch: str) -> list[str]`：
  - 单遍扫描 unified diff 行，解析 `+++ b/<path>`（规范化反斜杠与 `./` 前缀，忽略 `/dev/null`，保序去重）。
- `is_prod_python_path(path: str) -> bool`：
  - 规范化路径后调用 `codesense.lang.paths.accepts_python_path(normalized)`（自动要求 `.py` 后缀、排除 `is_test_source` 与 `_PYTHON_IGNORED_DIRS`）；
  - 额外排除非生产辅助目录段 `{"docs", "doc", "examples", "example", "benchmarks", "benchmark", "asv_bench", ".github", "testing"}` 以及文件名 `"setup.py"`。
- `extract_prod_functions(raw_functions: Sequence[object], prod_files: set[str]) -> list[str]`：
  - 解析 `path:QualName`，规范化路径后仅保留属于 `prod_files` 的条目，保序去重。
- 7 级确定性串行过滤（在 `filter_locbench_records(rows, config)` 中实现，每条样本只记录**首个**未通过的 `rejected_by` 原因，同时精确维护逐级 `funnel` 剩余计数）：
  1. `category`：`row["category"] in set(config.categories)`
  2. `min_prod_files`：`len(prod_py_files) >= config.min_prod_files` 且 `prod_dir_count >= config.min_prod_dirs`（若 `min_prod_dirs` 不足单独记为 `min_prod_dirs` 便于排查）
  3. `min_edit_functions`：`len(prod_edit_functions) >= config.min_edit_functions`
  4. `exclude_traceback`：当开启时，正则匹配 `Traceback \(most recent call last\)|File "[^"]+", line \d+` 则拒绝
  5. `exclude_pr_summary`：当开启时，首行匹配 `^\[?(?:MRG|WIP|PR)\]?`（忽略大小写）或正文匹配 `####\s*What does this implement/fix\?|####\s*Reference Issue|(?:Fixes|Closes)\s+#\d+`（忽略大小写）则拒绝
  6. `problem_length`：`config.min_problem_chars <= len(problem_statement.strip()) <= config.max_problem_chars`
  7. `exclude_pasted_target_def`：当开启时，仅提取 Markdown 代码围栏 ```` ```...``` ```` 内文本，检查是否存在任一 `prod_edit_functions` 目标短名（长度 ≥ 4）的 `\bdef\s+<name>\b` 定义
  8. 可选仓库过滤（仅当配置非空/非 0 时计入漏斗）：`allowed_repos`（不在白名单记 `allowed_repos`）与 `max_per_repo`（按 `instance_id` 确定性排序后超出每仓上限记 `max_per_repo`）。
- 软诊断标签（写入 `derived["diagnostics"]`，不作硬删除）：
  - `problem_char_count: int`
  - `has_code_fence: bool`
  - `has_file_stem_overlap: bool`（任一 `prod_py_files` 文件名 stem 长度 ≥ 4 且非泛词 `{"init", "__init__", "main", "base", "utils", "core", "api", "views", "models"}` 以不区分大小写子串出现在 `problem_statement`）
  - `leaked_symbol_names: list[str]`（`prod_edit_functions` 中短名长度 ≥ 5 且非泛词 `{"__init__", "__str__", "__repr__", "__iter__", "setup", "update", "parse", "render", "validate", "handle"}` 以完整词边界出现在 `problem_statement` 中，排序去重）。
- 漏斗不变量：
  - `kept_count + rejected_count == total_raw_rows`
  - `sum(rejection_reasons.values()) == rejected_count`
  - `funnel[0]["remaining"] == total_raw_rows` 且 `funnel[-1]["remaining"] == kept_count`。

- [x] **Step 1: 写失败测试。** 在 `tests/unit/evaluation/test_locbench.py` 新增：
  - `test_is_prod_python_path_excludes_tests_docs_benchmarks_and_non_python`（覆盖 `tests/a.py`、`pkg/test_a.py`、`docs/conf.py`、`asv_bench/b.py`、`examples/e.py`、`setup.py`、`pkg/a.pyx`、`pkg/a.rst`、`pkg/core.py`）；
  - `test_filter_locbench_records_enforces_each_stage_and_records_first_reason`（构造 1 条通过样本 + 针对 7 条规则 + `allowed_repos` + `max_per_repo` 的逐条反例，验证各自被精确标为对应 `rejected_by`，且漏斗守恒）；
  - `test_pasted_target_def_ignores_plain_prose_and_catches_code_fence_def`（正文散文提到 `def foo` 或仅提到函数名不误杀，代码围栏里贴 `def target_func(` 才拦截）；
  - `test_diagnostics_compute_file_stem_overlap_leaked_symbols_and_dir_count`（验证软诊断只标注不删样本，且 `raw` 原始字段完整保留）。
- [x] **Step 2: 运行确认失败。** `conda run -n codesearch pytest tests/unit/evaluation/test_locbench.py -q`。
- [x] **Step 3: 最小实现。** 在 `evaluation/trace_adapters/locbench.py` 实现路径/函数解析、过滤漏斗与诊断标注。
- [x] **Step 4: 验证绿灯。** `conda run -n codesearch pytest tests/unit/evaluation/test_locbench.py -q`。

---

## Task 3：端到端编排与 `locbench-filtered:1` 落盘

**Files:**
- Modify: `evaluation/trace_adapters/locbench.py`, `tests/unit/evaluation/test_locbench.py`

**Interfaces & Exact Semantics:**
- `prepare_locbench_dataset(*, raw_path: Path, output_path: Path, filter_config: LocBenchFilterConfig, rejected_output_path: Path | None = None, dataset: str = DEFAULT_DATASET, config_name: str = "default", split: str = DEFAULT_SPLIT, endpoint: str = DEFAULT_ENDPOINT, page_size: int = 100, timeout: float = 30.0, max_retries: int = 3, overwrite_raw: bool = False, opener: object | None = None) -> dict[str, object]`：
  - 先确保 `raw_path` 就绪（若不存在或 `overwrite_raw=True` 则调用 `download_locbench_raw`）；
  - 调用 `load_locbench_raw(raw_path)` 与 `filter_locbench_records(rows, filter_config)`；
  - 组装符合设计文档 §5 的 `locbench-filtered:1` 顶层字典（含 `schema_version`、`generated_at`、`source`（含 `raw_path`、`raw_sha256`、`total_raw_rows`）、`filter_config`、`summary`、`cases`），原子写入 `output_path`；
  - 若提供 `rejected_output_path`，原子写入精简被拒清单（`schema_version: "locbench-rejected:1"`、`source`、`filter_config`、`rejected_count`、`rejected` 列表，每项含 `instance_id`、`repo`、`category`、`rejected_by`、`prod_py_files_count`、`prod_edit_functions_count`、`problem_char_count`）；
  - 返回 `summary` 字典供 CLI 展示。

- [x] **Step 1: 写失败测试。** 在 `tests/unit/evaluation/test_locbench.py` 新增：
  - `test_prepare_locbench_dataset_writes_filtered_and_rejected_json_with_sha256`（验证端到端写盘、`schema_version == "locbench-filtered:1"`、`raw_sha256` 非空且与 raw 文件一致、每条 `case["raw"]` 保留完整原始字段、`rejected_output_path` 准确落盘）。
- [x] **Step 2: 运行确认失败。** `conda run -n codesearch pytest tests/unit/evaluation/test_locbench.py -q`。
- [x] **Step 3: 最小实现。** 在 `evaluation/trace_adapters/locbench.py` 实现 `prepare_locbench_dataset()`。
- [x] **Step 4: 验证绿灯。** `conda run -n codesearch pytest tests/unit/evaluation/test_locbench.py -q`。

---

## Task 4：薄手动入口脚本（`scripts/prepare_locbench.py`）

**Files:**
- Create: `scripts/prepare_locbench.py`
- Modify: `tests/unit/evaluation/test_locbench.py`

**Interfaces & Exact Semantics:**
- `scripts/prepare_locbench.py` 仿 `scripts/prepare_taskflow_traces.py` / `scripts/evaluation.py` 风格，**无 `argparse`、不写任何业务逻辑**：
  - 顶部集中定义带清晰中文注释的可编辑参数（相对路径统一相对 `_ROOT` 仓库根目录解析）：
    - `DATASET = "czlll/Loc-Bench_V1"`、`DATASET_CONFIG = "default"`、`SPLIT = "test"`
    - `RAW_PATH = "outputs/locbench/locbench_v1_raw.json"`、`OVERWRITE_RAW = False`
    - `OUTPUT = "outputs/locbench/locbench_v1_filtered.json"`
    - `REJECTED_OUTPUT = "outputs/locbench/locbench_v1_rejected.json"`（设为空字符串 `""` 时不写被拒清单）
    - `CATEGORIES = ("Feature Request", "Performance Issue")`
    - `MIN_PROD_FILES = 2`、`MIN_EDIT_FUNCTIONS = 2`、`MIN_PROD_DIRS = 1`
    - `EXCLUDE_TRACEBACK = True`、`EXCLUDE_PR_SUMMARY = True`
    - `MIN_PROBLEM_CHARS = 150`、`MAX_PROBLEM_CHARS = 2500`
    - `EXCLUDE_PASTED_TARGET_DEF = True`
    - `ALLOWED_REPOS: tuple[str, ...] = ()`、`MAX_PER_REPO = 0`
  - `main() -> int` 将上述顶部参数组装为 `LocBenchFilterConfig` 并调用 `prepare_locbench_dataset(...)`，打印可读漏斗摘要、类别/仓库分布与输出路径，返回退出码 `0`。

- [x] **Step 1: 写失败测试。** 在 `tests/unit/evaluation/test_locbench.py` 新增：
  - `test_prepare_locbench_script_forwards_top_level_parameters_offline`（通过 `importlib` 加载 `scripts/prepare_locbench.py`，`monkeypatch` 顶部参数指向 `tmp_path` 本地 fixture 并覆写 `MAX_PROBLEM_CHARS`、`MIN_PROD_FILES`、`EXCLUDE_TRACEBACK`、`ALLOWED_REPOS`、`REJECTED_OUTPUT`，调用 `module.main()` 验证全部参数正确透传并落盘）。
- [x] **Step 2: 运行确认失败。** `conda run -n codesearch pytest tests/unit/evaluation/test_locbench.py -q`。
- [x] **Step 3: 最小实现。** 创建 `scripts/prepare_locbench.py`。
- [x] **Step 4: 验证绿灯。** `conda run -n codesearch pytest tests/unit/evaluation/test_locbench.py -q`。

---

## Task 5：门禁验证、真实 560 条干跑验收与文档同步

**Files:**
- Modify: `docs/superpowers/specs/2026-12-10-locbench-download-and-filtering-design.md`（更新状态为“已实现并完成 560 条干跑验收”）
- Modify: `CHANGELOG.md`（完整实现并通过全部门禁后追加条目）

- [x] **Step 1: 运行单测与 QL 隔离门禁。**
  ```bash
  conda run -n codesearch pytest tests/unit/evaluation/test_locbench.py tests/contract/test_ql_isolation.py -q
  ```
- [x] **Step 2: 运行 Ruff Lint 与格式门禁。**
  ```bash
  conda run -n codesearch ruff check evaluation/trace_adapters/locbench.py scripts/prepare_locbench.py tests/unit/evaluation/test_locbench.py
  conda run -n codesearch ruff format --check evaluation/trace_adapters/locbench.py scripts/prepare_locbench.py tests/unit/evaluation/test_locbench.py
  ```
- [x] **Step 3: 真实端到端干跑验收（产出写入 gitignored `outputs/locbench/`）。**
  ```bash
  conda run -n codesearch python scripts/prepare_locbench.py
  ```
  核对：
  - `outputs/locbench/locbench_v1_raw.json` 含 560 条原始样本；
  - `outputs/locbench/locbench_v1_filtered.json` 漏斗结果与设计校准一致（560 → 289 → 81 → 72 → 70 → 65 → 54 → ~53 条，注意复用 `accepts_python_path` 后如排除 `vendor/` 等目录有微调需据实核对记录）；
  - 再次运行同一命令确认复用本地 raw 缓存且零网络请求。
- [x] **Step 4: 更新设计文档状态与 `CHANGELOG.md`**；确认 `git status` 未追踪任何 `outputs/` 产物，不自动 commit 或 push。

### 实施记录（2026-12-11）

- Task 1–4 均按 RED → GREEN 实现；独立审查后增加缓存发布前校验、分页 `row_idx` 连续性与 Unicode JSONL 回归测试，三项均先复现失败再修复。
- LocBench 离线测试 **64 项**、QL 隔离 **4 项**通过；`ruff check .` 与 `ruff format --check .` 通过。
- 真实漏斗 **560 → 289 → 81 → 72 → 70 → 65 → 54 → 53**，与校准完全一致；原始字段逐条保留，注入禁用网络的 opener 后再次运行成功且 raw SHA-256 不变。默认手动入口已运行两次。
- 全仓 pytest 另行运行并据实记录：沙箱内因本地端口限制等出现 17 项失败；允许端口后最终为 **2188 通过、4 失败、118 deselected**。4 项分别为 CodeGraph 的 0.3 秒超时测试及三项既有手动入口默认路径断言。相关实现与测试未被本次修改；保留现有调试参数，不扩大本轮修改范围。
- 数据产物仅在 gitignored `outputs/locbench/`；未提交或推送。
