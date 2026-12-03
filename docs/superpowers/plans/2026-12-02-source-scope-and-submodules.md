# Source Scope and Submodule Preparation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 为现有索引器提供正确、可解释的本地源码范围，允许反向忽略规则放行默认黑名单，并按本地明确线索补全范围内缺失子模块。

**Architecture:** 新增语言无关的 `codesense/source/`，负责路径范围、文件发现和可选 Git 准备；`indexing/pipeline.py` 消费其文件清单，之后的解析、符号、图和词项算法原样复用。`Project` 与 CLI 注入参数，并利用现有 payload/notes 保存和展示诊断；不改变索引磁盘格式或查询执行层。

**Tech Stack:** Python >=3.10、现有 pytest/ruff、Git subprocess；新增显式运行依赖 `pathspec>=0.12.1,<1`（Git wildmatch 语法）、`filelock>=3.13,<4`（仅补全过程的跨进程锁）。实施时安装必要依赖，不调用真实模型。

**Spec:** [已确认的设计及本轮范围](../specs/2026-12-02-git-submodule-support-design.md)，以“本轮代码修改范围”章节为准；其缓存、完整性状态机、generation 发布等后续扩展不实施。

## Global Constraints

- 运行 Python、pytest、ruff 前激活 conda `codesearch`；密钥只从既有环境读取，不写入配置或日志。
- 以已有本地源码为基础；无 Git、空 git init 或源码未被 Git 跟踪都不是索引障碍。
- 将通用默认黑名单统一为项目级规则，不由活跃语言取并集决定；有效反向规则能覆盖对应默认排除，不能自动解除后代新命中的其他目录规则。
- 子模块身份不自动豁免过滤；补全只处理范围内明确缺失的源码，不覆盖已有源码，不 --remote/force/reset/clean。
- 核心不能依赖 evaluation；`codesense/ql` 保持隔离；`text` 和 `lang` 不能反向依赖 indexing。
- 不改 scan/scan_file、关系推导、postings/分词/接地算法、检索路由/排序、评分、评估下载器或外部 baseline。
- `accepts_python_path`、`is_test_source` 的既有默认语义不变；评估代码继续使用原接口。
- 参数 CLI → SourcePolicy → 核心函数；默认值在一处维护，不新建项目配置文件或硬编码本机路径/代理。
- 不做全量内容 hash、自动缓存重建、存储格式迁移、独立完整性状态机、严格发布模式。
- 本轮沿用 `codesense init PATH`；`index --path` 是未来入口示例，不新增第二套命令。
- 不提交或推送；每项完成后保留可审阅 diff，不执行技能示例中的 git commit。

## Review Focus

1. 默认多语言不会绕过 vendor 等共享黑名单；局部反向规则仅开放目标通路，目录 include 不取消后代黑名单；测试归 Task 1、2、4。
2. 无 Git 正常扫描；Git 子目录调用继承祖先规则且锚点不漂移，tracked/untracked 不改变范围；测试归 Task 2、3。
3. 仅缺失/完全空目录可补全；非空残缺 .git 不覆盖，detached HEAD 与 SCP 相对 URL 可正确解析并在传输前校验；测试归 Task 3、4。
4. 用户把索引输出放在项目内部自定义目录时，该产物目录必须排除；测试归 Task 5、6。
5. 旧索引以及补全失败后的索引都能查询；缺口提示包括空命中和 --script，且查询不联网；测试归 Task 6。

---

## 文件结构与共同接口

新增 `codesense/source/`，因为源码发现也被 text/corpus 的兼容入口复用，不能放在 indexing 后再让 text 反向导入。

| 文件 | 职责 |
| --- | --- |
| `codesense/source/__init__.py` | 仅公开类型与调用入口，无运行时工作。 |
| `codesense/source/models.py` | frozen dataclass：策略、规则声明、文件清单、诊断、模块结果、范围报告。 |
| `codesense/source/scope.py` | 编译有效规则、目录/文件决策、可解释匹配及安全边界。 |
| `codesense/source/discovery.py` | 一次目录遍历，按语言规格分发，稳定排序/去重；无网络。 |
| `codesense/source/git.py` | Git 命令边界、元信息、固定版本子模块初始化；不含解析器。 |
| `codesense/source/prepare.py` | 补全策略、锁/预算/递归、只扫描新增根、合并报告。 |

既有文件只改过滤/接线：`text/corpus.py`、`lang/paths.py`（新增接口，不改旧函数）、`lang/python/__init__.py`、`lang/java/__init__.py`、`indexing/pipeline.py`、`project.py`、`cli.py`、`pyproject.toml`，以及测试/说明。`index.py`、`search.py`、`ql/` 和评估实现原则上不需要修改。

共同数据结构在 Task 1 定义，后续不另造同义类型：

```python
@dataclass(frozen=True)
class SourcePolicy:
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    submodules: Literal["fetch", "local", "ignore"] = "fetch"
    prepare_timeout: float = 120.0
    git_timeout: float = 30.0
    max_depth: int = 8
    max_modules: int = 64
    retries: int = 1

@dataclass(frozen=True)
class SourceRules:
    directories: tuple[str, ...] = ()
    files: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()

@dataclass(frozen=True)
class SourceSpec:
    name: str
    file_globs: tuple[str, ...]
    rules: SourceRules
    legacy_accepts: Callable[[str], bool] | None = None

@dataclass(frozen=True)
class SourceFile:
    path: str  # 相对总项目根的 POSIX 路径，不丢失子模块前缀
    language: str
```

以上预算为工程默认值，不是用户单独指定；全部可注入并可由 CLI 覆盖。超时有限正数，深度/数量正整数，retries 非负整数，策略在构造时校验。

补充类型的确切字段：

