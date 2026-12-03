# Source Scope Review Fixes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. 复选框记录实际完成情况；已获实施授权，不提交或推送。

**Goal:** 修复本地源码范围裁决、子模块准备及诊断的审核问题，保持既有解析与检索能力不变。

**Architecture:** 新增内部 matcher 封装每个仓库规则域的原生 GitIgnoreSpec 裁决；scope 管理默认黑名单、定向通路、CLI 授权和受控逻辑排除。discovery 与 prepare 共用验证后的 Git 所属信息，先处理本地内容事实，再决定是否补全及输出最终诊断。

**Tech Stack:** Python >=3.10、pathspec>=0.12.1,<1、filelock>=3.13,<4、现有 pytest/ruff、仅本地 Git fixtures；不增加依赖。

**Spec:** [修订后的审核问题修复设计](../specs/2026-12-02-source-scope-review-fixes-design.md)，背景见[初始范围设计](../specs/2026-12-02-git-submodule-support-design.md)。本稿在现有未提交实现上增量修复，不重跑初始建设计划。

**Revision:** 2026-12-03，六项任务按第三轮审核后的方案实施，执行结果及独立代码审阅修复见文末记录。

## Global Constraints

- 先激活 conda `codesearch`。密钥仅用既有环境变量，不写入代码、文档示例或日志。
- 只改变文件选择和相关诊断；不改 parser、scan/scan_file、构图、postings、检索、评分、评估下载器、外部 baseline 或 `codesense/ql`。
- 参数继续由 CLI → SourcePolicy 注入，不增加 CLI 参数、项目配置或本机路径。
- 以已有本地源码为基础；无 Git 或没有 git 可执行程序时仍正常扫描；只对范围内明确缺失且可安全初始化的子模块尝试补全。
- 不覆盖已有内容，不使用 --remote、force、reset 或 clean；锁内重查、原有预算和进程清理约束保留。
- 仓库内 global(0) < info(10) < gitignore(20)；跨仓库由更深已验证规则域的明确结果裁决；父精确文件反向规则也不覆盖子仓库自身排除，CLI include 可覆盖软约束。
- traverse-only 不读取内部 .gitignore，也不通过 Git 元信息旁路读取。通用 !*.py / !**/*.py 不创建全局通路。
- 仅使用 pathspec 公开 Pattern、GitWildMatchPattern.match_file、GitIgnoreSpec.check_file 接口，不读取 regex/ps_d，不调用私有 _match_file，不重写模式。
- 策略版本 source-scope:2；Index FORMAT_VERSION 不变。旧索引可读，修正范围需手动重建；查询不补全或联网。
- 每项测试先观察失败再实现；预期失败必须指向本项缺陷。门禁为 ruff check .、ruff format --check .、pytest；外部环境或既有失败单列，不能删测试或改评估让门禁变绿。
- 保留所有既有未提交修改，不提交、不推送；任务完成后保留可审阅 diff。

## Review Focus

1. 父目录反向规则与子 info/exclude 的目录规则发生冲突，以及规则加载次序变化；Task 1 测试文件、目录、精确文件和反向加载次序。
2. * / vendor/* / vendor/** 与目录 include、多重阻挡及文件白名单组合；Task 2 分别验证解除范围、兄弟剪枝和后代新规则。
3. 空或损坏的嵌套 .git 回退到父仓库，间接读到通路 .gitignore；Task 3 拦截读取和元信息调用并验证所属缓存键。
4. 原始声明 path=. 与用户根恰好等于合法子模块，以及逻辑别名排除；Task 4 在三种模式验证，并检查缓存失效。
5. 无效 URL／禁止传输／锁内其他进程已填充消耗名额，或诊断先回调后被改写；Task 5 验证真实调用次数、下一模块机会及回调/report 完全相同。

---

## 文件与职责

| 文件 | 操作与职责 |
| --- | --- |
| `codesense/source/matcher.py` | 新增内部规则、ScopedPattern、仓库规则域和匹配证据；不访问文件系统或启动 Git。 |
| `codesense/source/scope.py` | 接入 matcher；定向通路、目录 include、逻辑排除、综合目录决策及缓存。 |
| `codesense/source/git.py` | Git 所属验证、传输预检、Ref 路径/URL 读取；类型化错误。 |
| `codesense/source/discovery.py` | 使用综合决策；登记合法规则域；统一本地内容事实检查和独立入口诊断。 |
| `codesense/source/prepare.py` | 共享所属约束、受控排除、初始化计数与最终诊断。 |
| `codesense/source/models.py` | 保持现有外部 dataclass 字段，仅更新策略版本。 |
| `tests/unit/source/test_matcher.py` | 新增公开 matcher、跨仓库及原生对照测试。 |
| `tests/unit/source/{test_scope,test_git,test_discovery,test_prepare}.py` | 增量测试各项缺陷及反例。 |
| `tests/unit/source/conftest.py` | 必要的本地 fixture 扩展，屏蔽宿主 Git ignore/config 干扰。 |
| `tests/unit/indexing/test_source_scope.py`、`tests/unit/test_project_source_scope.py` | 验证同清单同事实、新旧报告、诊断持久化与查询不联网。 |
| `README.md`、`CHANGELOG.md` | 完成功能后一次性说明最终用户行为和重建要求。 |

依赖顺序：Task 1 → Task 2；Task 3 使用 Task 1 的规则域登记，并验证 Task 2 通路；Task 4 使用 Task 2 缓存；Task 5 依赖 Task 3、4；Task 6 做整体契约和兼容验证。执行顺序即下列顺序。

### Task 1: 原生匹配与仓库规则域

**Files:** Create `codesense/source/matcher.py`, `tests/unit/source/test_matcher.py`；Modify `codesense/source/scope.py`, `tests/unit/source/test_scope.py`。

**Interfaces:**

- `GitRule`（内部 frozen dataclass）：`rule_id: int, repository: Path, base: Path, text: str, origin: str, priority: int, line_index: int`，持有编译后的 GitWildMatchPattern；同一规则在一次 scope 生命周期内 ID 稳定。
- `RuleMatchEvidence(rule_id: int, repository: Path, candidate_path: str, is_dir: bool, ignored: bool)`；没有 matched_anchor 或 regex 结果字段。
- `GitRuleMatcher(root: Path)`，提供 `add(rule: GitRule) -> None`、`check(path: str, *, is_dir: bool, suppressed: frozenset[int] = frozenset()) -> RuleMatchEvidence | None`。None 表示没有规则域裁决，不等价于显式放行。
- 每仓库按 `(repository, suppressed)` 缓存过滤后的 GitIgnoreSpec 与对应的规则 ID 元组 `tuple[int, ...]`，后者将 check_file.index 映射到稳定规则 ID。规则变更或仓库登记变化时统一清除相关视图，不把候选文件路径加入 spec 缓存键；复用已编译 Pattern，不为屏蔽视图重新编译模式。
- `SourceScope.register_repository(worktree: Path) -> None`；`add_ignore(..., repository: Path | None = None)`、`add_rule_source(..., repository: Path | None = None)`。省略时选择最长已登记祖先规则域，否则为源码根；保留原有参数和调用兼容。

- [x] **Step 1: 添加失败测试。** `test_whitelist_keeps_non_python_excluded` 固定 *、!*/、!*.py 下 .py 纳入而 .java 排除；`test_nested_repository_decision_wins` 参数化子规则 core.py/private/ 与父 !vendor/，以及父精确 !vendor/dep/core.py，均保留子排除；子 .gitignore 对应反向规则可撤销。`test_loading_order_does_not_change_repository_precedence` 反向加载顺序得到相同结果；`test_ordinary_nested_ignore_is_same_repository` 防止每个规则 base 都变成新仓库域。
- [x] **Step 2: 运行失败用例。** `pytest tests/unit/source/test_matcher.py tests/unit/source/test_scope.py -q`；应因接口缺失或对应范围断言失败，不能因 fixture 网络、导入第三方环境或其他缺陷失败。
- [x] **Step 3: 实现 matcher 和 scope 接入。** ScopedPattern 仅转换 base 坐标并返回原 match_file 结果；候选相对 base 为 `.` 时立即返回 None，不把 `./` 交给模式匹配，保留既有根自匹配防护。每仓库 GitIgnoreSpec 按 priority/base 深度/来源稳定顺序/行序组合。通过当前缓存视图的索引映射取得稳定规则 ID，不能把过滤后 index 直接当原规则列表下标；按外到内取最后一个有明确匹配的规则域结果。删除 matches(current) and not matches(parent) 的布尔近似；默认黑名单、父目录可遍历性和 CLI 不混入 matcher。为 matcher/规则域变化统一失效缓存。
- [x] **Step 4: 添加原生对照。** `test_same_repository_matches_git_check_ignore` 在隔离 Git 配置的未跟踪临时文件上，用 `git check-ignore --no-index` 核对正反向、锚定、转义、通配符和目录继承；* 的白名单和 vendor/* 的规则分开构造可遍历父目录。`test_double_star_needs_no_regex_marker` 验证 vendor/** 的目录和文件匹配，不访问 regex。跨仓库自定义组合用本设计的断言，不假装是 Git 原生跨子模块行为。
- [x] **Step 5: 验证。** 增加 `test_rule_does_not_match_its_own_base`，对 * 断言规则根无匹配、根下普通文件仍匹配；增加 `test_suppressed_spec_reuses_view_and_preserves_rule_ids`，在非空 suppressed 下跨多个候选复用同一视图，胜出规则 ID 不因过滤错位；新增规则后同键重新计算并得到新结果。重跑 Step 2 全部通过；以 monkeypatch 禁止 matcher 启动 Git/读盘，确保纯匹配阶段没有副作用；区分“Pattern 编译次数”和“spec 构造次数”，两者均不随同一视图下的候选文件数增长。

### Task 2: 定向通路与目录 include 的实际解除范围

**Files:** Modify `codesense/source/scope.py`, `tests/unit/source/test_scope.py`, `tests/unit/source/test_discovery.py`；必要时补充 `tests/unit/source/test_matcher.py`。

**Interfaces:**

- 使用 Task 1 的 `GitRuleMatcher.check(..., suppressed=...)`，不改变其规则域裁决。
- 内部 `ReopenedRule(rule_id: int, include_target: str)` 和 `DirectoryState(decision: SourceDecision, corridor_targets: tuple[str, ...], reopened_rules: tuple[ReopenedRule, ...])`；只存在 scope 内部，不写入 SourceReport。
- 对外继续使用 `decide_project(path, *, is_dir)`、`decide(path, *, is_dir, language)`；缓存失效入口统一，后续 Task 4 复用。

- [x] **Step 1: 写失败测试。** `test_directory_include_removes_actual_blockers` 参数化 *、vendor/*、vendor/**，include=vendor/infogami/ 时 core.py 纳入。`test_include_peels_stacked_blockers` 用两条先后阻挡目标的正向规则，确认都解除。`test_include_preserves_existing_file_whitelist` 用 *、!*/、!*.py，确认 core.py 纳入、Core.java 排除。

