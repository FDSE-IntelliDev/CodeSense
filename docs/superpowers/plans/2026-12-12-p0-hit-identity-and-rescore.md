# P0 实施计划：Python 符号身份统一解析、离线 Rescore 与 CodeGraph 源码范围对齐

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. 配套设计文档见 [2026-12-12-p0-hit-identity-and-rescore-design.md](../specs/2026-12-12-p0-hit-identity-and-rescore-design.md)（Rev.2）。未获用户授权前不自动提交或推送。

**Goal:** 在零 LLM 成本、不修改 `codesense/ql/`、不覆盖任何历史报告、不破坏既有 44 份 CodeGraph native 缓存的前提下，落地 P0 全部三项基础设施：
1. 实现 `evaluation/hit_identity.py`：显式 `kind` 白名单（`CALLABLE_KINDS | CLASS_KINDS`）、5 级确定性 Python 符号身份解析（`existing_qualified_name → existing_container → ast_definition_line → ast_decorator_line → 保守不动`）、$O(1)$ 文件级声明哈希查表、分离 `resolved` 与 `source_verified` 诊断字段，以及防脏工作区的 `git_blob` / `git_worktree` / `verified_snapshot` 源码校验与路径边界守卫；
2. 实现 `evaluation/benchmark_slices.py` + `evaluation/rescore.py` + `scripts/rescore_report.py`：固定 4 评估切片（`Overall`、`No Symbol Overlap`、`Cross Directory`、`No Symbol Overlap × Cross Directory`）、严格五元组 `(query_id, repo, base_commit, query, answer)` benchmark 校验、样本裁剪后同步更新报告顶层身份字段并在 `rescore_audit` 完整保留原值与原始轨迹相对路径定位，并将同一 `PythonHitIdentityResolver` 接入 Claude 与 CodeGraph 在线 Runner；
3. 升级 `evaluation/codegraph/` 与 `scripts/evaluate_codegraph.py`：新增索引期隔离测试文件的 `source_scope="aligned"`（路线名 `codegraph-aligned`），将 aligned metadata 隔离到 `.metadata/aligned/`、aligned 源码快照隔离到 `.aligned_sources/`（加入 `.gitignore`），向后兼容无 `source_scope` 字段的既有 44 份 native metadata，并支持可选 `exclude_kinds` + `raw_query_limit` 放大查询窗口后过滤；
4. 通过离线单元测试、QL 隔离门禁、Ruff 检查，并在真实 Loc-Bench 三份历史报告上完成离线 Rescore 与 `codegraph-aligned` 44 题零成本验收。

**Architecture:** 严格遵守 `ARCHITECTURE.md` 与 `AGENTS.md`：`codesense/ql/` 零改动；AST 身份解析与离线复算业务逻辑收敛在 `evaluation/hit_identity.py`、`evaluation/benchmark_slices.py`、`evaluation/rescore.py`；`scripts/rescore_report.py` 与 `scripts/evaluate_codegraph.py` 仅保留顶部集中注释常量与转发调用（无 `argparse`）。

**Tech Stack:** Python >=3.10（conda `codesearch`）、标准库 `ast`/`subprocess`/`json`/`hashlib`/`dataclasses`/`pathlib`/`shutil`/`tempfile`、`pytest`、`ruff`。

---

## Global Constraints

- 运行测试与检查前激活 conda 环境 `codesearch`（`conda run -n codesearch ...`）。
- `codesense/ql/` 不做任何修改；完成后必须通过 `pytest tests/contract/test_ql_isolation.py`。
- 模块顶层只放定义，不执行读盘、起进程或 `print`。
- 所有参数走流水线（脚本顶部常量 → 构造函数 / 函数参数注入），不写死本机绝对路径。
- 写盘统一采用同目录临时文件 + `fsync` + `Path.replace()` 原子替换；严禁覆盖原始评估报告。
- 单元测试 100% 离线执行（用 `tmp_path` 构造真实小型 Git 仓库 / 快照与模拟报告，严禁联网）。
- 严格 TDD：每个 Task 先写失败测试并运行确认失败，再做最小实现直至绿灯。
- 不提交 `outputs/`、`evaluation/codegraph/.aligned_sources/` 产物；未获用户授权不 commit 或 push。