- `SourceDiagnostic(path, stage, code, message, is_gap=False, expected_commit="", actual_commit="", returncode=None, stderr="")`：字符串字段除 returncode 外均为 str，is_gap 为 bool；诊断发布前统一脱敏。
- `ModuleResult(path, status, expected_commit="", actual_commit="", url="", dirty=False)`：状态为有限字符串，见 Task 4；URL 脱敏。
- `RuleSource(path: str, base: str, lines: tuple[str, ...])`：path 为规则来源，base 为规则匹配基准相对所选项目根的位置。经 GitContext 验证的祖先规则可有 ../ 基准，仅用于匹配坐标，不授权访问/补全边界外源码；外部来源使用种类标签，不记录无关主机信息。
- `SourceReport(policy_version: str, selected_files: int, selected_by_language: tuple[tuple[str,int],...], excluded_counts: tuple[tuple[str,int],...], rule_sources: tuple[RuleSource,...], modules: tuple[ModuleResult,...], diagnostics: tuple[SourceDiagnostic,...])`；policy_version 固定 `source-scope:1`。
- `SourceInventory(files: tuple[SourceFile,...], report: SourceReport)`。
- `SourceDecision(included: bool, traverse: bool, reason: str, origin: str, pattern: str)`；目录可以 included=False、traverse=True，表示仅作为到目标的通路，不能收录兄弟文件。普通文件 traverse=False。
- `SourceProgress = Callable[[SourceDiagnostic], None]`。

selected_files 是唯一项目相对路径数量，语言计数按 `(language,path)`；排除计数明确区分 `directory:<reason>` 与 `file:<reason>`，不估算未遍历目录内部文件数。dataclass 只在 JSON 边界转换 dict。

项目级黑名单由 scope.py 的 `PROJECT_DEFAULT_IGNORED_DIRS` 单处定义：

```text
vendor _vendor vendored node_modules .venv venv __pycache__
.tox .nox .pytest_cache .mypy_cache .ruff_cache .eggs site-packages
build dist target generated test tests
```

这将原先分散于 Python/Java 的通用目录规则提升为统一范围，并明确新增 node_modules；会改变 Java 等语言在这些目录中的默认范围，这是本次有意的范围调整，不宣称与旧默认文件集合完全相同。语言 SourceRules 仅留专属规则：Python 测试文件名，Java example 目录；不把 Java 的 example 提升为全局规则。评估共享分类函数的旧默认含义不改。

覆盖粒度契约：

- `vendor/*` + `!vendor/infogami/`：vendor 仅被默认规则挡住时允许定向穿过，只纳入 infogami 分支；其余 vendor 兄弟仍排除。
- `lib/ansible/_vendor/*` + `!lib/ansible/_vendor/__init__.py`：仅放行该文件。反向规则通路必须来自已读取的规则，不能读取被拒绝目录内规则来让自己放行。
- 显式 ignore `vendor/` 未被撤销时，`!vendor/infogami/` 不能穿透；硬边界/exclude 始终不可穿透。该行为与默认黑名单的“可定向穿透”不同。
- `--include vendor/infogami/` 解开目标和必要祖先的软排除，但内部 tests/.venv/build 重新判断。再次显式 include 对应 tests/ 可放行测试；带 glob 的 include 仅对实际匹配的条目放行，不因祖先匹配就继承子树免检。
- 目录开关不能靠给缺失子模块加一个“任意语言允许”的例外实现；补全依据项目级决定，语言专属条件只在内容已知后进一步筛选。

### Task 1: 可覆盖的路径范围规则

**Files:**
- Create: `codesense/source/__init__.py`, `codesense/source/models.py`, `codesense/source/scope.py`
- Modify: `pyproject.toml`
- Test: `tests/unit/source/test_scope.py`

**Interfaces:**
- Produces: 上述共同类型；`SourceScope(root: Path, specs: Sequence[SourceSpec], policy: SourcePolicy, *, excluded_roots: Sequence[Path] = ())`。
- Produces: `SourceScope.decide(path: str, *, is_dir: bool, language: str) -> SourceDecision`；路径相对总项目根。
- Produces: `SourceScope.decide_project(path: str, *, is_dir: bool) -> SourceDecision`，判断共享规则及用户覆盖，未下载子模块用此接口；不能由 Java 等单语言放宽。
- Produces: `SourceScope.add_ignore(base: str, lines: Sequence[str], *, origin: str) -> None`；每个文件只编译一次。
- 实施补充：add_ignore 可注入 priority（global=0、info=10、gitignore=20），add_rule_source 统一推导优先级，保证加载时机不改变范围；只解释当前条目的新匹配，祖先放行不能覆盖后代新命中的排除。
- Produces: `SourceScope.should_descend(path: str) -> bool`，先执行项目级规则及定向通路，再判断语言专属过滤；单语言允许不能覆盖共享拒绝。

- [x] **Step 1: 写范围测试。** 使用不声明额外目录规则的 Java/Python SourceSpec，断言项目级 vendor/.venv/node_modules 对二者均排除；加根 !vendor/ 后纳入 vendor/a.py，但内部 .venv/build/tests 仍排除。显式 exclude 胜过 include/反向规则，硬边界不能放行。

```python
def test_vendor_negation_preserves_nested_defaults(tmp_path):
    spec = SourceSpec("python", ("*.py",), SourceRules())
    scope = SourceScope(tmp_path, (spec,), SourcePolicy())
    assert not scope.decide("vendor/a.py", is_dir=False, language="python").included
    scope.add_ignore("", ("!vendor/",), origin=".gitignore")
    assert scope.decide("vendor/a.py", is_dir=False, language="python").included
    for directory in (".venv", "build", "tests"):
        assert not scope.decide(
            f"vendor/{directory}/a.py", is_dir=False, language="python"
        ).included
```
- [x] **Step 2: 固定模式与作用域边界。** 测试根锚定、`**`、注释/空行、转义 `\!`/`\#`、目录结尾 `/`、同文件后规则覆盖、嵌套规则。具名增加 test_negated_descendant_crosses_only_default_parent：`vendor/*` + `!vendor/infogami/` 下 vendor 为 traverse-only、infogami 可收录、vendor/other.py 拒绝；test_explicit_ignored_parent_is_not_crossed：显式 vendor/ 未撤销时拒绝；test_directory_include_preserves_internal_defaults：include infogami 后其 tests/.venv/build 仍拒绝。规则按声明位置匹配，不用项目父目录名触发默认黑名单。

