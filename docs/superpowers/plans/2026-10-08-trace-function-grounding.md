# Trace Benchmark AST Function Grounding Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在现有命令级 trace benchmark pipeline 中，只把“搜索返回文件 → 后续精确读取代码行 → AST 映射函数 → 更后续实际使用函数 → base commit 校验”全部成立的函数写入 gold。

**Architecture:** 新增只读、按文件缓存的 `FunctionGrounder` 负责 base-commit Java AST 查询；`trace_search` 保留文件级监督逻辑，并增加精确读取范围与待确认函数状态机；query mining 入口在监督前解析仓库并注入 grounder。搜索结果自己的行号和函数声明不再直接产生函数 gold，JSONL 主 schema 与 evaluator 不变。

**Tech Stack:** Python 3.11、dataclasses、tree-sitter `JavaDeclarationScanner`、pytest、ruff

**Spec:** `docs/superpowers/specs/2026-10-08-trace-function-grounding-design.md`

## Global Constraints

- 在已创建的 managed worktree `/Users/huangzhuochen/.codex/worktrees/benchmark-ast-grounding/CodeSense` 中执行；开始代码前从当前 detached HEAD 创建 `codex/benchmark-ast-grounding` 分支。
- 激活 conda 环境 `codesearch` 后运行 Python、pytest 和 ruff。
- 严格 TDD：每项行为先写失败测试并确认按预期失败，再写最小实现。
- 不改变 query prompt、JSONL 主 schema、viewer、evaluator 或 CodeSense 搜索实现。
- 不执行 trace 中的 shell 字符串；只用 `json`、`ast.literal_eval`、`shlex` 和正则解析。
- 无范围读取、解析失败、路径越界、证据歧义和缺少 base commit 均降级为文件级答案，不丢弃 episode。
- 函数 gold 必须同时满足精确读取、未来使用和 base-commit 存在性三个函数级门禁。
- 未确认函数仅保存在内部状态，不写入 `answer` 或 `candidate_answers`。
- 提交前必须通过 `ruff check .`、`ruff format --check .`、`pytest`。

## Review Focus

- 同一个精确读取事件不能确认它自己刚产生的函数候选；Task 3 用“单函数 view 后无未来事件”测试固定该行为。
- 新搜索再次返回同一文件后，旧 episode 的 pending function 不能吸收更晚证据；Task 3 增加 producer supersession 测试。
- 函数名只出现在 tool output、日志或搜索结果中不能算 Agent 使用；Task 3 分别覆盖 tool output 和搜索结果声明。
- trace 文件路径可能缺失、越界或无法解析；Task 1 验证 grounder 返回空且不抛出。
- shell 中的 `grep` 可能是日志管道而不是代码搜索；Task 2 固定 `cd && grep` 为真、`mvn | grep` 为假。

---

## Execution Preflight

- [ ] 在 managed worktree 当前提交上执行 `git switch -c codex/benchmark-ast-grounding`。
- [ ] 运行 `source /opt/anaconda3/bin/activate codesearch && pytest` 建立干净基线；若失败，先报告具体失败并停止实现，不能把既有失败归因于本功能。

### Task 1: Base-commit Java 函数接地器

**Files:**
- Create: `evaluation/function_grounding.py`
- Create: `tests/unit/evaluation/test_function_grounding.py`

**Interfaces:**
- Consumes: `codesense.lang.java.scanner.JavaDeclarationScanner` 的 `Declaration.kind/name/line/end_line`。
- Produces: `FunctionGrounder(repo_root: Path, scanner: JavaDeclarationScanner | None = None)`。
- Produces: `FunctionGrounder.functions_in_range(file: str, start_line: int, end_line: int) -> tuple[str, ...]`。
- Produces: `FunctionGrounder.existing_functions(file: str, functions: Iterable[str]) -> tuple[str, ...]`。

- [ ] **Step 1: 写 `functions_in_range` 的失败测试**

在临时仓库创建包含构造器、`alpha()`、`beta()` 和匿名/内部类方法的 Java fixture，断言：单行范围命中方法；跨范围按源码顺序返回多个不同函数；嵌套声明选择最内层；类字段行返回空。

