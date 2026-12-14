# P0 设计规范：Python 符号身份统一解析、离线 Rescore 与 CodeGraph 源码范围对齐（Rev.2）

**日期**：2026-12-12  
**状态**：Rev.2（已采纳 P0-1～P0-4 审核意见，待终审）  
**所属阶段**：P0（零 LLM 成本，所有后续 P1 / P2 / P3 评测的前置基石）  
**前置文档**：Loc-Bench 三方首轮对比审计（CodeSense / Claude Code / CodeGraph）

---

## 1. 背景与问题定义

在首轮 Loc-Bench（45 题，三方共同完成 42 题）对比中，发现了两处直接影响评测结论公平性与准确性的基础设施偏差：

1. **Python 方法限定名不一致导致 baseline 函数级指标系统性低估**
   * [retrieval_metrics.py](../../../evaluation/retrieval_metrics.py) 的 `_hit_lexical_name()` 对 `.py` 文件严格执行限定名匹配（`ClassName.method`）。
   * Loc-Bench 共同成功 42 题的 181 个 Gold Function 中，有 **117 个（64.64%）** 是带类前缀的方法。
   * CodeSense 索引在每条命中中原生填充了 `qualified_name` 与 `container`；而 Claude Code（258 条 method 中 209 条缺类前缀）和 CodeGraph（322 条 method 全部缺类前缀）仅返回裸方法名 + 文件路径 + 行号。
   * 离线 AST 复算证实：在不修改任何模型输出的前提下，仅对文件/方法名/定义行唯一匹配的命中补齐限定名，Claude Function Recall@20 即从 **33.64% → 56.09%**（允许装饰器行匹配可达 **57.28%**），CodeGraph 从 **6.21% → 13.55%**。

2. **CodeGraph 搜索范围混入测试代码，造成候选预算不对齐**
   * CodeSense 建索引阶段与 Claude 快照阶段均通过 `SourceScope` / `is_test_source()` 排除了测试代码，返回结果中测试代码占比为 **0%**；
   * CodeGraph 当前直接在完整 Git 检出目录建索引，840 条返回命中中有 **108 条（12.86%）** 为测试代码（涉及 29 个 query），挤占了 Top-20 预算。

**本 Spec 的目标**：在 **零 LLM 调用成本、零破坏现有评分语义、不覆盖历史原始报告、不破坏既有 CodeGraph native 缓存** 的前提下，一次性补齐以下三项能力：
1. 统一的、保守分级的 Python Hit AST 身份解析模块（`evaluation/hit_identity.py`）；
2. 独立离线 Rescore 引擎与手动脚本（`evaluation/rescore.py` + `scripts/rescore_report.py`），并将同一解析逻辑接入 Claude / CodeGraph 在线评估链路；
3. CodeGraph 双模式范围对照（保留兼容历史缓存的 `codegraph-native`，新增索引期隔离测试文件与独立 metadata 的 `codegraph-aligned`），同时支持固定 4 个评估切片的统一汇总输出。

---

## 2. 非目标（Out of Scope）

* **不放宽评分契约**：[retrieval_metrics.py](../../../evaluation/retrieval_metrics.py) 继续保持 Python 严格限定名匹配，**绝不退化为短方法名模糊匹配**。
* **不匹配函数体内部行号**：只匹配 `def` / `async def` / `class` 声明行与紧贴其上的装饰器区间，避免把函数体内的调用行或注释行误判为目标定义。
* **不改动历史原始报告**：原始 JSON 报告保持只读，所有离线复算输出到新的 `*.rescored.json` 产物。
* **不修改 `codesense/ql/`**：本阶段仅涉及 `evaluation/` 与 `scripts/`，不影响检索引擎本体。

---

## 3. 核心设计一：Python Hit 符号身份解析（`evaluation/hit_identity.py`）

### 3.1 显式 `kind` 白名单与分级解析规则

采用**显式白名单**收紧 AST 解析范围（不尝试对 `variable` / `field` / `constant` / `file` / `import` 做 AST 函数回填；`property` 暂不纳入默认白名单，留作独立验证后的可选兼容项）：