```python
def test_negated_descendant_crosses_only_default_parent(tmp_path):
    specs = (SourceSpec("python", ("*.py",), SourceRules()),
             SourceSpec("java", ("*.java",), SourceRules()))
    scope = SourceScope(tmp_path, specs, SourcePolicy())
    assert not scope.decide_project("vendor/infogami", is_dir=True).included
    scope.add_ignore("", ("vendor/*", "!vendor/infogami/"), origin=".gitignore")
    parent = scope.decide_project("vendor", is_dir=True)
    assert (parent.included, parent.traverse) == (False, True)
    assert scope.decide_project("vendor/infogami", is_dir=True).included
    assert not scope.decide("vendor/other.py", is_dir=False, language="python").included
    assert not scope.decide("vendor/infogami/.venv/a.py",
                            is_dir=False, language="python").included
    scope.add_ignore("", ("vendor/", "!vendor/infogami/"), origin="explicit.gitignore")
    assert not scope.should_descend("vendor")
```
- [x] **Step 3: 运行红灯。** 激活环境后 `pytest tests/unit/source/test_scope.py -q`，预期新接口不存在或断言失败；不要因环境缺依赖把测试当作通过。
- [x] **Step 4: 实现策略与 matcher。** 使用 pathspec 编译语法，保留规则来源和匹配理由；区分项目级默认拒绝、显式 ignore 拒绝、exclude/硬拒绝。默认父目录可以为已知后代反向规则生成 traverse-only 通路，不能直接将其 included=True；显式 ignore 父目录未放行则剪枝。目录 include 只清除目标与通路已有软排除，子项默认规则重新评估。共享规则决定候选范围后，语言规则只进一步筛选；不扁平合并所有规则后对整条后代路径套一个 include。add_ignore 后失效对应作用域缓存。
- [x] **Step 5: 绿灯与检查点。** 同一命令全部通过；额外测试超时 NaN/inf/0、非法 mode、负 retries 构造报 ValueError。路径规则为索引范围规则，对 tracked/untracked 一致；本任务不调用 Git、不扫描磁盘、不修改代码解析器。

### Task 2: 一次遍历与既有路径接口兼容

**Files:**
- Create: `codesense/source/discovery.py`, `tests/unit/source/test_discovery.py`
- Modify: `codesense/text/corpus.py:40`, `codesense/lang/paths.py`, `codesense/lang/python/__init__.py:51`, `codesense/lang/java/__init__.py:51`
- Test: `tests/unit/lang/test_source_paths.py`, `tests/unit/text/test_split.py`, `tests/unit/lang/test_registry.py`

**Interfaces:**
- Consumes: Task 1 的 SourcePolicy/SourceSpec/SourceScope。
- Produces: `source_spec(language: object) -> SourceSpec`（放在 discovery，duck type，不导入具体语言）。
- Produces: `discover_sources(root: Path, specs: Sequence[SourceSpec], *, policy: SourcePolicy, excluded_roots: Sequence[Path] = (), scan_roots: Sequence[str] = ("",), scope: SourceScope | None = None) -> SourceInventory`。
- 实施补充：内部可注入 metadata(Path) 回调，在 included 的本地 Git 根枚举文件前加载排除信息；traverse-only 不调用它来读取内部规则。坏条目按项报告，不能停止兄弟文件的扫描。
- Produces: 内置 adapter 的可选 `source_rules: SourceRules` 属性；不加入必需 Language Protocol。
- Preserves: `source_files(root, language)` 原签名、Path 迭代输出；只发现本地文件，永远不补全或联网。

- [x] **Step 1: 写发现测试。** 无 .git 的目录加 .gitignore=!vendor/，断言 a.py、vendor/lib.py 都在，vendor/.venv/a.py 不在。父目录名含 tests/vendor 不影响根内文件。混合语言只走一次目录树，重叠 globs 不重复 `(language,path)`，排序与现有每语言字典序一致。

```python
def test_gitignore_reincludes_vendor_without_git(tmp_path):
    (tmp_path / "vendor").mkdir()
    (tmp_path / "vendor/lib.py").write_text("def dependency(): pass\n")
    (tmp_path / "main.py").write_text("def main(): pass\n")
    (tmp_path / ".gitignore").write_text("!vendor/\n")
    assert [p.relative_to(tmp_path).as_posix()
            for p in source_files(tmp_path, PythonLanguage())] == [
        "main.py", "vendor/lib.py"]
    assert accepts_python_path("vendor/lib.py") is False
```
- [x] **Step 2: 写兼容测试。** 旧 accepts_python_path("vendor/a.py") 仍 False，is_test_source 结果不变；默认 source_files 仍排除原 Python 测试/环境目录。ToyLanguage 不增加任何方法仍可发现；只有严格 `/dirname/` 形式的 legacy skip_parts 可桥接为目录，其他片段与 opaque accepts_path 保留原相对路径谓词语义，理由 legacy_path_filter。验证 Java example 只限制 Java，不限制 Python 同名包。
- [x] **Step 3: 运行红灯。** `pytest tests/unit/source/test_discovery.py tests/unit/lang/test_source_paths.py tests/unit/text/test_split.py -q`；新放行测试应失败，既有兼容测试保持参考结果。
- [x] **Step 4: 实现本地发现。** 用 os.scandir 遍历一次，按 SourceSpec 分发；先用项目级决定处理拒绝/定向通路，再应用语言专属规则。只有通过范围检查的目录才读取其内部 .gitignore；不为读取未生效反向规则而打开拒绝子树。目录 symlink 不跟随，文件 symlink 仅接受真实目标在根内者；按逻辑路径去重。读取失败给诊断。无 `/` 的 file_globs 匹配 basename，有 `/` 仍保持 rglob 隐含递归前缀和路径段语义，不是只能从项目根开头匹配；`pkg/*.py` 应匹配 pkg/a.py 与 outer/pkg/b.py，但不匹配 pkg/deep/c.py。对照旧 rglob 测试 `*.py`、`pkg/*.py`、`pkg/**/*.py` 和重叠模式，不用可跨 `/` 的 fnmatch 简化。
- [x] **Step 5: 接入 adapter 的路径声明。** 通用目录只在项目级定义；Python SourceRules 保留测试文件名模式，Java 保留 example 目录。旧共享函数体不变，新增 `python_source_rules() -> SourceRules`；内置 source_rules 生效时不再调用旧路径过滤二次否决。legacy adapter 桥接严格可解释片段，其余保留原谓词。corpus.source_files 委托 discovery，不导入 indexing，不做网络补全。
- [x] **Step 6: 绿灯与边界测试。** 运行上述测试加 `tests/unit/lang/test_registry.py`；断言源码根内自定义 excluded_roots、.git 文件/目录、.codesense 都排除，不能因 include 重新打开；file glob 判断与原 rglob 的根/子目录场景兼容。symlink 权限不可用的平台单独 skip 对应 fixture，不能跳过整个发现测试。