```python
@pytest.mark.parametrize("pattern", ["*", "vendor/*", "vendor/**"])
def test_directory_include_removes_actual_blockers(tmp_path, pattern):
    selected = scope(tmp_path, SourcePolicy(include=("vendor/infogami/",)))
    selected.add_ignore("", (pattern,), origin=".gitignore")
    assert selected.decide("vendor/infogami/core.py", is_dir=False, language="python").included
    assert not selected.decide("vendor/other/core.py", is_dir=False, language="python").included
```

- [x] **Step 2: 补反例。** `test_include_keeps_descendant_rules_and_defaults` 保留 infogami/.gitignore 的 secrets.py、根规则只针对后代的 *.secret.py、后代 tests/.venv/build；精确 include 对应后代才放行。`test_reopened_rule_is_confined_to_include_target` 不放开 vendor/neighbor.py 或 vendor/other/core.py；`test_include_of_allowed_directory_does_not_erase_child_only_rule` 固定 include vendor/ 不删除 vendor/*。`test_file_include_does_not_select_siblings` 固定文件级选择。
- [x] **Step 3: 运行失败测试。** `pytest tests/unit/source/test_scope.py tests/unit/source/test_discovery.py -q`；确认失败集中在新增行为。
- [x] **Step 4: 实现目录授权。** 在通路和目标目录，只有有效结果为 ignored=True 时才记录并屏蔽胜出规则，然后重新裁决，直到无阻挡；已被 !*/ 撤销的 * 不记录。解除的 rule_id 在目标子树有效，通路只能沿授权前缀；后代新规则继续进入 matcher。默认规则按“已解除祖先／新命中后代”独立处理，不随 Git 规则一起清除。普通文件 include 只解除目标及必要通路。
- [x] **Step 5: 固定剪枝与性能。** 保留 `test_targeted_negation_creates_only_a_corridor`、`test_generic_leaf_negation_cannot_land_in_someone_elses_corridor`、`test_traversal_only_directory_never_reads_internal_ignore`，增加 !**/*.py 的组合反例。记录 matcher 调用计数：目标目录首次解除可迭代，重复访问与每个后代文件不重复执行整套解除循环；复用 Task 1 的 suppressed 视图缓存，新增规则后视图与 DirectoryState 都正确失效。
- [x] **Step 6: 验证。** 重跑 Step 3，所有新增和现有通路/黑名单测试通过；不读取 traverse-only 目录内部的 .gitignore。

### Task 3: Git 所属先验与本地内容事实

**Files:** Modify `codesense/source/git.py`, `codesense/source/discovery.py`, `codesense/source/prepare.py`, `tests/unit/source/test_git.py`, `tests/unit/source/test_discovery.py`, `tests/unit/source/test_prepare.py`。

**Interfaces:**

- `GitContextMismatchError(ValueError)` 保存 `path: Path, expected: Path, actual: Path | None`。
- `read_git_context(root: Path, *, client: GitClient, timeout: float, expected_worktree: Path | None = None) -> GitContext | None`。
- `has_local_content(path: Path) -> bool` 放 discovery：有任意非 .git 条目即 True；目录不可读取则让调用方生成独立 read_failed，不当作空目录。仅根目录有界 scandir，不重复全树遍历。
- discovery 的 metadata 回调类型不变；prepare 的 context_for 对初始 root 使用 expected=None，其余使用该 path，缓存键 `(path.resolve(), expected_worktree)`。
- prepare 内部用相同规范化路径与角色键暂存 `mismatches` 事实，用 `known_refs` 记录每次 read_submodules 成功读取的声明身份；身份登记先于深度/预算是否允许入队的判断。两者只存在于本次准备过程，不增加 payload 字段或对外状态机。

- [x] **Step 1: 写失败测试。** `test_context_mismatch_precedes_rule_reads` 构造 vendor/dep/.git 无效而 show-toplevel 回退父仓库，禁止读取 info/global/祖先 .gitignore，预期 GitContextMismatchError。`test_standalone_discovery_reports_mismatch_without_rule_pollution` 和 `test_prepare_does_not_seed_parent_rules_as_child` 验证独立 discovery 与 prepare 一致，vendor/.gitignore 含 !other/ 也不会放开兄弟。
- [x] **Step 2: 固定内容事实。** `test_broken_git_gap_depends_on_local_content` 参数化仅 .git 与 .git+core.py：前者 gap=True，后者文件保留且不因 Git 错误置 gap；read_failed 仍单独是 gap。对 marker 存在但 show-toplevel 失败的情况，expected 模式抛 actual=None 的所属异常；没有 git 可执行程序仍返回 None，不误报 mismatch。
- [x] **Step 2a: 固定事件时序。** `test_prepare_defers_mismatch_until_module_identity_known` 分别构造初始声明模块、后续才读取声明的嵌套模块、未取得声明身份的嵌套仓库；初次扫描先触发 mismatch，前两类最终各有一条 blocked_local_state，最后一类一条 git_context_mismatch，元信息回调当场不得发出待分类事件。`test_deferred_mismatch_is_flushed_on_preparation_limit` 覆盖已知模块受深度限制未入队，以及预算耗尽后正常收尾；所有已发现异常均有一次最终诊断。每例断言 `tuple(progress_events) == report.diagnostics`，重复 metadata 请求不增加同根因事件。
- [x] **Step 3: 运行。** `pytest tests/unit/source/test_git.py tests/unit/source/test_discovery.py tests/unit/source/test_prepare.py -q`，先确认新增用例失败。
- [x] **Step 4: 实现先验与调用链。** read_git_context 只探测 show-toplevel，校验通过才读取其他来源。调用方先 register_repository(context.worktree)，再按该 repository 注入规则。普通源码根允许祖先上下文；嵌套 marker 必须属于自身。被拒绝上下文不能进入可复用 GitContext 缓存。prepare 的 context_for 只向 mismatches 写入/去重事实，不立即 emit 所属异常；模块处理依据 known_refs 认领对应事实，生成一次最终 blocked_local_state，记录该事实已输出。所有返回正常报告的收尾路径（含预算/深度限制）统一处理剩余事实：已知、选中模块仍按模块身份分类；其余报告 git_context_mismatch，不断言它不是子模块。is_gap 由 has_local_content 确定，读取失败另报 read_failed；经统一 emit 同时写入 report 和 progress，不撤回或改写已发事件。独立 discover_sources 无后续模块阶段，直接按事实形成最终诊断；其他独立错误不吞掉。
- [x] **Step 5: 补缓存/降级回归。** `test_root_and_nested_context_roles_do_not_share_cache` 固定不同 expected 的同一路径不会复用宽松结果；保留缺 git、普通无 Git、空 git init、用户选仓库子目录继承原锚点测试。只剩 .git 的 gap 使用 has_local_content，而非支持语言文件数。
- [x] **Step 6: 验证。** 重跑 Step 3 全部通过；读取拦截用例证明先校验后读规则，且 discovery 仍保留正常本地文件。

### Task 4: 合法模块路径与受控逻辑排除

**Files:** Modify `codesense/source/git.py`, `codesense/source/scope.py`, `codesense/source/prepare.py`, `tests/unit/source/test_git.py`, `tests/unit/source/test_scope.py`, `tests/unit/source/test_prepare.py`。

**Interfaces:**

- `SourceScope.exclude_subtrees(paths: Sequence[str], *, reason: str, origin: str) -> tuple[SourceDiagnostic, ...]`；无效项返回 invalid_submodule_path，不改变其他有效项。
- `SubmoduleRef` 外部字段不变；read_submodules 的 gitlink 循环和 `mapping.keys() - linked_paths` 声明循环共用同一路径校验逻辑，在构造 Ref 前执行父仓库坐标校验，再转换用户根坐标。合法目标等于用户根时不放进 refs，作为根身份使用现有上下文；非法声明仍输出诊断。
- 物理输出排除私有保存，兼容只读 `excluded` 属性；新增逻辑排除私有保存，禁止 prepare 修改集合。

- [x] **Step 1: 写失败测试。** `test_invalid_module_path_never_excludes_root` 在 fetch/local/ignore 下参数化空、.、绝对、.. 越界声明，并分别覆盖有 gitlink、仅 .gitmodules 声明两条读取路径；main.py 保留、不初始化、invalid_submodule_path 一次，非法声明不再附加缺 pin 的 metadata_insufficient。Git 本身不能构造的非法 gitlink 用受控 GitResult 覆盖。`test_valid_module_equal_to_selected_root_is_not_nested_ref` 参数化未初始化空模块根、已初始化模块根：前者父仓库 Ref 转换为 . 时不误判非法，后者正确使用自身 worktree；两者都不排除或填充用户根、父仓库其他模块不下载，已初始化根内部的合法嵌套模块仍按策略处理。
- [x] **Step 2: 写排除测试。** `test_logical_exclusion_invalidates_cached_decision` 先查询允许再批量排除，同一路径立即为 submodule_ignore；include 不能绕过。`test_invalid_exclusion_does_not_discard_valid_entries` 验证混合批次。`test_logical_alias_exclusion_does_not_exclude_other_name` 验证两个逻辑别名下只排指定子树；越界符号链接仍硬拒绝，输出真实路径别名仍硬排除。
- [x] **Step 3: 运行。** `pytest tests/unit/source/test_git.py tests/unit/source/test_scope.py tests/unit/source/test_prepare.py -q`，确认新增失败。
- [x] **Step 4: 实现路径与更新接口。** 两个声明循环先共用路径校验，拒绝原始非法 local_path，检查规范化/真实路径边界后才转 Ref；只有合法声明才能继续判断 URL/pin 是否充分。异常诊断不能因 path=. 被根排除吞掉。逻辑子树按组件边界匹配，防止 dep 排除 dependency；批量有效记录一次生效、统一清所有决策/通路/matcher 视图缓存。prepare 的 ignore 分支改用 exclude_subtrees，不再修改 scope.excluded。
- [x] **Step 5: 验证。** 重跑 Step 3，并运行 `pytest tests/unit/indexing/test_source_scope.py tests/unit/test_project_source_scope.py -q`，确保自定义输出路径、输出同根/祖先等原有契约不变；策略排除原因准确为 submodule_ignore。

### Task 5: 准备前置检查、真实名额与最终诊断

**Files:** Modify `codesense/source/git.py`, `codesense/source/prepare.py`, `tests/unit/source/test_git.py`, `tests/unit/source/test_prepare.py`, `tests/unit/source/conftest.py`。

**Interfaces:**

- `TransportDeniedError(ValueError)`；`GitClient.validate_submodule_transport(url: str) -> None` 无副作用；initialize_submodule 调用相同校验后沿用现有 Git 传输约束。
- `InitializationOutcome(started: bool, result: GitResult | None = None, error: Exception | None = None)` 内部类型放 prepare；`_initialize(root, ref, client, policy, deadline) -> InitializationOutcome`。只捕获现有可恢复 Exception，不吞 KeyboardInterrupt/SystemExit。
- URL 解析失败后 Ref.url=""；read_submodules 仍返回 `(refs, diagnostics)`，诊断是待定事实，prepare 在范围/内容确定后才 emit。最终状态/code/is_gap 严格使用设计第一节表格。

- [x] **Step 1: 写 URL/名额失败测试。** `test_unresolved_relative_url_does_not_consume_module_slot` 用两个范围内模块，a 相对 URL 无 remote，b 完整允许地址，max_modules=1；a 不调用初始化、url 为空且单一 metadata_insufficient，b 获得名额。`test_transport_denied_does_not_consume_slot` 用 ext:: 或禁用 file:// 的 a，同样验证 b；网络调用由 fake client 控制。
- [x] **Step 1a: 适配既有失败模拟测试。** 更新 `test_fetch_failure_keeps_main_and_reports_module`，显式传入 `client=GitClient(allow_file_transport=True)`，因为 git_tree 使用本地裸仓库路径。继续 monkeypatch initialize_submodule 返回受控 GitResult，并保留 main.py、stage="fetch"、expected_commit 与 returncode=128 的断言，补充确认错误为 network_unreachable 而非 transport_denied。不要删除传输预检或改变默认客户端来让测试通过；Task 5 Step 1 的独立用例验证默认禁止传输且根本不调用初始化。审查其余初始化 mock，区分“必须进入模拟失败”和“禁止调用”的用例，后者不统一放宽客户端。
- [x] **Step 2: 固定输出优先级。** `test_module_diagnostics_follow_local_facts` 参数化 fetch 缺元信息、local 缺源码、本地有内容缺 URL、坏 .git 两类内容事实，断言表格中的 status/code/is_gap；每例都断言 `tuple(progress_events) == report.diagnostics`，同一根因不出现重复 metadata/materialization 错误。local 和已有内容分支禁止调用传输校验。
- [x] **Step 3: 固定尝试边界。** `test_lock_recheck_does_not_consume_slot` 用同步 fixture 在锁前填充 a，随后 b 仍可初始化；`test_retry_counts_module_once` 重试不重复扣名额；`test_timeout_preserves_started_flag` 分别在锁等待和初始化期间超时，预期前者 started=False/preparation_blocked，后者 True/fetch_failed，均 code=prepare_timeout。stderr/returncode 脱敏检查保留。
- [x] **Step 4: 运行。** `pytest tests/unit/source/test_git.py tests/unit/source/test_prepare.py -q`；先确认新增失败，不依赖真实远端或模型。
- [x] **Step 5: 实现前置顺序与结果。** 原始元信息诊断按模块合并成事实，解析失败清空 URL；先范围与本地事实，再 local 分支，再 URL/pin，再传输，再预算和锁内重查。_initialize 在实际调用时标记 started，保留结果或错误；prepare 按 started 计算不同模块数，再分类处理。锁内有内容转为本地扫描，不覆盖；失败不阻止剩余本地文件和其他可执行模块。所属异常消费/收尾沿用 Task 3 的事实表与输出记录，不能另建一个提前 emit 的错误分支。最终诊断生成一次再回调，不回写已发出的事件。
- [x] **Step 6: 验证。** 重跑 Step 4，并重跑现有两个并发/跨进程锁测试和嵌套深度/模块数测试。真实初始化成功测试只使用 allow_file_transport=True 的临时本地仓库；生产默认保持禁止本地传输。

### Task 6: 综合目录决策、策略版本与兼容门禁

**Files:** Modify `codesense/source/scope.py`, `codesense/source/discovery.py`, `codesense/source/prepare.py`, `codesense/source/models.py`, `tests/unit/source/test_scope.py`, `tests/unit/source/test_discovery.py`, `tests/unit/indexing/test_source_scope.py`, `tests/unit/test_project_source_scope.py`, `README.md`, `CHANGELOG.md`。

**Interfaces:**

- `SourceScope.traversal_decision(path: str) -> SourceDecision`；should_descend 仅返回其 traverse。discovery 用同一结果记录剪枝原因，并以 included 决定是否读取目录内部规则。
- SourceScope、discover_sources、prepare_sources 的空 specs 明确抛 ValueError，发生在 Git/扫描/补全前；build_index 保留现有无 adapter 的 ValueError。
- `SourceReport.policy_version="source-scope:2"`，其余字段和 Index FORMAT_VERSION 不变。

- [x] **Step 1: 写综合决策失败测试。** `test_traversal_decision_preserves_project_corridor` 固定项目通路且一语言允许时 False/True、不读内部 .gitignore；`test_traversal_decision_accepts_any_active_language` 固定部分语言允许时 True/True；`test_all_languages_reject_reports_language_filter` 固定仅 Java 的 example/ 被剪枝且没有 directory:selected。`test_empty_specs_fail_before_side_effects` 对三个入口禁止 Git/scandir 调用并断言 ValueError。
- [x] **Step 2: 写迁移与不变性测试。** 更新新建索引的 scope:2 断言；补无报告、scope:1、scope:2 三类保存/重载，确认旧报告不被重标。保留同一清单下 stats/symbols/postings/edges 不变、每文件只扫描一次；查询端禁止调用 Git 并验证 gap notes 持久化，不改变命中与分数。
- [x] **Step 3: 运行。** `pytest tests/unit/source tests/unit/indexing/test_source_scope.py tests/unit/test_project_source_scope.py -q`；先确认新用例失败，再实施。
- [x] **Step 4: 实现综合决策和版本。** 严格按设计第五节真值表组合；language_filter 汇总实际拒绝语言和规则，项目通路不升级 included。所有空 specs 检查提前；仅新生成报告使用 source-scope:2，不重建或迁移旧索引。
- [x] **Step 5: 更新用户文档。** 功能完成后一次性说明目录 include 仅解除实际阻挡、子仓库规则边界、诊断含义、旧索引需重建；CHANGELOG 记录完整修复，不声称真实联网或 benchmark 已验证。不改评估、CLI、Project 或解析实现来消除失败。
- [x] **Step 6: 最终门禁。** 在 codesearch 环境依次执行 `ruff check .`、`ruff format --check .`、`pytest`。源码范围与集成用例需全部通过；若有其他失败，记录命令、具体测试、失败事实及是否既有，不将历史 CodeGraph 0.3 秒超时直接假定为本次仍存在。真实解析适配器回归执行 `pytest -m slow tests/integration/test_java_relations.py tests/integration/test_python_indexing.py tests/integration/test_python_queries.py tests/unit/lang/test_java_scanner.py tests/unit/lang/test_python_scanner.py`，不跑真实 LLM，不能以零用例冒充通过。
- [x] **Step 7: 范围核对。** 用 git diff 和未跟踪文件列表核实只修改本计划范围；报告已通过检查、未通过检查及原因，保留 diff，等待用户后续指令，不提交或推送。

## 文档自查与交接

- 设计第一节 → Task 5；第二节 → Task 1、2；第三节 → Task 3；第四节 → Task 4；第五节及版本迁移 → Task 6。Review Focus 五项分别有明确用例。
- RuleMatchEvidence 不含内部正则字段；跨任务只共享上文已定义接口；无新 CLI、依赖或存储格式。
- 本计划复选框按实际验证结果更新；原始初建计划保留为历史记录，不与本轮修复完成情况混用。
- 用户已授权在当前会话实施，六项共享规则域、授权状态和诊断接口，按顺序增量执行；不提交或推送。
- 2026-12-03 实施后完成一次独立全功能代码审阅，随后用失败回归测试验证并修复发现；不以文档检查替代业务验证。


## 2026-12-03 实施与验收记录

六项任务及对应回归已完成，业务变更局限于源码范围、准备过程和诊断；原有未提交改动保留，未提交或推送。

| 检查 | 结果 |
| --- | --- |
| ruff check . | 通过。 |
| ruff format --check . | 通过，268 个文件格式符合要求。 |
| pytest，最终完整运行 | 1599 passed，118 deselected，53 条现有依赖警告。 |
| 计划列出的真实 Java/Python 解析 slow 组 | 48 passed，5 deselected，25 条依赖警告。 |
| 计划中所有具名回归、文档链接、围栏和空白 | 已检查；所有具名测试函数存在并已运行。 |

完整测试在允许临时绑定本地端口与使用 ps 的环境执行。此前沙箱运行的 14 项权限失败不当作产品缺陷；随后完整门禁已通过。
既有 CodeGraph 0.3 秒用例曾因启动后尚未输出 partial 而失败，独立复测也出现过；末次全量通过。未修改评估代码、放宽超时或删除该测试。

独立全功能审阅执行一次，发现后以失败回归验证并修复：

1. CLI 临时解除 Git 父阻挡后，不再为其他 Git 反向规则授权额外通路。
2. 无主机或端口非法的网络 URL 归为 metadata_insufficient，清空不可用地址且不占补全名额。
3. 补全、深度限制和最终诊断统一按综合目录决策，所有活跃语言拒绝的模块不下载、不报缺口。
4. filelock.Timeout 不被其 OSError 继承关系误归类为 read_failed。
5. 批量规则登记只标记 dirty，首次匹配排序一次，消除逐行重排的加载退化。

另补充读取失败不逸出诊断收尾，以及预算/深度限制下未决所属异常均输出一次的回归。
修复后运行全仓和真实解析门禁，没有再次派独立复审，也没有遗留已确认的审阅问题。

执行取舍与边界：

- 在原 dev 工作区增量实施，以保留尚未提交的初建实现；实施前保存本轮相关文件快照，避免用干净 HEAD 丢失现有功能。
- 审阅对照保存的实施前快照和当前文件，而非空的 HEAD..HEAD；提交范围无法代表本轮变更。快照及日志留在本计划专属、Git 忽略的执行目录中。
- 将逐行排序问题按实际复杂度视为必须修复的性能缺陷；延迟排序改变工作发生的时机，规则优先级和稳定 ID 由原生对照、加载顺序和缓存回归保护。
- 未验证真实远端下载或模型检索效果；所有新增准备测试使用本地固定仓库或受控 Git 返回，未调用付费模型。
- Index FORMAT_VERSION、CLI 参数、Project/检索/解析业务、评估下载器及外部 baseline 保持原实现；只有新报告使用 source-scope:2，旧报告不自动重标。