```python
CALLABLE_KINDS = frozenset({"function", "method", "constructor"})
CLASS_KINDS = frozenset({"class"})
```

仅对 `file` 规范化后以 `.py` 结尾且 `kind` 属于 `CALLABLE_KINDS | CLASS_KINDS` 的命中执行分级解析；其余命中原样透传（`method="skipped_kind_or_language"`, `resolved=False`, `source_verified=False`）：

| 优先级 | 命中条件 | 解析结果 | `method` | `resolved` | `source_verified` |
|---:|---|---|---|---:|---:|
| **1** | 命中已有非空 `qualified_name`（或 `name` 本身已含 `.`） | 直接沿用既有限定名，不做 AST 覆盖 | `"existing_qualified_name"` | `True` | `False` |
| **2** | 缺失 `qualified_name`，但已有非空 `container` 与简单 `name` | 拼接 `f"{container}.{name}"` | `"existing_container"` | `True` | `False` |
| **3** | 同文件 AST 声明索引中，对应 `kind_group`（callable/class）存在**唯一**一条声明满足 `simple_name == name` 且 `line == def_line`（`node.lineno`） | 回填 `qualified_name` 与 `container` | `"ast_definition_line"` | `True` | `True` |
| **4** | 优先级 3 未命中时，同文件 AST 声明索引中存在**唯一**一条声明满足 `simple_name == name` 且 `decorator_start <= line < def_line` | 回填 `qualified_name` 与 `container` | `"ast_decorator_line"` | `True` | `True` |
| **5** | 其他情况（无有效正整数 `line`、路径越界/文件缺失、AST 语法错误、匹配 0 条或 ≥2 条歧义） | **保守维持原结果不修改** | `"unresolved"` / `"ambiguous"` / `"parse_error"` / `"missing_file"` / `"invalid_path"` / `"no_line"` | `False` | `False` |

> **`resolved` 与 `source_verified` 语义分离**：
> * `resolved=True, source_verified=False` 表示沿用工具自带的 `qualified_name`/`container`（未重新解析源码）；
> * `resolved=True, source_verified=True` 仅在本次经由真实 `base_commit` 源码 AST 唯一确认后才置 `True`，避免统计 AST 验证覆盖率时产生误解。

### 3.2 文件级声明索引与复杂度保证

每个 `(source_provider, rel_path)` 在单次运行内最多解析一次 `ast.parse(source)`，并在解析时构建 $O(D)$ 的哈希查表索引（$D$ 为文件内声明数）：

```python
@dataclass(frozen=True, slots=True)
class _FileDeclIndex:
    # (def_line, simple_name, kind_group) -> tuple[qualified_name, ...]
    by_def_line: dict[tuple[int, str, str], tuple[str, ...]]
    # (decorator_line, simple_name, kind_group) -> tuple[qualified_name, ...]
    # 仅覆盖 [decorator_start, def_line - 1] 的装饰器行，不含函数体
    by_decorator_line: dict[tuple[int, str, str], tuple[str, ...]]
```

* 每条 hit 查询时间复杂度严格为 **$O(1)$**（避免 $O(H \times D)$ 扫描）；
* 词法作用域规则与 [function_grounding.py](../../../evaluation/function_grounding.py) 保持一致：支持顶级函数、类方法（`ClassA.bar`）、嵌套类方法（`Outer.Inner.baz`）、函数内局部嵌套函数（`outer.inner`）与嵌套类（`Outer.Inner`）；
* 若某个索引槽位 `len(matches) > 1`，直接判为 `"ambiguous"`，不猜测。

### 3.3 源码内容一致性与路径边界守卫

**单靠 `git rev-parse HEAD == base_commit` 不足以防止脏工作区行号漂移**（例如用户手动在文件头部加注释后 `HEAD` 仍相等，但行号整体偏移）。本设计按源码载体明确区分三种读取策略：