### Task 3: 可选 Git 元信息与受控命令边界

**Files:**
- Create: `codesense/source/git.py`, `tests/unit/source/test_git.py`, `tests/unit/source/conftest.py`
- Modify: `codesense/source/discovery.py`（无网络的祖先规则引导）
- Consumes: Task 1 类型与 Task 2 范围发现；不导入 evaluation 的 Git helper。

**Interfaces:**
- Produces: frozen `GitContext(worktree: Path, prefix: str, ignore_sources: tuple[RuleSource,...])`；sources 包含全局/info 排除及 worktree 到所选根 parent 之间的祖先 .gitignore，按优先级排列。所选根内规则仍由 discovery 逐级读取。
- Produces: frozen `SubmoduleRef(parent: Path, local_path: str, path: str, expected_commit: str, url: str)`；local_path 相对父仓库，供 Git 命令使用，path 相对总项目根，供索引/诊断使用，二者不能混用。
- Produces: frozen `GitResult(argv: tuple[str,...], returncode: int, stdout: bytes, stderr: bytes)`。
- Produces: `GitClient.run(repo: Path, args: Sequence[str], *, timeout: float) -> GitResult`；客户端构造 `GitClient(*, allow_file_transport: bool = False)`，后者仅供本地 fixture 注入，不暴露任意命令或生产默认。
- Produces: `read_git_context(root: Path, *, client: GitClient, timeout: float) -> GitContext | None`。
- Produces: `read_submodules(root: Path, context: GitContext, *, client: GitClient, timeout: float) -> tuple[tuple[SubmoduleRef,...], tuple[SourceDiagnostic,...]]`。
- Produces: `resolve_submodule_url(raw_url: str, parent_remote: str | None) -> str`；只解析，传输白名单由 GitClient 在初始化前统一核验。

- [x] **Step 1: 构建本地 fixture。** 使用临时 bare 远端和父/子仓库、两个子 commit，支持相对 URL 与两级模块；Git -c user.name/user.email 仅随 fixture 命令注入，不改用户全局配置。生产路径拒绝 file/ext 自动传输，fixture 用受控 file 传输验证固定 pin，无真实网络。
  conftest 提供 `git_tree` fixture，返回测试专用 frozen `GitFixture(root: Path, child_pin: str, child_next: str, child_remote: Path)`：父仓库有 main.py，声明 vendor/dependency，子 pin 有 core.py，child_next 是远端更晚 commit，父 checkout 尚未初始化子模块。普通测试不依赖先前任务的运行副作用。
- [x] **Step 2: 写读取测试。** 无 Git、仅 git init、源码目录嵌入外层仓库、已初始化/未初始化模块、stage 冲突、.gitmodules 缺映射、路径含空格、NUL 分隔、相对 URL 缺 remote。断言不根据 .gitmodules 猜 commit，不因 HEAD 不同/dirty 排除已有文件；Git 不可用不阻止普通目录扫描。
  增加 test_subdirectory_inherits_anchored_ancestor_rules：worktree/.gitignore 为 `/packages/app/vendor/*` + `!/packages/app/vendor/infogami/`，从 packages/app 索引只放行对应目标；info/exclude 的 `/packages/app/generated.py` 同样正确排除。中间 .gitignore 可覆盖高层规则。对子目录外同名路径不能错误套用 `/vendor/`，不得遍历/下载兄弟目录。

```python
def test_submodule_pin_comes_from_gitlink(git_tree):
    client = GitClient(allow_file_transport=True)
    context = read_git_context(git_tree.root, client=client, timeout=5.0)
    assert context is not None
    refs, diagnostics = read_submodules(
        git_tree.root, context, client=client, timeout=5.0)
    assert diagnostics == ()
    assert [(r.local_path, r.path, r.expected_commit) for r in refs] == [
        ("vendor/dependency", "vendor/dependency", git_tree.child_pin)]
    assert refs[0].expected_commit != git_tree.child_next
```
- [x] **Step 3: 运行红灯。** `pytest tests/unit/source/test_git.py -q`，预期接口缺失；Git 缺失时只跳过真实 fixture，命令错误处理 stub 测试仍执行。
- [x] **Step 4: 实现读取与命令边界。** stage-0 gitlink 读取 pin，Git config 读取 .gitmodules 路径/URL；参数数组、stdin=DEVNULL、禁交互认证提示、超时/取消清理子进程。POSIX 清理 process group，其他平台至少清理直接子进程并记录能力限制。默认 remote 取当前分支的 tracking remote；无 tracking remote 或 detached HEAD 时回退 origin。无可用 remote 不把相对 URL 猜成本地路径，而报告无法补全。
  URL 必须覆盖 HTTPS、ssh:// 和 SCP（user@host:path）。按 Git 的“仓库 URL 作为目录”语义处理 ./ 与 ../，不能裸用 urllib.urljoin。断言 https://host/org/main.git + ../dep.git → https://host/org/dep.git，git@host:org/main.git + ../dep.git → git@host:org/dep.git。检查本地 submodule URL override，校验实际采用的最终 URL；给 Git 传入仅允许 http/https/ssh/git 的协议策略，禁止 ext/file，防止配置的 URL rewrite 绕过初步检查；file 仅在明确本地 fixture 客户端开启。