- [ ] **Step 2: 运行测试并确认 RED**

Run: `pytest tests/unit/evaluation/test_function_grounding.py -v`

Expected: FAIL，因为 `evaluation.function_grounding` 尚不存在。

- [ ] **Step 3: 实现最小 `FunctionGrounder`**

仅扫描 `kind in {"method", "constructor"}`；范围相交条件为
`declaration.line <= requested_end and declaration.end_line >= requested_start`；同一源码位置优先跨度更小的声明；结果按声明起始行排序并按简单名去重。

- [ ] **Step 4: 写安全读取、存在性和缓存失败测试**

覆盖：函数存在性过滤；路径越界；文件缺失；读取/扫描异常；同一文件被两个 API 连续访问时 scanner 只调用一次。

- [ ] **Step 5: 运行新增测试并确认 RED**

Run: `pytest tests/unit/evaluation/test_function_grounding.py -v`

Expected: 新增安全/缓存测试 FAIL，范围测试保持 PASS。

- [ ] **Step 6: 实现安全读取与逐文件缓存**

resolve 后要求目标仍位于 `repo_root`；异常返回空 tuple；缓存每个规范化文件路径的 callable spans，包括失败后的空结果。

- [ ] **Step 7: 运行 Task 1 测试并确认 GREEN**

Run: `pytest tests/unit/evaluation/test_function_grounding.py -v`

Expected: PASS。

- [ ] **Step 8: 提交 Task 1**

```bash
git add evaluation/function_grounding.py tests/unit/evaluation/test_function_grounding.py
git commit -m "feat(evaluation): add Java function grounder"
```

### Task 2: Shell 搜索事件识别

**Files:**
- Modify: `evaluation/trace_search.py:604-634`
- Modify: `tests/unit/evaluation/test_trace_search.py`

**Interfaces:**
- Consumes: 现有 `_is_search_call(call: ToolCall) -> bool`。
- Produces: `_contains_search_command(action: str) -> bool` 对 shell 控制段的确定性判断；不新增公共 API。

- [ ] **Step 1: 写 shell 搜索识别失败测试**

通过公共 `is_search_event()` 断言：

```python
assert is_search_event(bash("cd /workspace/repo && grep -R Retry src/main/java"))
assert is_search_event(bash("cd /workspace/repo; find src/main/java -name '*.java'"))
assert not is_search_event(bash("mvn test | grep ERROR"))
```

同时覆盖 JSON/Python-literal 包装和 malformed quote 安全返回 false。

- [ ] **Step 2: 运行定向测试并确认 RED**

Run: `pytest tests/unit/evaluation/test_trace_search.py -k "search_command" -v`

Expected: `cd ... && grep/find` 用例 FAIL，已有直接搜索用例保持 PASS。

- [ ] **Step 3: 实现控制段解析**

使用 `shlex.shlex(..., punctuation_chars=";&|")` 切分，只检查命令开头及 `&&`、`||`、`;` 后第一个 token 是否为 `find/grep/rg`；不检查单管道 `|` 后的命令。保留现有 JSON、literal 和 `_COMMAND_KEYS` 递归解包。

- [ ] **Step 4: 运行 Task 2 测试并确认 GREEN**

Run: `pytest tests/unit/evaluation/test_trace_search.py -k "search_command or find_search_episodes" -v`

Expected: PASS。

- [ ] **Step 5: 提交 Task 2**

```bash
git add evaluation/trace_search.py tests/unit/evaluation/test_trace_search.py
git commit -m "fix(evaluation): recognize chained source searches"
```

### Task 3: 严格的读取范围与未来使用函数监督

**Files:**
- Modify: `evaluation/trace_search.py:69-267, 435-577`
- Modify: `tests/unit/evaluation/test_trace_search.py`

**Interfaces:**
- Consumes: Task 1 的 `FunctionGrounder.functions_in_range()` 与 `existing_functions()`。
- Produces: `supervise_search_episodes(case: TraceCase, *, grounder: FunctionGrounder | None = None) -> SupervisionBatch`。
- Internal: `ReadSpan(file: str, start_line: int, end_line: int)`。
- Internal: `PendingFunction(file: str, function: str, producer_anchor: int, read_event_index: int)`。