---

## 文件与职责清单

| 文件 | 操作与职责 |
| :--- | :--- |
| `evaluation/hit_identity.py` | **新建**：`CALLABLE_KINDS`、`CLASS_KINDS`、`RevisionMismatchError`、`ResolvedHitBatch`、`PythonHitIdentityResolver`（文件级 $O(1)$ 声明索引、5 级解析、路径边界校验、`git_blob`/`git_worktree`/`verified_snapshot` 源码读取器）。 |
| `evaluation/benchmark_slices.py` | **新建**：`SLICE_NAMES`、`BenchmarkMismatchError`、`load_benchmark_records()`、`verify_case_matches_benchmark()`、`classify_benchmark_slices()`、`summarize_slices()`（P0/P1/P2/P3 共享固定 4 切片与五元组校验）。 |
| `evaluation/rescore.py` | **新建**：`RescoreConfig`、`rescore_report()`、`rescore_reports_batch()`（离线不覆盖复算、刷新顶层 `sample_ids`/`benchmark_sha256`、重算相对路径、输出 `rescore_audit` / `slice_summary` / `cohort_summary`）。 |
| `scripts/rescore_report.py` | **新建**：薄手动入口脚本（无 `argparse`），顶部配置三份历史报告与 `BENCHMARK` / `PROJECTS_DIRS` / `OUTPUT_DIR`，调用 `rescore_reports_batch()` 并打印前后对照与 4 切片表。 |
| `evaluation/claude/runner.py` | **修改**：在线 `result.hits` 经 `[asdict(hit) for hit in result.hits]` → `PythonHitIdentityResolver`（`source_mode="verified_snapshot"`）后再交由 `score_query()`、`retrieval_stats()` 与序列化，落盘 `identity_resolution_stats`。 |
| `evaluation/codegraph/index.py` | **修改**：支持 `source_scope: Literal["native", "aligned"] = "native"`；隔离 `.metadata/aligned/` 与 `.aligned_sources/`；向后兼容省略 `source_scope` 的历史 native metadata；内存缓存键升级为 `(repo, commit, source_scope)`。 |
| `evaluation/codegraph/runner.py` | **修改**：支持 `source_scope`（路线名 `codegraph-search` vs `codegraph-aligned`）、可选 `exclude_kinds` + `raw_query_limit` 放大查询与审计落盘，并接入 `PythonHitIdentityResolver`。 |
| `scripts/evaluate_codegraph.py` | **修改**：顶部新增 `SOURCE_SCOPE`、`EXCLUDE_KINDS`、`RAW_QUERY_LIMIT` 常量，并按 `SOURCE_SCOPE` 区分默认输出文件名，防止 `aligned` 覆盖 `native`。 |
| `.gitignore` | **修改**：新增 `/evaluation/codegraph/.aligned_sources/`。 |
| `tests/unit/evaluation/test_hit_identity.py` | **新建**：P0-2/P0-3 全覆盖单测（白名单、5 级规则、装饰器区间、函数体反例、歧义、路径穿越、脏工作区 `git_blob` vs `git_worktree`）。 |
| `tests/unit/evaluation/test_rescore.py` | **新建**：P0-4 全覆盖单测（不可覆盖、五元组校验、raw vs clean 拒绝、45→44 身份同步、相对路径保留、4 切片与共同交集）。 |
| `tests/unit/evaluation/test_codegraph_aligned.py` | **新建**：P0-1 全覆盖单测（旧 native metadata 兼容、`native → aligned → native` 连续缓存复用、测试文件彻底排除、`exclude_kinds` + `raw_query_limit` 窗口放大）。 |

依赖顺序：`Task 1 → Task 2 → Task 3 → Task 4 → Task 5 → Task 6`。

---

## Task 1：Python Hit AST 身份解析模块（`evaluation/hit_identity.py`）

**Files:**
- Create: `evaluation/hit_identity.py`, `tests/unit/evaluation/test_hit_identity.py`

**Interfaces & Exact Semantics:**
- 白名单常量：
  - `CALLABLE_KINDS = frozenset({"function", "method", "constructor"})`
  - `CLASS_KINDS = frozenset({"class"})`
