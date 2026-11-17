# CodeGraph Search Baseline Implementation Plan

> 本文保留首次实现时的步骤。2026-11-02 用户批准共享 evaluation/projects 源码，
> 原生索引放项目 .codegraph/，准备记录移至 CodeGraph .metadata/；现行调整见
> [共享源码计划](2026-11-02-codegraph-shared-projects.md) 与更新后的 spec。

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将固定发布版本的 CodeGraph 原生 query CLI 接入现有 benchmark，隔离索引并复用评分与 viewer。

**Architecture:** 原生 CLI 负责检索，Python adapter 在命令返回处停止计时，然后解析 JSON。
index manager 在 evaluation/codegraph/projects/ 下准备独立 checkout；runner 依赖共享评分/
汇总模块，并将报告和原始输出写入 evaluation/codegraph/outputs/。

**Tech Stack:** Python ≥3.10、标准库 subprocess/json/pathlib/dataclasses/time、pytest、ruff；
外部依赖为运行前准备的固定发布版本 CodeGraph CLI。

**Spec:** [2026-11-01-codegraph-search-baseline-design.md](../specs/2026-11-01-codegraph-search-baseline-design.md)

状态：用户已授权实施，Tasks 1–5 已完成。CLI 由用户手动安装，未请求 Git 提交；提交步骤保留未勾选。
原生验收范围为 CodeGraph 1.6.2 小型 Java fixture，非完整真实 benchmark。

## Global Constraints

- 使用固定版本的已发布 CLI，不要求 clone 或自行构建 CodeGraph 工具源码。
- 不通过 Agent 或 MCP 调用，不进行 LLM 改写、多轮搜索、自动重试或降级。
- 暂不接入 explore；每条有效 query 只执行一次 codegraph query，route 为 codegraph-search。
- 源码副本、.codegraph/、索引准备记录和输出均限制在 evaluation/codegraph/ 下，测试使用隔离临时根。
- search_elapsed 仅记录启动命令到退出并收齐原始 bytes；解码、解析、转换、评分、落盘、viewer 均不计入。
- 用户要求调试入口采用顶部手动参数，参考 scripts/evaluation.py；main() 再注入构造函数，不新增配置文件、不写开发机绝对路径；import 不执行 IO。
- 实现前激活 conda codesearch，提交前通过 ruff check .、ruff format --check .、pytest。
- 保留现有 query_mining/test_query_mining 改动，不纳入本功能的实现提交；CHANGELOG 只按本功能区块 stage，不能夹带其他未提交记录。
- 遇到尚未明确且会改变实现方式的设计约束立即停止，与用户讨论，不代为扩展范围。

## Review Focus

1. 非 ASCII、空格、引号、前导连字符必须作为一条 query 传给 CLI，不经过 shell。（Task 2）
2. 解码/JSON 解析即使很慢，也不能增大 search_elapsed；兼容字段不能重新包围 adapter 计时。（Task 2/4）
3. 缓存 checkout 的 HEAD、索引身份与目录根必须验证，拒绝复用 CodeSense 路径。（Task 3）
4. 零命中与错误严格区分；失败无 metrics，准备失败没有搜索耗时。（Task 1/4）
5. 独立报告能被现有离线 viewer 读取；公共提取不改变 CodeSense 评分、降级和计时。（Task 1/4/5）

---

## Task 1: 提取共享评分与报告，保持旧入口兼容

**Files:**
- Create: evaluation/retrieval_metrics.py
- Create: evaluation/retrieval_report.py
- Modify: scripts/evaluation.py
- Create: tests/unit/evaluation/test_retrieval_metrics.py
- Create: tests/unit/evaluation/test_retrieval_report.py
- Preserve and run: tests/unit/test_evaluation_script.py

**Interfaces:**
- Consumes: 当前 _score、_location_metrics、gold 校验、_trace_coverage、_summarize 和纯 helper。
- Produces: score_query(hits, answers, candidate_answers, *, trace_answers=(), include_test_files) → (metrics, labels)，
  location_metrics(hits, locations, *, include_test_files) → dict，gold_problems(record, root) → list，
  primary_gold_invalid(answers, problems) → bool，scoreable_locations(locations, *, include_test_files) → list。