- [x] **Step 5: 接入祖先规则并绿灯。** discovery 在 scope 未注入时可进行只读 GitContext 引导；prepare_sources 则传入已加载 context 的 scope，避免重复读取。使用每条 RuleSource 的原 base 匹配候选路径，不重写正则/通配符文本；Git 存在时读取 worktree 至所选根 parent 的祖先规则，info/global 以 worktree 为锚。无 Git 不向任意父目录搜寻 .gitignore，默认过滤仍只检查所选根内部路径。
  越界路径、symlink 父路径、危险/相对绕过 URL、非零退出、超时、取消和日志脱敏均有测试；取消清理后重抛。钩子用独立空目录关闭，自定义 update 命令由 --checkout 覆盖。read-only 元信息不授权索引边界外源码。

### Task 4: 范围内源码的可选补全

**Files:**
- Create: `codesense/source/prepare.py`, `tests/unit/source/test_prepare.py`
- Modify: `codesense/source/git.py`（增加受控 init 方法）、`pyproject.toml`（filelock 依赖）

**Interfaces:**
- Consumes: Tasks 1–3。
- Produces: `prepare_sources(root: Path, specs: Sequence[SourceSpec], *, policy: SourcePolicy, excluded_roots: Sequence[Path] = (), progress: SourceProgress | None = None, client: GitClient | None = None) -> SourceInventory`。
- Produces: `GitClient.initialize_submodule(ref: SubmoduleRef, *, timeout: float) -> GitResult`，只对已核验的缺失安全路径调用。
- ModuleResult.status: `indexed_local`, `excluded`, `fetched`, `missing_local`, `fetch_failed`, `metadata_insufficient`, `blocked_local_state`, `preparation_limit`。

- [x] **Step 1: 写完整路径测试。** 默认 vendor 模块被排除时初始化命令调用数为零；!vendor/ 放行后在 fetch 模式获取父 pin（远端已前进也不取新 commit），嵌套模块继续发现。补全成功只扫描新增根，并保留全部原有 SourceFile 和项目路径前缀。
  必须使用同时激活 JavaLanguage/PythonLanguage 的 prepare_sources 集成测试证明：默认 vendor 两模块均不 fetch、不下钻；!vendor/infogami/ 的定向放行仅 fetch 该模块，不 fetch vendor/js/wmd。不能只用单语言测试掩盖共享规则问题。

```python
def test_allowed_missing_module_uses_pinned_commit(git_tree):
    (git_tree.root / ".gitignore").write_text("!vendor/\n")
    inventory = prepare_sources(
        git_tree.root, (source_spec(PythonLanguage()),),
        policy=SourcePolicy(), client=GitClient(allow_file_transport=True))
    assert {f.path for f in inventory.files} == {
        "main.py", "vendor/dependency/core.py"}
    module = next(m for m in inventory.report.modules
                  if m.path == "vendor/dependency")
    assert (module.status, module.actual_commit) == ("fetched", git_tree.child_pin)
    assert not any(d.is_gap for d in inventory.report.diagnostics)
```
- [x] **Step 2: 写本地优先和失败测试。** 现有模块 dirty/不同 HEAD、不含有效 .git 的非空源码目录均只扫描、不初始化；local 模式零网络；ignore 模式对已知子模块整根排除。网络/权限/只读失败保留本地清单并输出具体模块/阶段/expected_commit/stderr。无 Git 正常清单且没有“源码不完整”警告；有 .gitmodules 但 pin 缺失时不猜版本，只有明确缺失且应纳入的路径才 is_gap=True。
  test_only_absent_or_completely_empty_module_can_initialize 固定：不存在和完全空目录可补全；仅有 .git 文件、仅有隐藏文件或任意普通文件均不可初始化。使用 lstat/scandir 逐项检查，不用“没有支持语言源码”代替“完全为空”。源码根放在带缺失兄弟子模块的外层 Git 仓库内，断言不会下载边界外模块。
- [x] **Step 3: 运行红灯。** `pytest tests/unit/source/test_prepare.py -q`；预期准备入口缺失或行为不符。
- [x] **Step 4: 实现准备编排。** 先收集可用只读 Git/规则信息并构造 scope，再扫描本地；无元信息正常继续。缺失模块用 decide_project 判断，只有 included=True 才补全，traverse-only 祖先不能作为下载对象。源码缺失严格指不存在或完全为空，其他非空状态都不初始化。补全深度/数量预算不截断现有扫描；成功后只扫新增根，按父根/path/pin 去重。总 deadline 下各 Git 使用 min(剩余预算, git_timeout)，临时失败最多重试 policy.retries，锁内/重试前重新检查空目录与链接边界。
- [x] **Step 5: 加锁与竞态验证。** 用 FileLock 锁住补全过程，同一用户临时目录下以规范化源码根摘要命名，等待时间计入总预算，不建立第二份源码缓存；锁内重新核验缺失状态。测试两个进程准备同项目不重复更新，以及进程退出释放锁。已完整本地项目不为读源码申请写锁。超时/数量/嵌套深度/取消均有测试，补全的耗时不能随每 query 重复发生。
- [x] **Step 6: 绿灯。** `pytest tests/unit/source -q` 全通过；本地相对 URL fixture 能按固定 pin 准备；模拟失败的测试检查原文件字节和已有 HEAD 完全未改变。