- 异常：`class RevisionMismatchError(ValueError): ...`
- 数据类：
  - `ResolvedHitBatch(frozen=True, slots=True)`: `hits: tuple[dict[str, object], ...]`, `stats: dict[str, int]`
  - `_FileDeclIndex(frozen=True, slots=True)`: `by_def_line: dict[tuple[int, str, str], tuple[str, ...]]`, `by_decorator_line: dict[tuple[int, str, str], tuple[str, ...]]`
- `PythonHitIdentityResolver`:
  - `__init__(self, repo_root: Path, *, expected_commit: str | None = None, source_mode: Literal["git_blob", "git_worktree", "verified_snapshot"] = "git_blob", snapshot_manifest: Path | None = None, verify_on_init: bool = False)`
  - `verify_source() -> None`（幂等缓存）：
    - `git_blob`：校验 `git -C root rev-parse --show-toplevel == root.resolve()` 且 `git -C root cat-file -t expected_commit == "commit"`（若未传 `expected_commit` 则取 `HEAD`）；
    - `git_worktree`：校验 `show-toplevel == root.resolve()`、`HEAD == expected_commit` 且 `git status --porcelain --untracked-files=all` 仅允许空或 `?? .codegraph/`；
    - `verified_snapshot`：若提供 `snapshot_manifest` 则校验 JSON 中 `state == "ready"` 且 `base_commit == expected_commit`（大小写无关），并校验 `repo_root` 存在且为目录。
  - `_normalize_rel_path(file: str) -> str | None`：转 POSIX、去前导 `./`；拒绝空串、绝对路径（含 Windows 盘符）、包含 `..` 路径段；读取磁盘文件时额外确认 `(repo_root / rel).resolve().is_relative_to(repo_root.resolve())`（拒绝越界符号链接）。
  - `_build_file_index(source: str) -> _FileDeclIndex`：单遍 `ast.parse(source)`，递归追踪词法前缀 `prefix`：
    - 对 `ast.FunctionDef` / `ast.AsyncFunctionDef`：`kind_group = "callable"`，`def_line = node.lineno`，装饰器区间 `range(min(d.lineno for d in node.decorator_list), node.lineno)`（若存在 `decorator_list`），写入 `by_def_line` 与 `by_decorator_line`；
    - 对 `ast.ClassDef`：`kind_group = "class"`，同样写入 `by_def_line` 与 `by_decorator_line`；
    - 严禁把 `[node.lineno + 1, node.end_lineno]` 函数体行写入任何索引。
  - `resolve_hits(hits: Sequence[Mapping[str, object]]) -> ResolvedHitBatch`：
    - 返回浅拷贝后的新 dict，绝不原地修改输入；
    - 严格按 5 级优先级执行，每条 hit 附 `identity_resolution = {"method": ..., "original_name": ..., "resolved_name": ..., "resolved": bool, "source_verified": bool}`；
    - 优先级 1/2：`resolved=True, source_verified=False`；优先级 3/4：`resolved=True, source_verified=True` 且更新 `qualified_name` 与 `container`（`qualified_name.rsplit(".", 1)[0]` 若含 `.` else `""`）；优先级 5：`resolved=False, source_verified=False`，保持原 `name`/`qualified_name`/`container` 不变。

**Steps:**
- [ ] **Step 1.1**：创建 `tests/unit/evaluation/test_hit_identity.py`，先写覆盖以下场景的失败测试：
  1. 显式 `kind` 白名单：`variable`/`field`/`property`/`constant`/`file`/`import` 不触发 AST 回填；
  2. 优先级 1（已有 `qualified_name`）与优先级 2（`container + name`）返回 `resolved=True, source_verified=False` 且不修改 CodeSense 原值；
  3. 优先级 3（普通方法、`async def`、嵌套类方法、`class` 定义行）与优先级 4（单/多行装饰器起始行与中间装饰器行）准确回填且 `source_verified=True`；
  4. 反例守卫：函数体内部行号返回 `unresolved`；同一行同名歧义返回 `ambiguous`；语法错误返回 `parse_error`；绝对路径 / `../escape` / 越界 symlink 返回 `invalid_path`；
  5. 真实临时 Git 仓库测试：在 `base_commit` 提交后修改工作区文件头部插入 10 行注释，验证 `source_mode="git_blob"` 仍按历史行号准确解析，而 `source_mode="git_worktree"` 抛出 `RevisionMismatchError`。