- Produces: trace_coverage(cases, routes, *, include_test_files) → list，
  summarize(cases, routes, *, trace_coverage=()) → dict，latency_stats(values) → dict。
- 序列化 report 为 dict；hits 仅依赖 file/name/kind 等属性或现有 mapping 契约，不依赖整数 ID。
- 原脚本用同名 import alias 或薄委托保留当前下划线 helper 的测试/调用兼容性。

- [x] **Step 1: 写共享评分失败测试。** 固定现役输入期望：文件/函数/类命中各 1、首个 gold 文件在
  第 2 个 hit 时 assert metrics["mrr"] == 0.5；缺函数/类 gold 时 assert 相应 F1 is None；
  candidate 只改变标签；原有 file_exist/function_exist/class_exist 与测试 gold 门禁保持原样。
- [x] **Step 2: 写报告失败测试。** [] 的正常结果含 metrics 且 completed=1；只有 error 的结果
  completed=0/errors=1；带 fallback 的旧结果仍保留质量分数与 route_fidelity=false。
  给 CodeGraph route 输入 search_elapsed=[1,3] 时 assert median == 2，nearest-rank P95 == 3。
  旧 route 没有 search_elapsed 时，报告与当前 fixture 完全相同，不增加或改变其计时语义。
- [x] **Step 3: 运行确认 RED。** Run: pytest tests/unit/evaluation/test_retrieval_metrics.py tests/unit/evaluation/test_retrieval_report.py -q。
  Expected: 新公共接口缺失导致失败。
- [x] **Step 4: 等价提取公共模块。** 不重写评分算法、不修订 kinds 或 hit 过滤政策。公共 metrics
  自包含必要路径/集合 helper；report 依赖 metrics。旧脚本删除被替代函数体并保留兼容入口。
  summarize 仅在结果有 search_elapsed 时增加对应分布；既有 elapsed/wall_elapsed 汇总不改。
- [x] **Step 5: 验证 GREEN。** Run: pytest tests/unit/evaluation/test_retrieval_metrics.py tests/unit/evaluation/test_retrieval_report.py tests/unit/test_evaluation_script.py -q。
  Expected: 全部 PASS，旧评分/降级/延迟断言保持不变。
- [ ] **Step 6: 在允许提交时单独提交。** 只 stage 本任务文件，提交信息 feat(evaluation): share retrieval scoring and reports。

## Task 2: 原生命令、精确计时与 JSON 适配

**Files:**
- Create: evaluation/codegraph/__init__.py
- Create: evaluation/codegraph/models.py
- Create: evaluation/codegraph/adapter.py
- Create: tests/unit/evaluation/test_codegraph_adapter.py
- Create: tests/integration/evaluation/test_codegraph_cli.py

**Interfaces:**
- Produces frozen dataclass CommandResult(argv: tuple[str,...], returncode: int, stdout: bytes,
  stderr: bytes, elapsed: float)。
- Produces frozen dataclass CodeGraphHit(rank: int, symbol_id: str, name: str, kind: str,
  file: str, line: int, score: float, why: str="")。
- Produces frozen dataclass CodeGraphSearchResult(query: str, hits: tuple[CodeGraphHit,...],
  command: CommandResult, route: str="codegraph-search")；search_elapsed 属性只读取 command.elapsed。
- Produces CodeGraphError(kind: str, message: str, *, command: CommandResult | None)；
  可携带超时/取消后的部分输出和已消耗时间，不混用准备成本与搜索成本。
- Produces CodeGraphAdapter(executable: str, *, query_timeout: float, index_timeout: float)。
- Methods: read_version() → str；initialize(root: Path) → CommandResult；reindex(root: Path) → CommandResult；
  status(root: Path) → CommandResult；search(root: Path, query: str, limit: int) → CodeGraphSearchResult。
- 原生命令分别为 --version、init ROOT --yes、index ROOT --quiet、status ROOT --json；
  search 使用 spec 的 query argv，不添加未约定的类型过滤。
- 初始化和 status 解析发生在 index manager；adapter 公共方法只执行该方法对应命令。