### Task 5: 将最终文件清单接入既有索引器

**Files:**
- Modify: `codesense/indexing/pipeline.py:111`, `codesense/indexing/pipeline.py:294`
- Create: `tests/unit/indexing/test_source_scope.py`
- Test: `tests/unit/indexing/test_scan_hooks.py`, `tests/unit/indexing/test_file_nodes.py`, `tests/unit/indexing/test_relations.py`, `tests/unit/lang/test_registry.py`

**Interfaces:**
- Consumes: `prepare_sources` 及 SourceInventory。
- Extends: `build_index(root, *, ...existing_args, source_policy: SourcePolicy | None = None, source_progress: SourceProgress | None = None, excluded_roots: Sequence[Path] = ()) -> BuildResult`。
- Internal: `_scan_language` 增加 `files: Sequence[SourceFile]`，不再自行调用 source_files/rglob；其他扫描和构图参数原样保留。
- Produces: 原 BuildResult/Stats 不增加必填字段；`payload["source_scope"]` 保存 SourceReport 的 JSON 兼容投影以及 include/exclude/submodule 模式，不保存 callable 或秘密。

- [x] **Step 1: 写集成测试。** Toy/Hook adapter 在 !vendor/ 前后扫描路径符合范围；scope 决策后 adapter.scan_file 每个 `(language,path)` 恰好一次，前缀是原项目相对路径。保持现有声明→文件 ID 顺序、语料观察者调用和 error-only 文件诊断。

```python
def test_scope_is_applied_once_before_existing_scanner(tmp_path):
    (tmp_path / "vendor").mkdir()
    (tmp_path / "main.hook").write_text("source")
    (tmp_path / "vendor/dependency.hook").write_text("source")
    (tmp_path / ".gitignore").write_text("!vendor/\n")
    adapter = HookAdapter()
    result = build_index(tmp_path, languages=[adapter],
                         source_policy=SourcePolicy(submodules="local"))
    assert set(adapter.scans) == {"main.hook", "vendor/dependency.hook"}
    assert result.stats.files == 2
    assert result.payload["source_scope"]["policy_version"] == "source-scope:1"
```

本测试 HookAdapter 在测试文件内从既有 HookAdapter 派生，仅令 derive_graph 返回空 RelationBatch；vendor 排除来自共享默认规则。既有 HookAdapter 的 derive_graph 只适配一对声明，不直接用于两文件图断言。
- [x] **Step 2: 固定算法不变的证据。** 对同一最终输入清单的 fixture，比较现有期望 symbols/postings/edges、scan_diagnostics、declaration_count、sentences 和 Stats；新增 source_scope 不参与比较。共享目录黑名单扩大带来的范围变化另测并显式说明，不能把它描述为算法回归或无条件承诺旧默认范围一致。复用已有关系/文件节点精确断言，不更新旧预期掩盖变化。
- [x] **Step 3: 运行红灯。** `pytest tests/unit/indexing/test_source_scope.py -q`；新增范围测试失败。然后运行现有相关测试保存可对照结果，环境故障单独记录。
- [x] **Step 4: 接线。** 在语言列表确定后构造 SourceSpec，调用 prepare_sources 一次并按语言分组最终 files，依次交给原 _scan_language。保留扫描、异常语义、GraphBuilder/derive_graph、词项和关系计算体；只替换文件来源。任一 parser 不可用仍按现有语义失败。
- [x] **Step 5: 绿灯。** 运行本任务全部测试加 `tests/unit/indexing/test_index_build.py`；验证两个语言对目录遍历只准备一次，自定义输出目录通过 excluded_roots 排除。in-memory build 不创建索引目录；Git fetch 模式仍可能进行明确允许的源码补全，local 模式不会。

### Task 6: Project、CLI 与持久诊断接入

**Files:**
- Modify: `codesense/project.py:94`, `codesense/project.py:243`, `codesense/cli.py:80`, `codesense/cli.py:168`, `codesense/cli.py:214`
- Create: `tests/unit/test_project_source_scope.py`
- Modify/Test: `tests/unit/test_cli.py`, `tests/unit/test_index.py`, `tests/unit/test_python_index_compatibility.py`

**Interfaces:**
- Extends: `Project.build(..., source_policy: SourcePolicy | None = None, source_progress: SourceProgress | None = None, **grounding) -> Project`，必须作为显式参数，不能漏进 **grounding。
- CLI init 增加可重复 `--include PATTERN` / `--exclude PATTERN`、`--submodules {fetch,local,ignore}`、`--source-timeout`、`--git-timeout`、`--submodule-max-depth`、`--submodule-max-count`、`--submodule-retries`，默认值从 SourcePolicy 提取一处定义。
- SearchResult 类型不变，Project.search 取得原结果后追加必要范围诊断到既有 notes；SearchResult.hits/route/elapsed 不重写。

- [x] **Step 1: 写参数接线测试。** CLI 非默认参数通过 mock Project.build 检查注入 SourcePolicy；非法/NaN/inf 预算返回退出码 2。Project.build 的 destination 使用 expanduser().resolve()，SourceScope 对 root/excluded_roots 同样统一规范化；测试相对 --out 和通过 symlink 指向项目内部的输出均被正确排除。既有 --force、向量参数校验、索引根发现和返回码保持。
- [x] **Step 2: 写报告兼容测试。** 新索引 source_scope 随 Index.save/load 往返，不修改 FORMAT_VERSION=3 或 IndexMeta；旧 v3 无此字段仍可打开、查询，info 显示“范围报告未记录”，不宣称已补齐，也不为缺字段给全部搜索加失败警告。构建阶段逐模块输出补全失败和排除摘要；info 展示精简报告及原因。
- [x] **Step 3: 写 agent 诊断测试。** 保存 fetch_failed 的 payload，重新 open 后 lexical search 有命中/空命中均带同一必要警告，--script 的 explain 也可见。排除 vendor 是正常范围说明，不冒充下载失败。patch GitClient 使任何调用都失败，确认 open/query/info 仍通过。断言原 hits、分数、route、elapsed 保留。