| 源码载体 | 版本与内容一致性校验 | 文件读取方式 |
|---|---|---|
| **Git Checkout（离线 Rescore 首选）** | 校验 `rev-parse --show-toplevel == root.resolve()` 且 `cat-file -t <base_commit> == commit`（或 `HEAD == base_commit`） | **直接读取指定 commit 的 Git Blob**：`git -C <root> show <base_commit>:<rel_path>`（完全免疫本地脏工作区修改）；若调用方显式指定读取工作区文件，则必须额外通过 `git status --porcelain` 确认无已修改/未跟踪源码改动（仅豁免 `.codegraph/`） |
| **Claude 只读快照（在线/离线）** | 校验快照对应 manifest（`base_commit`、`state == "ready"` 与目录边界） | 只读读取快照内文件，审计记录 `source_mode="claude_snapshot"` |
| **CodeGraph Aligned 快照（在线/离线）** | 校验 `evaluation/codegraph/.metadata/aligned/<repo>__<commit>.json`（`base_commit`、`source_scope == "aligned"`、`state == "ready"`） | 只读读取对齐快照内文件，审计记录 `source_mode="codegraph_aligned_snapshot"` |

**路径边界硬检查**（适用于所有来自历史报告或工具输出的 `file` 字段）：
* 规范化为 POSIX 相对路径；
* 显式拒绝绝对路径（`/etc/...`、`C:/...`）、`..` 目录穿越段、空路径以及解析后越出仓库根边界的符号链接（`invalid_path`）。

### 3.4 回填证据数据结构与核心接口

```json
{
  "rank": 1,
  "file": "src/transformers/models/whisper/modeling_whisper.py",
  "name": "generate",
  "kind": "method",
  "line": 1455,
  "container": "WhisperForConditionalGeneration",
  "qualified_name": "WhisperForConditionalGeneration.generate",
  "identity_resolution": {
    "method": "ast_definition_line",
    "original_name": "generate",
    "resolved_name": "WhisperForConditionalGeneration.generate",
    "resolved": true,
    "source_verified": true
  }
}
```

```python
class PythonHitIdentityResolver:
    def __init__(
        self,
        repo_root: Path,
        *,
        expected_commit: str | None = None,
        source_mode: Literal["git_blob", "git_worktree", "verified_snapshot"] = "git_blob",
        snapshot_manifest: Path | None = None,
    ) -> None: ...

    def verify_source(self) -> None: ...
    def resolve_hits(self, hits: Sequence[Mapping[str, object]]) -> ResolvedHitBatch: ...
```

---

## 4. 核心设计二：离线 Rescore 引擎与固定 4 切片汇总（`evaluation/rescore.py`）

### 4.1 固定评估切片模块（`evaluation/benchmark_slices.py`）

作为 P0 / P1 / P2 / P3 共享的纯函数模块，读取 benchmark JSONL 的 `provenance` 字段为每道题计算标签：
* `no_symbol_overlap`: `not bool(diagnostics.get("leaked_symbol_names"))`
* `cross_directory`: `(provenance.get("prod_dir_count") or 0) >= 2`

固定输出 4 个切片的汇总统计：
1. `overall`（全部有效样本，如 44 题；另支持 `cohort_query_ids` 输出共同成功交集如 42 题）
2. `no_symbol_overlap`（31 / 30 题）
3. `cross_directory`（25 / 24 题）
4. `no_symbol_overlap_and_cross_directory`（20 / 19 题）

若输入 benchmark 不含 Loc-Bench `provenance`（如 TaskFlow / Open-SWE 历史报告），优雅退化为仅输出 `overall`。

### 4.2 样本身份校验与报告一致性契约

1. **Benchmark 关联严格校验（不仅核对 `query_id`）**
   * 当提供 `benchmark_path` 进行切片标注或样本集裁剪（例如历史 45 题报告对齐到剔除 `sqlglot-4434` 后的 44 题集合）时，对每条匹配上的记录强制核对五元组：
     ```python
     (query_id, repo, base_commit, query.strip(), canonical_answer)
     ```
   * 任意一项不一致（例如把 `clean` benchmark 误传给 `raw` 报告，或 `answer` 被修改）直接抛出 `BenchmarkMismatchError`，防止静默张冠李戴。