- [x] **Step 1: 写输出与参数失败测试。** 输入两个 node，assert symbol_id == "n1"、rank == 1，
  分数和顺序与 JSON 相同，method 保留原值，路径相对于 root；[] 返回 hits == ()。
  使用含空格/引号/中文/前导连字符的 query，断言它在 argv 中只有一个参数且 shell=False。
- [x] **Step 2: 写计时及协议失败测试。** 注入/替换单调时钟：命令用时 2 秒，解码/解析再推进
  100 秒，assert result.search_elapsed == 2。覆盖混入日志、缺字段、布尔行号/分数、
  非有限数值、超过 K、父目录/符号链接越界。成功 stderr 截断提示不改变成功状态；非零退出
  即使 stdout 是 [] 仍抛 command_error。空 query、K≤0、非有限/非正超时在启动前失败。
- [x] **Step 3: 用本地假 CLI 写进程集成失败测试。** 临时可执行脚本按 argv 返回固定 bytes，
  测试成功、stderr、非零退出、等待超时、取消以及父子进程均被回收。无需安装或联网。
- [x] **Step 4: 确认 RED。** Run: pytest tests/unit/evaluation/test_codegraph_adapter.py tests/integration/evaluation/test_codegraph_cli.py -q。
  Expected: 适配接口缺失或新行为断言失败。
- [x] **Step 5: 实现最小 adapter。** 用 Popen/communicate 接收 bytes，命令前后立即取时钟；
  完成计时后才解码和 json.loads。独立会话处理超时/KeyboardInterrupt 的进程组清理。
  成功 stdout 必须整体为数组；坏行整次失败；不排序、不重试、不补齐。
  read_version/init/reindex/status 使用各自参数，不能在 search 中夹带这些命令。
- [x] **Step 6: 验证 GREEN。** Run 同 Step 4。Expected: 全部 PASS，所有子进程已回收。
- [ ] **Step 7: 在允许提交时单独提交。** 只 stage 本任务文件，提交信息 feat(evaluation): adapt native CodeGraph query CLI。

## Task 3: 独立 checkout、init 与索引复用

**Files:**
- Create: evaluation/codegraph/index.py
- Extend: evaluation/codegraph/models.py
- Modify: .gitignore
- Create: tests/unit/evaluation/test_codegraph_index.py

**Interfaces:**
- Consumes: Task 2 的 adapter 初始化/重建/状态方法、CodeGraphError 和 CommandResult。
- Consumes: evaluation.repo_cache.resolve_repo(repo, base_commit, projects_dir)，不传手工映射。
- Produces frozen IndexInfo(repo: str, base_commit: str, root: Path, index_dir: Path,
  tool_version: str, reused: bool, prepare_elapsed: float)。
- Produces CodeGraphIndexManager(adapter, *, data_root: Path, projects_dir: Path,
  expected_version: str)；prepare(repo: str, base_commit: str, *, rebuild: bool=False) → IndexInfo。
- data_root 是 evaluation/codegraph/；测试显式传 tmp_path 下的同名根。projects_dir 及返回 root
  resolve 后必须在该根内；metadata 放 projects_dir/.metadata/。运行参数由入口顶部取值并注入。

- [x] **Step 1: 写隔离失败测试。** 同 repo 两个 commit 产生不同 root/index；对旧 CodeSense
  项目路径做目录快照后 prepare，assert 快照未变。缓存 HEAD 失配和 root/输出路径逃逸失败。
- [x] **Step 2: 写生命周期失败测试。** 首次无索引时只 init 一次，连续 prepare 同身份复用；
  命令失败/中断无 ready metadata。版本或记录失配默认 index_mismatch；rebuild 只作用于
  adapter 管理目录。status JSON 的 initialized=true、projectPath 与 root 一致且版本匹配才就绪。
  缺 base_commit、脏 tracked 源码和额外源码输入拒绝；.codegraph/ 生成物不误判为源码。
- [x] **Step 3: 确认 RED。** Run: pytest tests/unit/evaluation/test_codegraph_index.py -q。
  Expected: manager/IndexInfo 未定义或生命周期断言失败。