- [ ] **Step 1: 写精确读取解析失败测试**

用真实 supervision 行为覆盖结构化 `view_range`、`sed -n 'N,Mp' file`、`sed -n 'Np' file`；断言无范围 `view/cat`、无法唯一确定文件的命令不会产生函数候选。

- [ ] **Step 2: 写严格函数门禁失败测试**

构造临时 Java repo 和 `FunctionGrounder`，覆盖：

- 搜索结果直接含 `Foo.java:line: public void alpha()`，之后整文件打开并明确引用 `alpha`，
  但没有精确范围读取，gold 仍为 `functions=()`；
- 单函数 `view_range` 后没有未来事件，仍为文件级 gold；
- 单函数 `view_range` 后明确搜索/引用 `Foo.alpha`，得到 `("alpha",)`；
- 多函数范围后只使用 `alpha`，只提升 `alpha`；分别使用两者时提升二者；
- 后一个更窄读取确认前一个范围中的函数，但不能自证它新产生的 pending；
- 函数名只出现在 tool output 时不确认；
- edit/final answer 只能确认读取过且在 base commit 已存在的函数，新增函数被拒绝。

- [ ] **Step 3: 运行严格门禁测试并确认 RED**

Run: `pytest tests/unit/evaluation/test_trace_search.py -k "ground or pending or read_span" -v`

Expected: FAIL，因为 supervision 尚无 grounder/pending 状态。

- [ ] **Step 4: 实现读取范围提取**

将现有 `_read_range()` 收敛为返回文件与闭区间的 `_read_span(event) -> ReadSpan | None`；解析 `view_range` 时要求同时得到唯一 Java 路径；解析直接 `sed -n` 时支持单行和范围，不执行命令。

- [ ] **Step 5: 实现 pending function 状态机**

事件处理顺序固定为：先用当前事件确认更早 pending，再记录当前事件的文件级 UsageEvidence，最后从当前精确读取创建新 pending，确保事件不能自证。确认只接受主动搜索、后续精确读取、限定文件的 assistant 引用、已有函数编辑或正向最终回答。

- [ ] **Step 6: 写 producer supersession 失败测试**

旧 episode 读取并产生 pending 后，让新搜索再次返回同一文件；再引用该函数。断言旧 episode 不获得函数，新 episode 也因缺少属于自己的精确读取而不获得函数。

- [ ] **Step 7: 实现最近 producer 归属检查**

确认 pending 前检查它的 `producer_anchor` 仍对应当前事件之前该文件的最近搜索 producer；否则丢弃该 pending 的后续确认机会。

- [ ] **Step 8: 运行 Task 3 与既有 trace-search 测试并确认 GREEN**

Run: `pytest tests/unit/evaluation/test_trace_search.py -v`

Expected: PASS；未注入 grounder 的既有测试行为不变。

- [ ] **Step 9: 提交 Task 3**

```bash
git add evaluation/trace_search.py tests/unit/evaluation/test_trace_search.py
git commit -m "feat(evaluation): ground functions from confirmed trace reads"
```

### Task 4: Query mining 与仓库注入

**Files:**
- Modify: `evaluation/query_mining.py:139-205`
- Modify: `scripts/mine_trace_queries.py:102-174`
- Modify: `tests/unit/evaluation/test_query_mining.py`
- Modify: `tests/unit/test_mine_trace_queries_script.py`

**Interfaces:**
- Consumes: Task 1 的 `FunctionGrounder`；现有 `resolve_repo(repo, base_commit)` 与 `clean_record(row, repo_root)`。
- Produces: `mine_queries(case, generator, *, prompt_version="trace-search-v3", grounder: FunctionGrounder | None = None) -> MiningBatch`。
- Produces: `_run_cases()` 按 `(repo, base_commit)` 复用同一个 repo root 和 grounder。

- [ ] **Step 1: 写 query-mining 注入失败测试**