- [ ] **Step 1.2**：运行 `conda run -n codesearch pytest tests/unit/evaluation/test_hit_identity.py -q`，确认失败（模块尚未实现）。
- [ ] **Step 1.3**：实现 `evaluation/hit_identity.py`。
- [ ] **Step 1.4**：重新运行 `pytest tests/unit/evaluation/test_hit_identity.py -q`，确认全部通过。

---

## Task 2：固定 4 评估切片与 Benchmark 五元组校验（`evaluation/benchmark_slices.py`）

**Files:**
- Create: `evaluation/benchmark_slices.py`, `tests/unit/evaluation/test_rescore.py`（切片与校验测试先行）

**Interfaces & Exact Semantics:**
- `SLICE_NAMES = ("overall", "no_symbol_overlap", "cross_directory", "no_symbol_overlap_and_cross_directory")`
- `class BenchmarkMismatchError(ValueError): ...`
- `load_benchmark_records(benchmark_path: Path) -> tuple[dict[str, dict[str, object]], str]`：返回 `(by_query_id, sha256_hex)`，校验 `query_id` 非空且唯一。
- `canonical_answer(locations: Sequence[Mapping[str, object]]) -> tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...]`：规范化路径与去重排序后的 `functions`/`classes`，用于稳定比对。
- `verify_case_matches_benchmark(case: Mapping[str, object], benchmark_record: Mapping[str, object]) -> None`：
  - 严格校验五元组 `(query_id, repo, base_commit, query.strip(), canonical_answer)`，任一项不一致即抛 `BenchmarkMismatchError`（显式指出哪个字段漂移，防止 raw/clean 混配）。
- `classify_benchmark_slices(records_by_id: Mapping[str, Mapping[str, object]]) -> dict[str, set[str]]`：
  - 读取 `provenance.diagnostics.leaked_symbol_names` 与 `provenance.prod_dir_count`；
  - 若所有记录均无 `provenance`（如历史 TaskFlow/Open-SWE），仅返回 `{"overall": set(records_by_id)}`。
- `summarize_slices(cases: Sequence[Mapping[str, object]], routes: Sequence[str], slices: Mapping[str, set[str]], *, include_test_files: bool, cohort_query_ids: set[str] | None = None) -> dict[str, object]`：
  - 复用 `evaluation.retrieval_report.summarize()` 与 `trace_coverage()`，对每个切片输出 `query_count` + 各路线核心指标。

**Steps:**
- [ ] **Step 2.1**：在 `tests/unit/evaluation/test_rescore.py` 先写 `benchmark_slices` 单元测试（含五元组校验通过/raw-clean 文本不一致拒绝/answer 改动拒绝/4 切片分类/无 provenance 优雅退化）。
- [ ] **Step 2.2**：运行 `pytest tests/unit/evaluation/test_rescore.py -q` 确认失败。
- [ ] **Step 2.3**：实现 `evaluation/benchmark_slices.py`。
- [ ] **Step 2.4**：运行 `pytest tests/unit/evaluation/test_rescore.py -q` 确认通过。

---

## Task 3：离线 Rescore 引擎与手动入口脚本（`evaluation/rescore.py` + `scripts/rescore_report.py`）

**Files:**
- Create: `evaluation/rescore.py`, `scripts/rescore_report.py`
- Modify: `tests/unit/evaluation/test_rescore.py`

**Interfaces & Exact Semantics:**
- `RescoreConfig(frozen=True, slots=True)`:
  - `projects_dirs: tuple[Path, ...]`（按优先级定位 `<repo>__<commit>`）
  - `benchmark_path: Path | None = None`
  - `filter_to_benchmark: bool = True`（当提供 `benchmark_path` 时，仅保留 benchmark 内样本，如 45→44）
  - `resolve_python_identities: bool = True`
  - `cohort_query_ids: tuple[str, ...] = ()`
  - `source_mode: Literal["git_blob", "git_worktree"] = "git_blob"`