- [x] **Step 4: 实现 manager 与忽略规则。** 利用既有 repo_cache，核对完整 HEAD；显式执行
  init，状态成功后原子写 metadata，按身份缓存结果/错误。通过状态命令验证固定版本 flags，
  不直接改数据库、不新增搜索期 sync。将 /evaluation/codegraph/projects/ 和
  /evaluation/codegraph/outputs/ 加入忽略；不忽略适配代码、README 或 tests。
- [x] **Step 5: 验证 GREEN。** Run: pytest tests/unit/evaluation/test_codegraph_index.py tests/unit/evaluation/test_repo_cache.py -q。
  Expected: 全部 PASS，旧 repo_cache 行为不变，隔离目录之外无副作用。
- [ ] **Step 6: 在允许提交时单独提交。** 只 stage 本任务文件，提交信息 feat(evaluation): isolate CodeGraph checkouts and indexes。

## Task 4: 批量 runner、薄入口与 viewer 兼容报告

**Files:**
- Create: evaluation/codegraph/runner.py
- Create: scripts/evaluate_codegraph.py
- Create: tests/unit/evaluation/test_codegraph_runner.py
- Create: tests/unit/test_evaluate_codegraph_script.py

**Interfaces:**
- Consumes: Task 1 的 metrics/report，Task 2 的 adapter，Task 3 的 manager/IndexInfo。
- Produces CodeGraphRunner(adapter, index_manager, *, limit: int, query_limit: int,
  include_test_files: bool, rebuild_index: bool)。
- Method: run(benchmark: Path, output_dir: Path) → Path（report.json）；输出根必须在 data_root 内。
- Script main() → int，读取 spec 第 4 节的顶部常量，解析数据路径并注入构造函数，再调用 runner。
  不引入 argparse 或另一套命令行覆盖值；支持直接在 IDE 中运行。
- 报告 route key 为 codegraph-search；elapsed、wall_elapsed 为 search_elapsed 的兼容副本，
  latency_scope=cli_command。CodeSense 既有字段保持其原义。

- [x] **Step 1: 写 runner 失败测试。** 三条记录中两条同 repo/commit，assert prepare 缓存复用、
  每有效 query 搜索一次；文件/函数/类评分与公共 metrics 完全相同。gold 无效为 skipped。
  一项目准备失败其他继续，失败记录无 metrics 且搜索耗时为 None；[] 为成功零命中。
- [x] **Step 2: 写计时与输出失败测试。** adapter 搜索 command.elapsed=2，解析、评分及保存
  各自推进测试时钟，assert 三个计时字段仍为 2；raw 文件包含原始 stdout/stderr。
  带 ../ 的 query_id 不作为文件名。版本、完整源码 commit、参数、benchmark 摘要与样本清单
  均可审计；取消时保存部分 report、run_status=cancelled，后续 query 不执行。
- [x] **Step 3: 写入口/viewer 失败测试。** import 脚本不启动 CLI、不读 benchmark；
  修改模块的顶部参数再调用 main()，断言 BENCHMARK、CODEGRAPH_BIN、SEARCH_LIMIT、QUERY_LIMIT、
  路径、版本和超时原样传到相应构造函数/runner；版本为空时启动前失败。
  相对数据路径按仓库根解析，从其他 cwd 运行也不改变目录位置；入口能导入仓库 evaluation 包，
  避免 scripts/evaluation.py 名称遮蔽。
  read_evaluation_report(report_path) 能读取该报告，route 为 codegraph-search、hits 和指标不丢失。
- [x] **Step 4: 确认 RED。** Run: pytest tests/unit/evaluation/test_codegraph_runner.py tests/unit/test_evaluate_codegraph_script.py -q。
  Expected: 新 runner/入口缺失或契约断言失败。
- [x] **Step 5: 实现 runner 与薄入口。** JSONL 选择与验证先于搜索；复用共享 gold/指标/汇总。
  raw 以 case 序号落盘；错误保留 kind/阶段/耗时/原始证据，正常失败继续，取消则停止。
  脚本顶部集中定义手动参数，main() 做路径解析和构造函数注入；业务包不反向 import 脚本参数。
  不在 adapter 外围重新测搜索时间，不启动新实时服务，不引入通用 backend 框架。
- [x] **Step 6: 验证 GREEN。** Run 同 Step 4，并运行 pytest tests/unit/evaluation/test_evaluation_viewer.py tests/unit/test_evaluation_script.py -q。
  Expected: 全部 PASS，新报告兼容、旧入口行为不变。