```python
def test_cli_scope_parameters_reach_policy():
    args = _parser().parse_args([
        "init", "repo", "--submodules", "local",
        "--include", "vendor/infogami/", "--exclude", "scratch/"])
    assert args.submodules == "local"
    assert args.include == ["vendor/infogami/"]
    assert args.exclude == ["scratch/"]
```

同文件补充 `test_project_search_keeps_gap_note_for_empty_hits`：用 make_searchable_index 的 payload 添加 source_scope 的 SourceReport 投影，其中 SourceDiagnostic(path="vendor/infogami", stage="fetch", code="network_unreachable", message="fetch failed", is_gap=True)；对无命中 query 断言 hits==[]，且任一 note 同时包含 vendor/infogami 与 network_unreachable。对原命中 query 比较添加诊断前后的命中顺序与分数完全相同。
- [x] **Step 4: 运行红灯并最小实现。** `pytest tests/unit/test_project_source_scope.py tests/unit/test_cli.py -q`；先确认新参数/诊断测试失败，再接线。诊断通过 logging/stderr 在 verbose=False 时仍输出必要失败警告；普通逐文件进度继续受 verbose 控制，用户传回调时组合输出不重复执行准备。
- [x] **Step 5: 绿灯。** 运行上述测试加 `tests/unit/test_index.py tests/unit/test_python_index_compatibility.py`。只使用既有 notes 和 payload 扩展，避免改 search.py、index.py、索引 schema 或在线 QL。源码范围变化需显式 init --force，不引入自动下载/自动重建。

### Task 7: 文档与整体边界验收

**Files:**
- Modify: `README.md`, `ARCHITECTURE.md`, `CHANGELOG.md`
- Update: 本设计/计划中的完成状态，只有实际完成后才勾选。
- Test: 全仓必需检查及现有 evaluation 路径分类测试。

**Interfaces:**
- Consumes: 前六任务已通过的核心功能；不新增运行时 API。
- Produces: 可复制的使用说明、明确范围诊断、完整验证记录。

- [x] **Step 1: 写使用说明。** 示例 local、!vendor/、`vendor/*` + `!vendor/infogami/`、目录 include 的内部过滤；列出共享黑名单及语言专属规则，说明新的默认范围不与旧 Java 规则完全相同。说明 fetch 默认、固定 pin、不覆盖、支持语言和显式重建。评估下载器/runner 不改；现有 runner 若触发构建则继承核心 fetch，不声称已有 local 参数。离线构建必须显式传 SourcePolicy(submodules="local") 或 CLI --submodules local；离线运行完整评估前需由调用方确保该策略/已准备索引，不能默默换核心默认值。
- [x] **Step 2: 更新架构与 changelog。** 架构图加入 source 作为中性源码发现层及允许依赖方向；只记录本轮确实实现和验证的范围行为，不声称新解析能力或 benchmark 提升。不把计划完成写成产品完成。
- [x] **Step 3: 运行聚焦与慢测试。** 激活 codesearch 后执行 `pytest tests/unit/source tests/unit/lang/test_source_paths.py tests/unit/lang/test_registry.py tests/unit/indexing/test_source_scope.py tests/unit/test_project_source_scope.py tests/unit/test_cli.py tests/unit/test_python_index_compatibility.py`。单测只能显式注入受控 file 传输客户端或 local 策略；增加禁止意外初始化的 guard，真实网络不是成功前提。真实语言解析回归另执行 `pytest -m slow tests/integration/test_java_relations.py tests/integration/test_python_indexing.py tests/integration/test_python_queries.py tests/unit/lang/test_java_scanner.py tests/unit/lang/test_python_scanner.py`；原计划的 test_index_build.py 没有 slow 用例，不能以零用例冒充通过。依赖缺失单独报告，不运行真实模型/完整 benchmark。
- [x] **Step 4: 运行仓库必需检查。** 依次 `ruff check .`、`ruff format --check .`、`pytest`；如失败定位是本轮回归或环境/已有问题，修复本轮问题后重跑相关检查。避免格式化无关文件或修改 legacy。
- [x] **Step 5: 审阅最终 diff。** 确认 evaluation/、ql/、scan/scan_file、关系推导和检索算法没有业务改动；共享路径函数的旧测试仍通过；没有新增运行产物/密钥；没有提交或推送。产出哪些文件改了、范围如何变、测试证据与已知限制的简短交付说明。

## 执行顺序与自审结论

顺序为 1 → 2 → 3 → 4 → 5 → 6 → 7。任务 2、3 在 Task 1 后技术上可独立，但共用类型和错误模型多，建议在当前会话顺序实施，避免并行编辑接口漂移。用户已授权在当前会话实施；七项任务已完成，检查结果及限制见文末。

自审覆盖：五项已确认修改范围分别映射 Task 1–2、Task 2、Task 5、Task 3–4、Task 6；最小范围记录在 Task 5–6，验证在各 Task 和 Task 7。五项 Review Focus 均有具名测试场景。后续扩展的全量 hash/新状态机/generation/严格模式没有进入实现步骤。

类型链为 SourceSpec → SourceScope/discover_sources → prepare_sources → SourceInventory → build_index.payload.source_scope → Project/CLI；没有 text/lang → indexing、核心 → evaluation 或 ql → 外部模块的新依赖。验收以范围集合和既有索引事实为准，不以真实网络或检索指标变化证明正确性。