- `rescore_report(*, report_path: Path, output_path: Path, config: RescoreConfig) -> dict[str, object]`：
  1. 校验 `output_path.resolve() != report_path.resolve()`，原报告只读；
  2. 计算 `source_report_sha256`；若提供 `benchmark_path`，加载并对匹配记录执行 `verify_case_matches_benchmark()`，记录 `filtered_out_query_ids`；
  3. 同步更新过滤后的报告身份字段（`benchmark`、`benchmark_sha256`、`sample_ids`、`requested_sample_ids`、`processed_sample_ids`），在 `rescore_audit` 中保留原值（`original_benchmark`、`original_benchmark_sha256`、`original_sample_count`、`effective_sample_count`、`original_report_dir`）；
  4. 重算搬迁目录后的相对证据路径（如 `raw_generation`、`raw`、`agent_trace` 指向仍有效）；
  5. 对每个有效 `(case, route)`：复用缓存的 `PythonHitIdentityResolver` 解析 `hits` → 调用 `evaluation.retrieval_metrics.score_query()` 与 `retrieval_stats()` → 写入新 `hits`、`metrics`、`rescore_delta`、`identity_resolution_stats`；
  6. 汇总顶层 `summary`、`trace_coverage`、`rescore_audit`（含各路线回填数、装饰器命中数、歧义数、未解析数、新增命中函数数、涉及 query 数、指标前后差值）与 `slice_summary`（4 固定切片 + 可选 `cohort_summary`）；
  7. 原子写入 `output_path`。
- `rescore_reports_batch(*, report_paths: Sequence[Path], output_dir: Path, config: RescoreConfig) -> dict[str, object]`：
  - 批量复算全部输入报告，自动计算共同成功样本交集 `common_completed_query_ids`（例如 42 题），输出汇总对比文件 `rescore_comparison.json`。
- `scripts/rescore_report.py`：顶部集中常量（`REPORTS`、`BENCHMARK`、`PROJECTS_DIRS`、`OUTPUT_DIR`、`FILTER_TO_BENCHMARK`），无 `argparse`，直接调用 `rescore_reports_batch()` 并打印前后指标变化与 4 切片表。

**Steps:**
- [ ] **Step 3.1**：在 `tests/unit/evaluation/test_rescore.py` 补充失败测试：
  1. 同路径覆盖抛 `ValueError`；
  2. 模拟 Claude（缺类前缀）+ CodeSense（已有 `qualified_name`）两份 3 题报告 + 2 题 benchmark（模拟 45→44 过滤）：
     - 原报告 SHA256 零变化；
     - 过滤后顶层 `sample_ids`/`benchmark_sha256` 同步刷新且 `rescore_audit` 保留原值；
     - Claude `Fn@20` / `Fn-MRR` 准确提升且带 `identity_resolution` 证据，CodeSense 指标变化严格为 `0.0`；
     - `rescore_reports_batch` 准确产出共同交集 `rescore_comparison.json`；
  3. 相对路径重锚：模拟 `raw_generation` / `agent_trace` 在新 `output_dir` 下仍能解析回原文件。
- [ ] **Step 3.2**：运行 `pytest tests/unit/evaluation/test_rescore.py -q` 确认新增测试失败。
- [ ] **Step 3.3**：实现 `evaluation/rescore.py` 与 `scripts/rescore_report.py`。
- [ ] **Step 3.4**：运行 `pytest tests/unit/evaluation/test_rescore.py -q` 确认全部通过。

---

## Task 4：Claude 在线评估链路接入 Python 身份解析

**Files:**
- Modify: `evaluation/claude/runner.py`
- Modify: `tests/unit/evaluation/test_claude_runner.py`