- [ ] **Step 7: 在允许提交时单独提交。** 只 stage 本任务文件，提交信息 feat(evaluation): evaluate CodeGraph search on trace benchmarks。

## Task 5: 固定原生版本契约验收与整体回归

**Files:**
- Update after actual verification: evaluation/codegraph/README.md
- Update after actual verification: CHANGELOG.md、evaluation/README.md
- Evidence only, ignored: evaluation/codegraph/outputs/<run_id>/

**Interfaces:**
- Consumes: Tasks 1–4 的已实现入口和用户/执行环境提供的固定发布版本、CLI 路径与超时参数。
- Produces: 真实 CLI 契约与小样本报告；更新文档中的实现/未实现状态，不把假 CLI 结果当真实验证。

- [x] **Step 1: 检查前置条件。** 在 codesearch 环境核对已安装的固定版本及帮助输出；
  未提供版本或无法准备兼容 CLI 时明确停止，不改用浮动 latest、SDK、MCP 或源码构建。
  单独准备 CLI，不能为本评测运行 Agent 安装器；安装时间不计搜索时间。
- [x] **Step 2: 验证原生协议。** 在专属 projects 内准备小型 Java fixture 的固定 commit，
  实测 init/status/query 的参数、-- 分隔符、JSON、字符串 ID、stderr 和索引复用；
  用 --limit 20 搜索一次并核对归一化顺序。实际不支持 spec 的命令/语义时立即与用户讨论。
- [x] **Step 3: 执行小样本评测。** 在入口顶部填写 BENCHMARK、CODEGRAPH_VERSION、QUERY_TIMEOUT、
  INDEX_TIMEOUT、OUTPUT 等值后直接运行脚本；独立查看 report 与 raw，确认准备阶段与解析/评分不进入
  search_elapsed，旧 CodeSense 目录无变化，离线 viewer 可读取。
- [x] **Step 4: 整体验证。** Run: ruff check .；ruff format --check .；pytest。
  Expected: 均通过。端口绑定受沙箱限制时按实际权限解决或清楚报告限制，不能修改 viewer
  测试来掩盖；CodeGraph 适配的本地假 CLI 测试仍须实际运行。
- [x] **Step 5: 更新事实状态。** 根据实际结果记录已安装版本、契约验证和真实测量范围；
  未完成的原生验收不得标完成。只提交代码/文档/测试，raw、目标源码、索引和结果不提交。

## 计划自查与执行边界

- 覆盖关系：公共评分/汇总 → Task 1；命令/计时/JSON → Task 2；目录/索引 → Task 3；
  编排/报告/viewer → Task 4；真实 CLI/回归 → Task 5。
- 类型关系：CommandResult.elapsed 是唯一原生命令计时来源；SearchResult.search_elapsed
  只转发它；runner 不重新测量并把它复制到报告兼容字段。
- 每项先 RED 后 GREEN，真实 CLI 验收与假 CLI 测试分开；源码变动与运行时准备不混提交。
- 本计划只允许实施已确认 spec。用户要求：遇到不确定的设计约束立即停下来讨论。
- 用户已确认设计并授权实施；当前变更保留在工作区，未提交。
- 审阅修复：可选 gold 字段按旧 evaluator 归一化；拒绝指向专属索引目录外的数据库符号链接，复用与重建均受检查。


## 最终验收记录（2026-11-01）

- 用户手动安装 CodeGraph 1.6.2；真实帮助输出不支持 --local-only，已停下讨论并按用户确认改用 init ROOT --yes。
- 在专属目录的小型 Java fixture 上验证原生 init/status/query、正常命中、零命中、脚本报告与跨运行索引复用。完整真实 benchmark 尚未运行。
- 独立审阅发现的可选 gold 空值中断和数据库符号链接越界问题，均先补失败回归再修复；新增 6 个用例通过。
- 最终 ruff check .、ruff format --check .、git diff --check 通过；pytest：1088 passed、43 deselected、48 个现有 tree_sitter 弃用警告。
- 所有改动保留在工作区，未暂存或提交；既有 query_mining 改动保留。