2. **裁剪样本后同步更新报告顶层身份字段**
   * 若基于 `benchmark_path` 过滤掉了部分历史样本（如 45 → 44），同步刷新顶层：
     * `benchmark`、`benchmark_sha256`（当前生效 benchmark 路径与哈希）；
     * 若原报告存在 `sample_ids` / `requested_sample_ids` / `processed_sample_ids`（如 Claude / CodeGraph 报告），同步更新为当前有效样本列表；
   * 同时在 `rescore_audit` 中完整保留原始身份：
     ```json
     {
       "source_report": "<原报告绝对路径>",
       "source_report_sha256": "<原报告 sha256>",
       "original_benchmark": "<原报告 benchmark>",
       "original_benchmark_sha256": "<原 45 题 sha256>",
       "effective_benchmark_sha256": "<现 44 题 sha256>",
       "original_sample_count": 45,
       "effective_sample_count": 44,
       "filtered_out_query_ids": ["locbench:tobymao__sqlglot-4434"],
       "rescored_at": "<UTC ISO8601>"
     }
     ```
3. **保留历史轨迹相对路径可解析性**
   * Claude / CodeGraph 报告中 `raw_generation`、`raw`、`agent_trace` 等字段原为相对原报告所在目录的路径；当 `output_path` 位于新目录（如 `outputs/locbench/rescored/`）时，在 `rescore_audit` 中记录 `original_report_dir` 并将原相对路径重算为相对 `output_path.parent` 的有效路径（或保留 `source_relative` 显式字段），确保下游工具/viewer 仍可定位原始证据文件。

### 4.3 离线 Rescore 流程

1. 校验 `output_path.resolve() != report_path.resolve()`，绝不覆盖原报告；
2. 对每个未跳过且含 `metrics` 的 `(case, route)`：
   * 优先定位本地 Git 检出并使用 `source_mode="git_blob"` 读取 `<base_commit>:<file>`（缺失 Git 检出时才按校验过的快照 manifest 回退）；
   * 调用 `PythonHitIdentityResolver.resolve_hits(route_result["hits"])`；
   * 以同一 `resolved.hits` 重新调用 [retrieval_metrics.py](../../../evaluation/retrieval_metrics.py) 的 `score_query(...)` 与 `retrieval_stats(...)`；
   * 写入更新后的 `hits`、`metrics`、`rescore_delta`、`identity_resolution_stats`；
3. 调用 [retrieval_report.py](../../../evaluation/retrieval_report.py) 的 `trace_coverage()` 与 `summarize()` 重算顶层 `summary`，并写入 `rescore_audit`（含各路线回填数、装饰器命中数、歧义数、未解析数、新增命中函数数与前后指标差值）和 `slice_summary`（4 固定切片 + 可选 `cohort_summary`）。

### 4.4 在线评估链路同步接入（明确 dataclass → dict 转换）