**Interfaces & Exact Semantics:**
- 在 [evaluation/claude/runner.py](../../../evaluation/claude/runner.py#L229-L273) 的 `self.adapter.search(...)` 之后：
  1. 将 dataclass `result.hits` 显式转为 `raw_hits = [asdict(hit) for hit in result.hits]`；
  2. 按 `(info.repo, info.base_commit)` 缓存并复用 `PythonHitIdentityResolver(info.root, expected_commit=info.base_commit, source_mode="verified_snapshot")`（`info.root` 已由 `ClaudeProjectManager.prepare()` 验证完 manifest 与 commit）；
  3. `resolved = resolver.resolve_hits(raw_hits)`；
  4. `score_query(...)`、`retrieval_stats(...)` 与写入报告的 `hits`（合并 `label`）统一使用 `resolved.hits`；
  5. 在 `evaluation["routes"][self.ROUTE]` 写入 `"identity_resolution_stats": resolved.stats`。

**Steps:**
- [ ] **Step 4.1**：在 `tests/unit/evaluation/test_claude_runner.py` 新增失败测试：模拟 Claude 返回无类前缀的 Python 方法命中（含普通 `def` 行与装饰器行），验证报告中写入 `qualified_name`、`identity_resolution`、`identity_resolution_stats`，且 `metrics["function_recall"] == 1.0`。
- [ ] **Step 4.2**：运行 `pytest tests/unit/evaluation/test_claude_runner.py -q` 确认新增测试失败。
- [ ] **Step 4.3**：修改 `evaluation/claude/runner.py` 接入 `PythonHitIdentityResolver`。
- [ ] **Step 4.4**：运行 `pytest tests/unit/evaluation/test_claude_runner.py -q` 确认全部通过、既有测试零回归。

---

## Task 5：CodeGraph 双模式对齐（`native` vs `aligned`）、Metadata 隔离与在线身份解析

**Files:**
- Modify: `evaluation/codegraph/index.py`, `evaluation/codegraph/runner.py`, `scripts/evaluate_codegraph.py`, `.gitignore`
- Create: `tests/unit/evaluation/test_codegraph_aligned.py`

**Interfaces & Exact Semantics:**
- `.gitignore`：在 `/evaluation/codegraph/outputs/` 后追加 `/evaluation/codegraph/.aligned_sources/`。
- `evaluation/codegraph/index.py`：
  - `VALID_SOURCE_SCOPES = ("native", "aligned")`
  - `SOURCE_SCOPE_POLICY_PROD = "codesense-default:2"`
  - `CodeGraphIndexManager.__init__(..., source_scope: str = "native")`（严格校验 `source_scope in VALID_SOURCE_SCOPES`）；
  - 内存缓存键改为 `(repo, commit, self.source_scope)`；
  - `native` 路径保持不变：
    - 索引目录：`<projects_dir>/<repo>__<commit>/.codegraph`
    - metadata：`<data_root>/.metadata/<repo>__<commit>.json`
    - 历史兼容：判断 reusable 时采用 `previous.get("source_scope", "native") == "native"`，确保现有 44 份无 `source_scope` 的 native metadata **100% 继续复用**；
  - `aligned` 路径严格隔离：
    - 快照目录：`<data_root>/.aligned_sources/<repo>__<commit>`（通过临时目录 + 原子替换构造：从已校验 `HEAD == commit` 且干净的共享检出执行 `git ls-files -z`，仅复制未被 `codesense.source.scope.SourceScope` / `is_test_source()` 排除的文件，绝不改动共享检出工作树或 `.codegraph/`）；
    - metadata：`<data_root>/.metadata/aligned/<repo>__<commit>.json`，强制写入 `source_scope="aligned"`、`source_scope_policy="codesense-default:2"`、`source_checkout_root`、`included_file_count`、`excluded_test_file_count`。
- `evaluation/codegraph/runner.py`：
  - `CodeGraphRunner.__init__(..., exclude_kinds: Sequence[str] = (), raw_query_limit: int = 0)`；
  - 路线名动态确定：`self.route = "codegraph-aligned" if index_manager.source_scope == "aligned" else self.ROUTE`（`native` 保持 `"codegraph-search"`）；
  - 当 `exclude_kinds` 非空时：查询窗口取 `raw_limit = self.raw_query_limit or max(self.limit * 3, 60)`，调用 `self.adapter.search(info.root, query, raw_limit)`，按 `kind not in exclude_kinds` 过滤后再截断至 `self.limit` 并重排 `rank = 1..N`，在 `config` 与单题路线结果中记录 `raw_query_limit`、`exclude_kinds`、`filtered_out_count`；
  - 接入 `PythonHitIdentityResolver`（`native` 用 `git_blob`，`aligned` 用 `verified_snapshot`），先 `[asdict(hit) for hit in filtered_hits]` 再统一评分与序列化，写入 `identity_resolution_stats`。
- `scripts/evaluate_codegraph.py`：
  - 顶部新增 `SOURCE_SCOPE = "native"`、`EXCLUDE_KINDS: tuple[str, ...] = ()`、`RAW_QUERY_LIMIT = 0`；
  - 默认输出路径随 `SOURCE_SCOPE` 区分（如 `codegraph-evaluation-locbench.json` vs `codegraph-aligned-evaluation-locbench.json`），防止误覆盖。

**Steps:**
- [ ] **Step 5.1**：创建 `tests/unit/evaluation/test_codegraph_aligned.py`，先写失败测试：
  1. 历史无 `source_scope` 字段的 native metadata 仍被 `source_scope="native"` 正常复用；
  2. `native → aligned → native` 连续运行均命中各自缓存，零 `index_mismatch`，且共享检出目录无额外改动；
  3. `aligned` 快照彻底排除 `tests/` 与 `*_test.py` 等测试源码，并准确记录 `included_file_count` / `excluded_test_file_count`；
  4. `exclude_kinds=("import",)` 时确认 CLI 收到放大后的 `raw_limit`、过滤后保留完整 `limit` 条并落盘审计字段；
  5. CodeGraph Runner 在线将 Python 无类前缀方法命中经 AST 解析补齐 `qualified_name` 且提升 `function_recall`。
- [ ] **Step 5.2**：运行 `pytest tests/unit/evaluation/test_codegraph_aligned.py -q` 确认失败。
- [ ] **Step 5.3**：更新 `.gitignore`、`evaluation/codegraph/index.py`、`evaluation/codegraph/runner.py` 与 `scripts/evaluate_codegraph.py`。
- [ ] **Step 5.4**：运行 `pytest tests/unit/evaluation/test_codegraph_aligned.py tests/unit/evaluation/test_codegraph_index.py tests/unit/evaluation/test_codegraph_runner.py tests/unit/test_evaluate_codegraph_script.py -q`，确认全部通过。

---

## Task 6：全量质量门禁与 Loc-Bench 真实数据验收

**Steps:**
- [ ] **Step 6.1**：运行代码规范与契约检查：
  ```bash
  conda run -n codesearch ruff check evaluation/hit_identity.py evaluation/benchmark_slices.py evaluation/rescore.py evaluation/claude/runner.py evaluation/codegraph/ scripts/rescore_report.py scripts/evaluate_codegraph.py tests/unit/evaluation/test_hit_identity.py tests/unit/evaluation/test_rescore.py tests/unit/evaluation/test_codegraph_aligned.py
  conda run -n codesearch ruff format --check evaluation/hit_identity.py evaluation/benchmark_slices.py evaluation/rescore.py evaluation/claude/runner.py evaluation/codegraph/ scripts/rescore_report.py scripts/evaluate_codegraph.py tests/unit/evaluation/test_hit_identity.py tests/unit/evaluation/test_rescore.py tests/unit/evaluation/test_codegraph_aligned.py
  conda run -n codesearch pytest tests/contract/test_ql_isolation.py tests/unit/evaluation/test_hit_identity.py tests/unit/evaluation/test_rescore.py tests/unit/evaluation/test_codegraph_aligned.py tests/unit/evaluation/test_claude_runner.py tests/unit/evaluation/test_codegraph_runner.py tests/unit/evaluation/test_codegraph_index.py -q
  ```
- [ ] **Step 6.2**：记录三份历史 Loc-Bench 报告的 SHA256，运行 `conda run -n codesearch python scripts/rescore_report.py` 完成离线复算，核验：
  - 三份原始报告 SHA256 零变化；
  - CodeSense 4 条路线 `Fn@20` / `Fn-MRR` 差值均为 `0.00pp`；
  - Claude 42 题共同集 `Fn@20` 提升至约 57%（含装饰器行），输出完整回填统计与 4 切片对照表；
  - 44 题全量与 42 题共同集均产出独立汇总。
- [ ] **Step 6.3**：将 `scripts/evaluate_codegraph.py` 临时切至 `SOURCE_SCOPE = "aligned"` 跑一次 Loc-Bench 44 题（0 LLM 成本，验收后恢复默认值或留存对齐报告），核验：
  - 产出的 `codegraph-aligned` 报告中测试代码命中数为 `0`；
  - 既有 44 份 native `.metadata/*.json` 保持完整未覆盖。