参考接口：[pathspec 0.12.1 GitIgnoreSpec](https://github.com/cpburnz/python-pathspec/blob/v0.12.1/pathspec/gitignore.py)、[Git wildmatch pattern](https://github.com/cpburnz/python-pathspec/blob/v0.12.1/pathspec/patterns/gitwildmatch.py)、[filelock](https://py-filelock.readthedocs.io/en/latest/)。只采用匹配与锁的基础接口，不将它们的高级行为搬入索引器。

## 2026-12-02 审核意见处理记录

本次核对了现役代码、TaskFlow 实际快照和 Git 官方规则；只修订设计/计划，未实施产品代码。

| 意见 | 处理与原因 | 落点 |
| --- | --- | --- |
| Java 绕过 vendor，导致默认多语言意外 fetch | 采纳。现有 Java.skip_parts 确实没有 vendor，而 pipeline 默认所有语言；新增项目级共享黑名单与 decide_project，未知模块不靠任一语言放行。共享化会改变 Java 默认范围，明确承认该范围变化。 | Task 1、2、4 |
| vendor/* + !vendor/infogami/ 无法定向放行 | 采纳。实际 Ansible .gitignore 存在 `_vendor/*` + `!_vendor/__init__.py`；新增 traverse-only 通路，父目录仅默认拒绝时可定向下钻，显式 ignore 父目录未撤销时仍禁止。此为索引默认层的扩展，不声称 Git 自身会穿透显式忽略目录。 | Task 1、2 |
| 目录 include 顺带放行整个子树 | 采纳。目录 include 只解目标/祖先，不取消内部新匹配的 tests/环境/产物规则；删掉“必须再 exclude 模块 tests”的示例暗示。 | Task 1、6 |
| 子目录调用缺祖先 .gitignore 与锚点 | 采纳目标，调整实现。保留规则原 base 并转换候选路径坐标，不改写通配符文本；重写复杂模式容易改变转义/锚定语义。 | Task 3、4 |
| 空目录、detached remote、SCP/相对 URL | 采纳。实际 OpenLibrary infogami 是空目录；明确只有不存在/完全空可初始化，origin 回退与 SCP 支持，最终 URL/传输协议均校验。无 remote 不采用 Git 的本地目录上游兜底，因为生产默认禁止本地 file 传输，照常索引本地源码并诊断。 | Task 3、4 |
| 默认 fetch 影响离线评估/测试 | 采纳风险说明，选择文档/测试方案，不改评估脚本或核心默认值。既定范围不包含 runner 修改；文档必须说明默认构建会 fetch，离线调用方需 local，不虚构已有 runner 开关。 | Task 4、7 |
| destination 规范化、file_globs、legacy skip_parts | 采纳并细化。输出路径统一 resolve；仅 /dirname/ 桥接；rglob 含斜杠模式保留递归前缀，不将“按相对路径”误写成从根锚定。 | Task 2、6 |

验证记录：只读确认 Java/Python 默认目录差异、默认多语言枚举、destination 未 resolve、评估 build 未注入 source_policy；Ansible 根 .gitignore 第 98–99 行的局部放行与 OpenLibrary 空目录均已核对。在 codesearch 环境的临时目录中对照 Path.rglob，确认 pkg/*.py 同时匹配 pkg/one.py 与 outer/pkg/two.py，不匹配 pkg/deep/three.py。未运行新产品功能测试，原因是仍未实施。

规则依据：[Git ignore 的作用域、锚点及父目录限制](https://git-scm.com/docs/gitignore)、[Git 子模块默认 remote 与相对 URL](https://git-scm.com/docs/git-submodule)。

## 实施与验证记录（2026-12-02）

- 七项任务已实施，保留未提交改动；evaluation、ql、解析/关系/词项/检索算法及 Index 格式没有业务改动。
- 已验证用户追加约束：traverse-only 不读内部 .gitignore，通用叶反向规则不生成全局通路，无 Git 命令时本地发现正常。目录 include 保留内部默认规则。
- 独立审阅指出四项 Important：通路被通用叶规则误放行、符号链接别名绕过元数据排除、输出祖先/根误排除全部源码、子模块 info/exclude 加载时机/优先级不同。另将缺 gitlink 的声明诊断作为基础能力补齐。八个失败断言已先复现，再统一修复并转绿。
- 其他验证包含坏 symlink 不阻断兄弟扫描、回调与持久诊断一致、脏子模块不同 HEAD 保留、两级相对 URL/pin、深度/数量预算，以及同步线程和两个独立进程竞争同一准备锁。
- 真实 CLI 临时项目 init → info → lexical query 均退出 0；!vendor/ 放行的 dependency 函数可被命中。OpenLibrary 只读 local 核验：245 文件，默认两个 vendor 模块 excluded；include infogami 后仅该模块报告 missing_local。
- `ruff check .`、`ruff format --check .`、`git diff --check` 通过。完整 pytest：1513 passed、1 failed、118 deselected；唯一失败是修改前及单独重跑均复现的 `tests/integration/evaluation/test_codegraph_cli.py::test_timeout_kills_child_and_keeps_partial_output`，0.3 秒内未产生预期 partial 输出。沙箱内另有本地端口权限失败，正常权限重跑已排除这些环境问题。
- 另选真实 Java/Python 解析、关系及查询 slow 测试：48 passed、5 deselected；未运行真实模型或完整 benchmark。
- 独立 reviewer 在报告上述问题后因服务额度中断，未给出最终完整审阅结论；收到的问题已用 RED→GREEN 测试修复，余项由实施者自审，不宣称已获得完整独立验收。

执行取舍：在用户当前 dev checkout 保留可审阅改动；必要依赖已安装到 codesearch（pathspec 新增、filelock 已满足）；无固定目录前缀的负模式不用于穿透黑名单；将计划误指向无 slow 用例文件的命令换为真实解析测试；输出与源码同根时仅排除 Index 的实际三个产物路径；为保证本地/新下载模块范围一致，加入只读元信息回调和显式规则优先级；既有 CodeGraph 超时失败不越界修改。完整逐任务日志保留在本计划专属、Git 忽略的执行目录中，未提交或推送。