* [evaluation/claude/runner.py](../../../evaluation/claude/runner.py#L229-L270)：
  ```python
  raw_hits = [asdict(hit) for hit in result.hits]
  resolved = resolver.resolve_hits(raw_hits)
  metrics, labels = score_query(resolved.hits, answers, ...)
  ```
  其中 `resolver = PythonHitIdentityResolver(info.root, expected_commit=info.base_commit, source_mode="verified_snapshot", snapshot_manifest=...)`。评分、`retrieval_stats` 及写入报告的 `hits`（附加 `label`）全部使用同一份 `resolved.hits`，并落盘 `identity_resolution_stats`。
* [evaluation/codegraph/runner.py](../../../evaluation/codegraph/runner.py#L201-L236)：
  同上，先 `[asdict(hit) for hit in result.hits]` 再统一走 `resolver.resolve_hits(...)`，`native` 模式用 `source_mode="git_blob"`，`aligned` 模式用 `source_mode="verified_snapshot"` 并校验 aligned metadata。

### 4.5 手动入口脚本：`scripts/rescore_report.py`

顶部集中常量（无 `argparse`，无业务逻辑）：
* `REPORTS`: 待复算报告列表（支持批量输入 CodeSense / Claude / CodeGraph 报告）；
* `BENCHMARK`: `"outputs/locbench/locbench_v1_benchmark_raw.jsonl"`；
* `PROJECTS_DIRS`: `("evaluation/projects", "evaluation/claude/projects")`；
* `OUTPUT_DIR`: `"outputs/locbench/rescored"`；
* 自动计算多报告共同成功交集（42 题）与全量（44 题）两套 4 切片对照表，原子落盘每份 `*.rescored.json` 与 `rescore_comparison.json`。

---

## 5. 核心设计三：CodeGraph 源码范围对齐（`codegraph-native` vs `codegraph-aligned`）

### 5.1 双模式目录与 Metadata 严格隔离（兼容现有 44 个 native 缓存）

现有 [evaluation/codegraph/index.py](../../../evaluation/codegraph/index.py#L118-L142) 将 metadata 存在 `.metadata/<root.name>.json`，且当前本地 44 个 Loc-Bench native metadata 均不含 `source_scope` 字段。为彻底避免 `native` 与 `aligned` 互踩导致 `index_mismatch`：

```text
evaluation/codegraph/
├── .metadata/
│   ├── <repo>__<commit>.json              # native（保持原路径，完全兼容既有 44 份缓存）
│   └── aligned/
│       └── <repo>__<commit>.json          # aligned（独立子目录，绝不与 native 冲突）
├── .aligned_sources/                      # 加入 .gitignore
│   └── <repo>__<commit>/
│       ├── <生产源码文件...>
│       └── .codegraph/                    # 独立 CodeGraph SQLite 索引
└── outputs/
    ├── codegraph-evaluation-locbench.json           # native 报告
    └── codegraph-aligned-evaluation-locbench.json   # aligned 报告（独立默认文件名）
```

**向后兼容与缓存身份规则**：
1. 内存缓存键升级为 `(repo, commit, source_scope)`；
2. 历史 native metadata 兼容规则：读取 native `.metadata/<repo>__<commit>.json` 时，允许缺失 `source_scope` 并视为 `"native"`：
   ```python
   previous_scope = previous.get("source_scope", "native")
   ```
   仅当 `source_scope == "native"` 时启用此兼容；`aligned` 的 metadata 必须显式包含：
   `"source_scope": "aligned"`、`"source_scope_policy": "codesense-default:2"`、`"source_checkout_root"`、`"included_file_count"`、`"excluded_test_file_count"`；
3. `aligned` 快照构建：从已校验 `HEAD == base_commit` 且干净的共享 Git 检出读取 `git ls-files -z` 跟踪文件，按 `codesense.source.scope.SourceScope` + `is_test_source()` 剔除测试文件，原子物化到 `.aligned_sources/<repo>__<commit>/`（绝不修改共享检出内的 `.codegraph/` 或工作树），再在该目录执行 `codegraph init --yes`；
4. 报告路线名区分：`native` 保持 `"codegraph-search"`（兼容历史报告与 viewer），`aligned` 使用 `"codegraph-aligned"`。

### 5.2 可选的非符号类型过滤（与源码范围解耦）

* `codegraph-aligned` 默认仅对齐生产源码范围（`exclude_kinds: tuple[str, ...] = ()`），保持单一对照变量干净；
* 同时预留独立可选参数 `exclude_kinds: tuple[str, ...] = ()` 与 `raw_query_limit: int = 0`：
  * 当 `exclude_kinds` 非空（如 `("import",)`）时，向 CodeGraph CLI 传入放大后的 `raw_limit = raw_query_limit or max(limit * 3, 60)`，过滤后再截断至 `limit=20`，并在报告 `config` 与单题结果中记录 `raw_query_limit`、`exclude_kinds`、`filtered_out_count`。

### 5.3 `.gitignore` 与手动脚本参数

* 在仓库 `.gitignore` 中补充忽略 `evaluation/codegraph/.aligned_sources/`；
* [scripts/evaluate_codegraph.py](../../../scripts/evaluate_codegraph.py) 顶部新增常量：
  ```python
  SOURCE_SCOPE = "native"  # "native"（原生全仓）或 "aligned"（独立快照排除测试文件）
  EXCLUDE_KINDS: tuple[str, ...] = ()  # 可选后过滤节点类型，如 ("import",)；默认空
  RAW_QUERY_LIMIT = 0  # EXCLUDE_KINDS 非空时生效；0 表示自动取 max(SEARCH_LIMIT * 3, 60)
  ```
  且 `REPORT_NAME` 按 `SOURCE_SCOPE` 默认区分命名，防止 `aligned` 覆盖 `native` 报告。

---

## 6. 测试与验收清单

### 6.1 单元测试
1. `tests/unit/evaluation/test_hit_identity.py`
   * 显式白名单：仅 `CALLABLE_KINDS | CLASS_KINDS` 触发 AST 解析；`variable` / `field` / `property` / `constant` / `file` / `import` 原样透传；
   * 优先级 1–2：`resolved=True, source_verified=False`，CodeSense 原有 `qualified_name` 零改动；
   * 优先级 3–4：`def` 行、异步 `async def`、单/多行装饰器起始行与嵌套类精确命中，标记 `resolved=True, source_verified=True`；
   * 反例守卫：函数体内部行号绝不匹配；同名歧义标记 `ambiguous`；路径穿越/越界符号链接标记 `invalid_path`；
   * **脏工作区免疫测试**：在真实临时 Git 仓库修改工作区文件头部插入 10 行注释（保持 `HEAD == base_commit`），验证 `git_blob` 模式仍按历史行号准确回填，而 `git_worktree` 模式严格拒绝脏工作区。
2. `tests/unit/evaluation/test_rescore.py`
   * 不可覆盖原报告；
   * Benchmark 五元组校验：当 `query_id` 相同但 `query`（raw vs clean）或 `answer` 不一致时抛出 `BenchmarkMismatchError`；
   * 样本过滤（45 → 44）后同步刷新 `sample_ids` / `benchmark_sha256` 并在 `rescore_audit` 保留原值；
   * 端到端验证 Claude/CodeGraph 指标提升、CodeSense 指标零漂移、4 切片与共同交集汇总准确。
3. `tests/unit/evaluation/test_codegraph_aligned.py`
   * **连续复用测试**：`native（兼容无 source_scope 的旧 metadata）→ aligned → native` 连续运行均命中各自缓存，零 `index_mismatch`，且共享检出目录未被污染；
   * `aligned` 快照彻底排除 `is_test_source()` 测试文件；
   * `exclude_kinds=("import",)` 时确认 CLI 收到放大后的 `raw_limit` 并落盘审计字段；
   * 既有 `test_codegraph_runner.py`、`test_codegraph_index.py`、`test_claude_runner.py` 全部无回归。

### 6.2 真实数据验收门槛
* `ruff check .`、`ruff format --check .` 与全部相关 `pytest` 绿灯；
* 对 Loc-Bench 三份历史报告运行 `scripts/rescore_report.py`：
  * 三份原始报告 SHA256 零变化；
  * CodeSense 4 条策略 `Fn@20` / `Fn-MRR` 差值均为 `0.00pp`；
  * Claude 42 题共同集 `Fn@20` 与离线 AST 核验口径一致（含装饰器行约 57.3%），完整输出回填数、装饰器命中数、歧义数、未解析数及 4 固定切片对比表；
* 运行一次 `SOURCE_SCOPE = "aligned"` 的 CodeGraph 44 题评估（0 LLM 成本）：确认返回结果中测试文件数量为 **0**，且既有 44 份 native metadata 仍保持完整可复用。