monkeypatch `supervise_search_episodes`，调用 `mine_queries(..., grounder=sentinel)`，断言 sentinel 原样传入；未传 grounder 时断言为 `None`，生成的 query/prompt/schema 不变。

- [ ] **Step 2: 运行测试并确认 RED**

Run: `pytest tests/unit/evaluation/test_query_mining.py -k "grounder" -v`

Expected: FAIL，因为 `mine_queries` 尚无 grounder 参数。

- [ ] **Step 3: 实现最小参数透传**

只扩展函数签名并调用 `supervise_search_episodes(case, grounder=grounder)`；不改 prompt 和 `PreparedQuery`。

- [ ] **Step 4: 写脚本编排失败测试**

覆盖：同一 `(repo, commit)` 两条 case 只调用一次 `resolve_repo`、只构造一个 grounder；mine 前已经注入；同一 root 继续用于 `clean_record`；缺少 commit 不解析；resolve 异常只记录一次并以 `grounder=None` 降级；dry-run 不解析仓库。

- [ ] **Step 5: 运行脚本测试并确认 RED**

Run: `pytest tests/unit/test_mine_trace_queries_script.py -k "grounder or pinned_revision or dry_run" -v`

Expected: 新增缓存/降级测试 FAIL。

- [ ] **Step 6: 重排 `_run_cases()` 编排顺序**

在调用 `mine_queries` 前解析并缓存 repo root 与 grounder；删除“生成后才首次解析仓库”的重复路径；解析失败缓存失败 key，避免同一仓库重复 clone/重复计数；dry-run 保持现状。

- [ ] **Step 7: 运行 Task 4 测试并确认 GREEN**

Run: `pytest tests/unit/evaluation/test_query_mining.py tests/unit/test_mine_trace_queries_script.py -v`

Expected: PASS。

- [ ] **Step 8: 提交 Task 4**

```bash
git add evaluation/query_mining.py scripts/mine_trace_queries.py tests/unit/evaluation/test_query_mining.py tests/unit/test_mine_trace_queries_script.py
git commit -m "feat(evaluation): inject revision function grounding"
```

### Task 5: 回归验证与 benchmark 质量报告

**Files:**
- Modify: `CHANGELOG.md`
- No committed benchmark output files

**Interfaces:**
- Consumes: Tasks 1–4 的完整 pipeline。
- Produces: 通过全部质量门禁的阶段一实现，以及一份在最终回复中报告、不提交到仓库的样本前后对比。

- [ ] **Step 1: 运行 evaluation 定向测试**

Run: `pytest tests/unit/evaluation tests/unit/test_mine_trace_queries_script.py -v`

Expected: PASS。

- [ ] **Step 2: 运行格式与静态检查**

Run: `ruff check .`

Expected: PASS。

Run: `ruff format --check .`

Expected: PASS。

- [ ] **Step 3: 运行完整测试套件**

Run: `pytest`

Expected: PASS；任何与本改动无关的既有失败也必须在交付报告中逐项列出。

- [ ] **Step 4: 对本地 Open-SWE Java 小样本做只读质量对比**

不调用新的 LLM，不提交 `outputs/`。对同一批已缓存 repo/commit 分别统计修改前后：文件级 eligible episode 数、含函数 gold 的 episode 数、函数总数、因缺少精确读取而保持文件级的数量、因缺少未来使用而保持文件级的数量、base commit 不存在函数数量。

- [ ] **Step 5: 更新 CHANGELOG**

只记录完整功能：严格的读取范围函数接地、未来使用确认、base-commit 校验和 chained shell search 支持；不记录中间重构细节。

- [ ] **Step 6: 再次运行最终三关**

Run: `ruff check . && ruff format --check . && pytest`

Expected: 全部 PASS。

- [ ] **Step 7: 提交最终文档与验证改动**

```bash
git add CHANGELOG.md
git commit -m "docs: record trace function grounding"
```

- [ ] **Step 8: 请求整分支 code review**

使用 `superpowers:requesting-code-review` 对照 spec、plan 和实际 diff 做一次整分支审查；修复阻塞问题并重跑最终三关后，才进入合并 `dev` 的 finishing 流程。
