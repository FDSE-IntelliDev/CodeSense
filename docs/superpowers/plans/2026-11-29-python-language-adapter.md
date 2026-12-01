# Python Language Adapter Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 为 agent 提供可处理局部损坏源码的 tree-sitter Python 索引能力，接通现有 QL 与 TaskFlow 检索评测。

**Architecture:** Python adapter 负责语法、作用域和关系解析，通用 pipeline 管理符号、文件节点、postings 和产物。QL 复用共享匹配器，通过语言作用域隔离 framework expansion；Python 限定名和恢复状态贯穿索引、结果及评分。

**Tech Stack:** Python ≥3.10、现有 tree-sitter<0.22.0 / tree-sitter-languages、dataclasses、pytest、ruff；不引入目标项目运行依赖。

**Spec:** [已确认设计](../specs/2026-11-29-python-language-adapter-design.md)，包括第 7 节跨语言 satisfier 契约。

> 状态：任务 1–11 首版已实施；2026-12-01 提交前检查通过，历史实施与本次验证记录见文末。
> 2026-11-30：按现役代码及测试契约修订；修订对应关系见文末，任务进度见各项复选框与文末记录。

## Global Constraints

- 运行代码和测试前执行 `conda activate codesearch`；以下命令均以仓库根目录为工作目录。
- 不执行目标源码，不 import 目标项目，不要求安装其依赖；核心扫描不以 `ast.parse()` 成功为前提。
- `codesense/ql/` 保持标准库隔离，不反向依赖 lang/indexing/evaluation。
- parser 懒加载、可注入；每个文件只 parse 一次，不把全项目语法树长期保留在内存。
- Stage 1 在 `scan_file` 返回前完成单文件语义归一化；随后 `_symbol_row` / annotation postings 即冻结。Stage 2 的 `derive_graph` 仅返回 RelationBatch，不回写声明、symbols 或 postings。
- 行号一基、列号零基且按 UTF-8 字节计；展示范围包含 decorator，定义位置另存。
- 新字段保持可选；format v3 的 Java 索引保持可读，缺失解析状态默认 `complete`。
- Java 既有行为保持；旧 adapter 的 `scan(source)` 和 `derive_relations(context)` 继续可用。
- 参数从入口注入；API key 只从 `CODESENSE_API_KEY` 或未跟踪的既有密钥配置读取。
- 保留已有未提交改动、源码快照和 benchmark；不改脚本顶部的 benchmark/model/output 默认值。
- 不运行付费模型、不下载新仓库、不覆盖既有索引或正式评测报告；离线验收产物写临时目录。
- 本次不实现运行时类型推断、完整 MRO、reads/writes、flows_to、LSP 或增量索引服务。
- 本次不顺带重写 planned 短路、结构加成等既有问题；遇到相关失败单独记录。
- 未经用户明确要求不 commit/push。下文“完成任务”指留下可 review 的改动与验证记录；执行前按 using-git-worktrees 决定隔离方式，不丢失当前未提交的 TaskFlow 接入代码。

## Review Focus

- 装饰声明、同名重定义和 property getter/setter：位置能区分身份，局部损坏不会吞掉完好兄弟或伪造 owner。（任务 2、8）
- import 别名被参数/赋值遮蔽，以及 src/lib、多源码根、namespace package：只解析唯一可确认目标。（任务 4、5）
- Java/Python 同名 decorator：framework 派生规则在编译统计、执行及重载后均保持语言隔离。（任务 7、8）
- 无声明模块与模块级导入：仍有文件节点；imports 的两类物理目标在软关系和硬结果投影中一致，派生 references 的文件目标在软校验/Boost 中可达。（任务 5、6、9）
- 旧 Java 缓存与 Python 限定方法 gold：旧索引仍可用，旧空 Python 索引失效，同名异主方法不能产生假召回。（任务 8、10、11）
- 包边界与 Python 名称查找：不生成任意路径后缀；方法裸名称查找跳过 class；decorator 在定义环境内解析并于 Stage 1 定稿。（任务 2–4）
- calls/imports 同步生成 references；混合 edge 元组逐 kind 投影，不互相扩展 anchor；references-only 脚本保持原有输出。（任务 5、9）
- Hit 元数据经过实际 `_hit_dict` 落盘仍完整，总指标/at_k 共用限定名口径；同 repo/commit 的所选记录先聚合语言再打开缓存。（任务 8、10）

## 文件职责与依赖

| 文件 | 职责 |
|---|---|
| `codesense/lang/base.py`、`codesense/lang/__init__.py` | frozen 扫描事实、诊断、项目文件上下文；可选协议与 adapter 注册 |
| `codesense/lang/python/{__init__,scanner,scopes,decorators,bindings,relations}.py`，新增 | adapter、tree-sitter 扫描、单文件名称查找、decorator postings、项目 module 绑定、关系解析 |
| `codesense/lang/paths.py`，新增；`codesense/text/corpus.py`、`evaluation/trace_search.py` | 生产/测试文件分类与可选路径筛选；挖掘、索引、评分复用同一规则 |
| `codesense/indexing/pipeline.py`、`codesense/indexing/relations.py` | 调用可选 hook、保留扫描事实、文件节点及图统计；通用边合法性校验 |
| `codesense/index.py`、`codesense/project.py`、`codesense/ql/frag.py`、`codesense/search.py` | 诊断/身份往返、实际语言、能力版本、恢复状态与结果元数据 |
| `codesense/ql/store/base.py`、`codesense/ql/term_resolution.py`、`codesense/ql/satisfiers/base.py`、`codesense/indexing/expansion.py` | 带语言作用域的 expansion 与共享命中路径 |
| `codesense/ql/compile/{spec,relation_endpoints,plan,emit}.py`、`codesense/ql/script.py`、`codesense/llm/{schema,compiler,codegen}.py` | Python targets、imports 逻辑端点、脚本属性白名单、脚本等价与语言提示 |
| `evaluation/retrieval_metrics.py`、`scripts/evaluation.py` | 限定名评分、Hit 报告序列化、按 repo/commit 聚合语言的缓存能力检查 |
| `evaluation/python_adapter_validation.py`、`scripts/validate_python_adapter.py`，新增 | 可复用的离线 gold 覆盖验证与薄入口 |

依赖顺序：`1 → 2 → 3 → 4 → 5 → 6 → 8 → 9 → 10 → 11`。
任务 7 依赖任务 1，可在任务 6 后完成、任务 8 前合入。这里是接口依赖，不要求并行执行。
通用事实、身份、expansion、QL 和评分共同完成同一条端到端能力，按本计划推进，不拆成互不兼容的第二套实现。

### Task 1: 冻结扫描事实、诊断和可选扩展协议

**Files:** Modify `codesense/lang/base.py`、`codesense/lang/__init__.py`；Test `tests/unit/lang/test_registry.py`，Create `tests/unit/lang/test_scan_facts.py`。

**Interfaces:**
- 保留现有 dataclass 的字段顺序；新增字段只追加并给默认值。
- 新增 frozen `SourceSpan(line: int, column: int, end_line: int, end_column: int)`，行一基、列零基。
- 新增 `ParserUnavailableError(RuntimeError)`，构造参数 `(language: str, detail: str)`；表示 grammar/依赖不可用，与源文件语法诊断分开。
- 新增 frozen `DeclarationKey(lexical_name: str, definition_line: int, definition_column: int)`，文件内身份；跨文件配合 IndexedDeclaration.file。
- 新增 frozen `ScanDiagnostic(code: str, span: SourceSpan, message: str = "")`，code 使用 `error/missing/skipped_declaration`；`ScanDiagnostics(items: tuple[ScanDiagnostic, ...] = (), recovered_declarations: int = 0, skipped_declarations: int = 0)`。
- `Declaration` 追加 `definition_span: SourceSpan | None = None`、`parse_status: str = "complete"`；`AnnotationUse` 追加 `canonical_name: str = ""`。
- 新增 frozen `ScopeFact(scope_id: str, parent_id: str | None, kind: str, span: SourceSpan, deferred: bool | None = None)`；`BindingFact(scope_id: str, name: str, kind: str, target: str, span: SourceSpan, owner: DeclarationKey | None = None, relative_level: int = 0, conditional: bool = False, imported_module: str = "", parameter_kind: str = "")`；`UseFact(scope_id: str, kind: str, name: str, span: SourceSpan, owner: DeclarationKey | None = None, qualifier: str = "", target_kind: str = "")`。
- scope_id 在文件内由 lexical owner 和定义位置确定；模块 scope 固定为 `module`，parent_id 为 None，scope kind 为 module/class/function/lambda。Binding kind 使用 `declaration/parameter/assignment/deletion/import_module/import_symbol/global/nonlocal`；Use kind 用现有关系名与 `base`。无法确认 target 时保留空字符串和事实，不当作成功解析。parameter_kind 只记录 positional/vararg/keyword_only/kwarg，默认空表示未提供参数槽证据。
- `parent_id` 表示词法包含，不等于名称可见性链。UseFact.scope_id 是表达式实际求值的环境：decorator/default-value/base 位于定义所在的外层环境，函数体位于新函数 scope；裸名称与属性查找由不同规则处理。
- `ScanResult` 追加默认空的 `scopes/bindings/uses` tuple 与默认空 diagnostics，不删除 declarations/references。
- 新增 frozen `IndexedSource(file: str, symbol_id: int, scan: ScanResult, declarations: tuple[IndexedDeclaration, ...])`；file 为相对 POSIX 路径，symbol_id 为该文件节点 ID。`RelationContext` 追加 `files: tuple[IndexedSource, ...] = ()`。
- 可选独立协议：`FileScanner.scan_file(source: str, *, path: str) -> ScanResult`、`ProjectGraphDeriver.derive_graph(context: RelationContext) -> RelationBatch`；不将它们设为旧 Language 的必需成员。

- [x] **Step 1: 写契约失败测试。** `test_old_scan_and_relation_construction_still_work` 断言 `ScanResult(())` 的新增 tuple 为空、状态计数为零、`RelationContext(())` 的 files 为空；`test_fact_records_are_frozen` 断言修改 span/binding 抛 FrozenInstanceError；`test_definition_position_disambiguates_same_name` 断言相同 lexical name 不同定义位置的 key 不相等。
- [x] **Step 2: 验证 RED。** Run `pytest tests/unit/lang/test_scan_facts.py tests/unit/lang/test_registry.py -v`，新类型导入或缺少新字段导致失败，旧 ToyLanguage 测试保持。
- [x] **Step 3: 实现上述 dataclass 和独立协议并导出。** 字段的精确语义写入 docstring；lang/base 不依赖 tree-sitter，也不执行 IO。
- [x] **Step 4: 验证 GREEN。** 重跑 Step 2；确认旧 adapter 仍满足 Language protocol，Java 的既有位置参数构造不变。

### Task 2: Python tree-sitter scanner 与局部错误恢复

**Files:** Create `codesense/lang/python/scanner.py`、`tests/unit/lang/test_python_scanner.py`、`tests/unit/lang/python_support.py`；依赖任务 1。

**Interfaces:**
- `PythonDeclarationScanner(parser: object)`；`for_python() -> PythonDeclarationScanner` 懒调用 `get_parser("python")`，加载失败包装为 ParserUnavailableError 并保留异常链。
- `scan(source: str, *, path: str = "") -> ScanResult`；source 只编码一次，一次 parse，独立于 ast.parse。
- 首版 kind：class、function、method、field、variable；__init__/__new__ 都保留为 method。参数、普通局部变量、lambda 只进入 scope/binding facts。
- 声明展示 span 包括 decorator；definition_span 从 def/class 开始；name 简单名、container 为 lexical owner、qualified_name 固定为文件内 lexical name（如 `Service.run`、`outer.inner`）。Stage 1 直接写入 symbols；任务 4 只构建内部 module-qualified 解析键，不补写或改变此字段。
- parse_status 仅 `complete/recovered`；不可确认声明不输出，用 diagnostics 记录。
- 实施补充契约：BindingFact.conditional 标记 if/try/match/循环等非保证执行绑定，不能据此确定 decorator 内建身份；imported_module 保存实际导入的完整模块名，target 保存绑定值身份。`import pkg.sub` 绑定 name=pkg/target=pkg/imported_module=pkg.sub，显式别名 target=pkg.sub；from-import 的 imported_module 为模块部分，相对层级另存。避免名称绑定正确却将 imports 边错连到父包文件。

- [x] **Step 1: 写失败测试。** 以下测试使用真实 Python grammar，标记 slow；parser 注入和 import 无副作用测试不标 slow。
  - `test_extracts_class_functions_async_nested_and_attributes`：模块函数/function、类方法/method、嵌套函数/function、类属性/field、模块赋值/variable；async 在 modifiers。
  - `test_signature_and_docstring_belong_to_exact_owner`：多行参数/默认值/返回类型进入 signature，函数体不进入；嵌套 docstring 不归给外层。
  - `test_truncated_tail_keeps_ready_function`：`def ready():\n    return 1\n\ndef unfinished(\n` 保留 ready，不制造 unfinished，diagnostics 非空。
  - `test_missing_colon_keeps_following_valid_function`：错误定义不输出、后续完整定义仍存在。
  - `test_broken_method_does_not_drop_class_siblings`：类中 `answer =` 所在方法 recovered；good/later 完整，类与方法 owner 仍正确。
  - `test_unicode_columns_use_utf8_bytes`、`test_duplicate_and_property_definitions_keep_distinct_keys`、`test_empty_and_error_only_source_return_diagnostics_without_exception`。
- [x] **Step 2: 验证 RED。** Run `pytest -m slow tests/unit/lang/test_python_scanner.py -v -rs`，预期新模块尚不存在；不能将缺 grammar 的 skip 当作通过。
- [x] **Step 3: 实现 scanner。** 一次 DFS 维护作用域栈；按完整 header 判身份；收集最外层 ERROR/MISSING 区间。对每个使用片段检查局部错误和 owner，不以整个 root/class.has_error 过滤兄弟。直接从节点切片，不补写源码、不执行字符串。重复绑定保留多值，不按名字覆盖。decorator/default-value/base 的 use 记录外层求值 scope，函数体另开 scope，不因语法节点位于声明下方而混淆两者。
- [x] **Step 4: 验证 GREEN。** 重跑 Step 2，并验证 `test_parser_is_injected_and_import_is_lazy`、`test_missing_grammar_raises_parser_unavailable`。对不被 grammar 支持的语法返回局部诊断；grammar 无法加载是依赖故障，不宣称源码可完整解析。

### Task 3: Decorator、modifier、Python adapter 和文件策略

**Files:** Create `codesense/lang/python/__init__.py`、`codesense/lang/python/scopes.py`、`codesense/lang/python/decorators.py`、`codesense/lang/paths.py`、`tests/unit/lang/test_python_scopes.py`、`tests/unit/lang/test_python_decorators.py`、`tests/unit/lang/test_source_paths.py`；Modify `codesense/text/corpus.py`、`evaluation/trace_search.py`、`tests/unit/evaluation/test_trace_search.py`；依赖任务 2。

**Interfaces:**
- `PythonLanguage(scanner: PythonDeclarationScanner | None = None)`，name=`python`，file_globs=`("*.py",)`，indexed_kinds 为任务 2 的五种 kind，container_kinds 包含 class/function/method。
- `scan(source) -> ScanResult`、`scan_file(source, *, path) -> ScanResult`；`annotation_terms(declaration, split) -> list[tuple[str, str]]`；`expansions() -> Mapping[...]` 首版返回空；`derive_relations(context) -> RelationBatch` 返回空，实际图由任务 5 的 derive_graph 提供。
- `python_annotation_terms(use: AnnotationUse, split) -> list[tuple[str, str]]`：完整 `@name`、名称分词、绑定确认后的 canonical 名；参数进入 annotation_arg。
- `PythonScopes(scopes, bindings, declarations=(), *, diagnostics=())` 位于 scopes.py，仅消费当前文件的 frozen 扫描事实；`lookup(name, *, scope_id, line, column=0, allow_forward=True) -> BindingLookup` 返回 found/missing/uncertain、可确认的 binding 及默认空 candidates tuple。不读取项目、不依赖任务 4。函数/lambda 的裸名称查找跳过 class，局部绑定遮蔽覆盖整个函数块；类体名称及定义处 decorator 使用对应类体环境和可确认的先前绑定。global/nonlocal 单独处理，当前函数的未知写入不能被重定向忽略。模块/类绑定按声明或赋值完成时点生效，不以目标 token 的位置提前生效；延迟函数体可查唯一的后续模块定义，Stage 1 decorator 显式传 allow_forward=False。
- 诊断归属最内层 lexical scope：同函数的未建模 ERROR 可能隐藏局部绑定，模块/类的先前 ERROR 可能隐藏重绑定，此时不授予确定 canonical/modifier；损坏方法的诊断不污染完好兄弟方法。已知重复/条件绑定通过 candidates 保留事实，未知错误/wildcard 不制造候选。
- class suite 的 global/nonlocal 写入按其实际目标命名空间影响后续查找；删除是独立 deletion 事实，模块/类无条件删除后可向外回退，函数内仍保留局部未绑定约束。条件或延迟写入保持不确定，不伪装为确定赋值或删除。
- `scan` / `scan_file` 在返回最终 ScanResult 前，用 PythonScopes 完成 `AnnotationUse.canonical_name` 及内建 decorator/modifier 判定。只根据本文件 import 和局部绑定可证明的身份生成 canonical 名；条件分支、未知重赋值或时序无法确认时保留空值。Stage 2 不追补跨文件 re-export 的 canonical 名。
- `is_test_source(path: str) -> bool` 在 `lang/paths.py` 统一 Java/Python 路径分类；Python `accepts_path(path: str) -> bool` 排除 `test_*.py`、`*_test.py`、`test.py`、`conftest.py` 和既定测试/缓存/venv/build/vendor 目录。`evaluation.trace_search.is_production_source` 和任务 10 的评分分类调用同一 helper；保持各自既有非测试目录过滤。
- conftest.py 是本次统一排除项，相较已有 TaskFlow 挖掘会收紧规则；只作用于后续挖掘/评测，不改写已有 gold。验收遇到历史 gold 的被排除文件时明确报告分类冲突。
- Python 挖掘、索引、评分统一分类；Java trace 与评分原有文件名规则存在差异，分别保留，避免顺带改变旧 benchmark。helper 的 Java 分支遵循现有评分规则，trace 的 Java 早期分支仍走原分类器。
- `source_files(root, language)` 保留旧 skip_parts 行为，并支持可选 accepts_path，相对 POSIX 路径传入，不增加 Python 专属分支。

- [x] **Step 1: 写失败测试。** `test_decorator_arguments_are_tokens_not_executed` 断言带参 decorator 的名称/Unicode 参数进入正确字段，恶意表达式仅作为文本；`test_type_hints_are_not_decorator_postings` 断言参数/返回类型不产生 annotation；`test_shadowed_staticmethod_is_not_a_modifier` 断言同名自定义绑定不产生 staticmethod；`test_builtin_decorators_keep_raw_names_and_modifiers` 覆盖 async/staticmethod/classmethod/property 和显式导入 abstractmethod。新增 `test_stage_one_finalizes_canonical_name_before_postings`，不调用 derive_graph 就能得到 canonical postings 和正确 modifiers；覆盖类体此前遮蔽、方法参数不影响定义处 decorator、后续绑定不伪装为此前绑定。
- [x] **Step 2: 补路径与作用域失败测试。** `test_python_test_names_and_venv_are_excluded` 覆盖四种文件名及挖掘/索引一致性，评分接线在任务 10 验证；`test_relative_path_filter_does_not_inspect_parent_tmp_dir_names`；`test_java_file_filtering_is_unchanged`。断言生产文件 `contest.py`、`latest.py` 不因子串误排除。`test_method_and_nested_function_bare_lookup_skip_class`、`test_class_body_and_method_decorator_keep_definition_environment` 由纯事实 fixtures 测试 PythonScopes。
- [x] **Step 3: 验证 RED。** Run `pytest tests/unit/lang/test_source_paths.py tests/unit/lang/test_python_scopes.py tests/unit/evaluation/test_trace_search.py -v`，以及 `pytest -m slow tests/unit/lang/test_python_decorators.py -v -rs`。
- [x] **Step 4: 实现 adapter 与 postings。** decorator 语法提取放 Python 包，不导入 Java annotation 参数正则；复用 PythonScopes 在 Stage 1 判断导入别名与内建名遮蔽，自定义 decorator 不推断框架语义。为装饰器事实保留声明附着信息；不把 decorator/default-value 调用重复算进函数体 calls。使用新 frozen 值返回最终 ScanResult，不在生成 postings 后修改事实。
- [x] **Step 5: 验证 GREEN。** 重跑 Step 3，添加 ToyLanguage 无可选 accepts_path 的兼容测试。PythonLanguage 尚不注册为默认 builtin，等 pipeline 接线完成后再注册。

### Task 4: Python 模块索引、作用域与导入绑定解析

**Files:** Create `codesense/lang/python/bindings.py`、`tests/unit/lang/test_python_bindings.py`；依赖任务 1、2、3。

**Interfaces:**
- frozen `BindingResolution(symbol_ids: tuple[int, ...] = (), module_file_ids: tuple[int, ...] = (), status: str = "unresolved", provenance: str = "")`，status 仅 resolved/ambiguous/unresolved。
- `PythonBindings(context: RelationContext)` 构建 module、file、lexical scope、类成员和多值名称表。
- 文件内查找复用任务 3 的 PythonScopes，不另写一套 LEGB。方法和嵌套 function/lambda 的裸 `helper()` 跳过 class；`self.helper()` / `S.helper()` 才走成员解析。module-qualified 身份仅存在于此索引内部，不修改 Stage 1 的 lexical qualified_name/canonical_name。
- self/cls 推断必须有首个位置参数的 scanner 证据；*self、keyword-only self、**self 或未提供 parameter_kind 的参数不证明方法接收者。包导入保留“属性不存在”和“属性已存在但值未知”的区别，只有前者允许子模块回退；同一包的连续无别名导入保留已加载前缀，未知重绑定或条件加载不能提供证明。
- `resolve_use(file: str, use: UseFact) -> BindingResolution`；`resolve_import(file: str, binding: BindingFact) -> BindingResolution`；`resolve_base(file: str, use: UseFact) -> BindingResolution`。
- 模块名只相对于有依据的候选源码根生成：仓库根，以及路径上最外层常规包的父目录（该父目录无 `__init__.py`，记录 `package_boundary` 推断来源）。不把每个无 `__init__.py` 的目录或每个路径后缀都加入根集合。src/lib 不按名字硬编码；普通 `src/pkg/__init__.py`、`lib/pkg/__init__.py` 因包边界获得候选根。
- 判定包边界使用 context.files 的路径集合，空或 ERROR-only 的 `__init__.py` 同样算包标记。检查全部祖先的包标记，中间无 init 的 namespace 段不能使检查提前停止；`pkg/__init__.py` 与 `pkg/ns/sub/__init__.py` 共存时必须保留 pkg.ns.sub。已有包父链不可剥离：`lib/ansible/utils/json.py` 在 ansible 和 utils 有 `__init__.py` 时可产生 `ansible.utils.json` 及仓库根视角的 `lib.ansible.utils.json`，不能产生 `utils.json` 或 `json`。`__init__.py` 映射到所属包名。
- 根推断是静态候选假设，不等于发现运行时 sys.path。候选根之间保留 namespace 路径段，不逐层剥离无 init 的目录；仅有 namespace/bare-module 布局而无可确认根时保留 unresolved；多个候选解释导致不同目标时记 ambiguous，不根据出现的 import 名反推根。首版不解析动态安装配置，也不为补召回任意提升 namespace 子目录。
- 不建立 json/logging/types 等标准库名称黑名单：真正位于候选根的同名项目模块仍可能被导入；禁止的是错误剥离已有父包，不是禁止名称。

- [x] **Step 1: 写失败测试。** 用人工构造 IndexedSource/Declaration fixtures，避免此任务依赖真实 parser。
  - `test_absolute_relative_and_aliased_imports_resolve_project_targets`：`import pkg.mod as m`、`from .mod import run as execute` 指向准确文件/声明。
  - `test_init_and_src_layout_have_stable_module_identity`：pkg/__init__.py、src/pkg、lib/pkg 均能唯一定位；不同源根同名 module 返回 ambiguous。
  - `test_regular_package_boundary_does_not_alias_stdlib_imports`：深层 ansible.utils.json/logging/types 不匹配顶层 import；`test_real_top_level_json_module_can_resolve` 保证不靠黑名单；`test_empty_init_still_sets_package_boundary`；`test_namespace_segments_are_not_arbitrarily_promoted_to_roots`；`test_namespace_gap_does_not_strip_outer_regular_package` 保留 pkg.ns.sub。
  - `test_parameter_and_assignment_shadow_import_alias`：参数/局部赋值不回落到全局同名导入；global/nonlocal 只在可确认外层绑定时解析。
  - `test_bare_method_call_resolves_module_helper_not_sibling`：模块 helper 与 S.helper 同时存在，S.run 内 helper() 指向模块函数；无模块 helper 时 unresolved。self.helper()/S.helper() 可指向方法；嵌套函数同样跳过 class。
  - `test_repeated_definitions_are_ambiguous_without_location_evidence`：同 lexical name 的条件定义/getter/setter 不以最后一次覆盖。
  - `test_star_import_and_dynamic_receiver_do_not_guess_project_symbol`：返回 unresolved/ambiguous，目标 tuple 为空。
- [x] **Step 2: 验证 RED。** Run `pytest tests/unit/lang/test_python_bindings.py -v`。
- [x] **Step 3: 实现 PythonBindings。** 名称表构建成本 O(facts + 总路径深度)，使用点按 scope 链和字典查找，不为每个 use 扫全部符号。模块导入原始拼写和 canonical 身份分开保存；不运行 import，不依赖目标 sys.path。
- [x] **Step 4: 验证 GREEN。** 重跑 Step 2；同一输入产生稳定的排序 ID tuple 和诊断，不靠文件扫描偶然顺序选择候选。

### Task 5: Python 项目级图关系

**Files:** Create `codesense/lang/python/relations.py`、`tests/unit/lang/test_python_relations.py`；Modify `codesense/lang/python/__init__.py`；依赖任务 4。

**Interfaces:**
- `derive_python_graph(context: RelationContext) -> RelationBatch`；`PythonLanguage.derive_graph(context)` 直接委托。
- 输出 contains/calls/references/imports/extends/overrides；in_file 仍由 pipeline 生成。
- 每条解析成功且通过合法性校验的 calls/imports 同步物化一条相同 source/target/site/confidence/provenance 的 references，仅 kind 改变，与 Java 图语义一致。独立引用事实与派生引用重复时交给 build_relation_edges/最终合并去重，同强度沿用 provenance/site 稳定排序，不重复累计计数。unresolved/ambiguous 不制造引用边。
- imports 的 source 是文件，target 是被导入声明或模块文件；直接 import 同文件产生的 self edge 跳过并计 skipped，沿用通用边校验约束。
- 确定性 lexical/import/直接继承关系 confidence=1.0；self/cls 成员及首版方法覆盖沿用轻量 typed ceiling 0.9；歧义不发边。每种来源使用明确 `python_...` provenance，不表示运行时精确调用概率。

- [x] **Step 1: 写失败测试。** `test_contains_is_file_scoped_and_includes_nested_functions`；`test_calls_follow_alias_and_self_member_without_global_name_fallback`；`test_module_import_targets_file_and_from_import_targets_declaration`；`test_direct_inheritance_and_unambiguous_override`；`test_multiple_inheritance_dynamic_attributes_and_broken_use_are_skipped`。分别断言 source/target/kind/site、provenance、diagnostics 以及反例无多余边。新增 `test_calls_and_both_import_forms_materialize_references`，逐字段断言派生引用仅 kind 不同；`test_backward_references_finds_callers_and_importers` 包含 file→module_file；`test_explicit_and_derived_references_deduplicate` 覆盖去重后的最高 confidence 与稳定平局选择。
- [x] **Step 2: 验证 RED。** Run `pytest tests/unit/lang/test_python_relations.py -v`。
- [x] **Step 3: 实现 derive_python_graph。** 共享任务 4 的索引；调用与引用从 task 1 的 UseFact 生成，header 依赖与函数体调用分开归属。多重继承无法确认覆盖目标时不模拟完整 MRO；外部/JDK 类比对象不存在时仅记 unresolved。
- [x] **Step 4: 验证 GREEN。** 重跑 Step 2；再用 `build_relation_edges(batch.facts, symbol_ids)` 验证生成事实合法、无自边且 ID 存在。声明和文件 ID 均属于当前 context。

### Task 6: 通用 pipeline 的文件上下文和图 hook 接线

**Files:** Modify `codesense/indexing/pipeline.py`、`codesense/lang/__init__.py`；Create `tests/unit/indexing/test_scan_hooks.py`、`tests/integration/test_python_indexing.py`；依赖任务 5。

**Interfaces:**
- build_index 的既有签名保持；有 FileScanner 时调用 scan_file，否则 scan。内部 _IndexedFile 保留 ScanResult 及已分配 ID，不二次解析。
- 分配文件节点后构造 RelationContext.files；有 ProjectGraphDeriver 时仅运行 derive_graph，Stage 1 不构造 GraphBuilder、不执行 observe/observe_file；否则继续 GraphBuilder + derive_relations。in_file 总由通用 pipeline 生成。
- Stats 增加 recovered_files/complete_files，failed 表示不可扫描的文件；payload 增加 `scan_diagnostics`，按相对路径存可序列化诊断。
- 保留既有 GraphBuilder 统计口径：其 calls/imports 等仍只描述旧图路径；Python 图边进入 `Stats.relation_counts`，以最终去重且合法的 adapter 边按 kind 计数；`Stats.edges` 是所有路径合并去重后的总边数；解析失败/歧义进入 relation_unresolved/relation_ambiguous。摘要与验收展示分别标明旧图计数与 adapter 图计数，不用 `Stats.calls == 0` 推断 Python 无 calls，不把两套计数重复相加。
- stats.languages 按实际有已扫描文件的语言稳定排序；不再把已注册但本次没有文件的语言当作索引语言。
- 注册 PythonLanguage 和 JavaLanguage；grammar 仍在首次扫描时懒加载。

- [x] **Step 1: 写失败测试。** `test_legacy_adapter_requires_no_new_methods`；`test_scan_file_gets_relative_posix_path_once`；`test_adapter_graph_hook_excludes_generic_call_fallback`；`test_error_only_python_file_still_has_file_node_and_diagnostics`；`test_stats_languages_describe_scanned_files_not_registered_adapters`；`test_unavailable_parser_fails_build_instead_of_publishing_empty_index`。Spy adapter 断言 parse 次数=源码文件数，derive_graph 与旧图路径互斥，Python 路径 GraphBuilder 构造/observe 次数均为零；`test_adapter_edge_counts_use_deduplicated_relation_counts` 覆盖 calls/imports/派生 references 与混合 Java/Python 的独立统计。
- [x] **Step 2: 验证 RED。** Run `pytest tests/unit/indexing/test_scan_hooks.py tests/unit/lang/test_registry.py -v`；Run `pytest -m slow tests/integration/test_python_indexing.py -v -rs`。
- [x] **Step 3: 实现通用接线与统计。** 不增加语言名条件分支；保持声明 ID 先于文件 ID、文件顺序确定。对 ParserUnavailableError 单独重新抛出，不落入旧的逐文件宽泛异常吞掉路径；ERROR-only 由正常 ScanResult 表达并保留文件节点。
- [x] **Step 4: 验证 GREEN。** 重跑 Step 2，并执行 `pytest -m slow tests/integration/test_java_relations.py -v -rs`。Python 只需源码即可构建，Java 的旧 graph 路径和 ToyLanguage 均不变。

### Task 7: 共享匹配器中的语言作用域

**Files:** Modify `codesense/ql/store/base.py`、`codesense/ql/term_resolution.py`、`codesense/ql/satisfiers/base.py`、`codesense/indexing/expansion.py`；Create `tests/unit/indexing/test_scoped_expansion.py`；Modify `tests/unit/ql/test_term_resolution.py`、`tests/unit/ql/test_unit_eval.py`；依赖任务 1。

**Interfaces:**
- `Expansion` 追加 `target_language: str | None = None`，旧三参数构造保持。
- 新增 frozen `ResolvedPosting(posting: Posting, surface: Expansion)`，位于 ql/term_resolution.py。
- `TermResolver.resolved_postings(term: str) -> tuple[ResolvedPosting, ...]`；既有 surfaces/postings/symbol_ids 签名保持，但必须由同一语言过滤结果派生。
- surfaces 去重 key 包含 target 与 target_language；只有存在合格目标语言 posting 的派生 surface 才算接地。相同 target/符号/字段有多个有效路径时 exact 优先，其余最高 score、稳定 reason 作为 tie-break；不同 target 保留独立证据。
- `build_expansion_table(*, lexical=None, language=None, languages=())` 保留旧单语言调用；adapter 提供的 framework 规则按 adapter.name 附作用域。lexical/向量词汇 expansion 仍允许无作用域。
- collect_term_hits 消费 ResolvedPosting，不再自行走一条无语言过滤的 lookup 路径。ICF 仍使用现有全索引口径；本次不重标定权重。

- [x] **Step 1: 写失败测试。** 构造 Java/Python 都有 `@GetMapping` 的索引，Java meta 规则 `@RequestMapping -> @GetMapping` 只能命中 Java ID；断言 surfaces、postings、symbol_ids 和 AnnotationSatisfier.hits 一致。增加 `test_exact_shared_spelling_can_match_both_languages`，直接精确同名查询仍可返回双方。
- [x] **Step 2: 补去重失败测试。** `test_scoped_rules_with_same_target_do_not_overwrite_each_other`；`test_no_eligible_language_posting_means_ungrounded`；`test_exact_and_scoped_path_do_not_double_count_same_posting`；旧 Expansion 三参数和 Java 结果分数保持。
- [x] **Step 3: 验证 RED。** Run `pytest tests/unit/indexing/test_scoped_expansion.py tests/unit/ql/test_term_resolution.py tests/unit/ql/test_unit_eval.py -v`。
- [x] **Step 4: 实现上述接口。** resolver 缓存存活于一次 query；语言检查在通用 Element.language 上完成，不导入 Java/Python adapter。exact 命中不因框架规则被限制为单语言。
- [x] **Step 5: 验证 GREEN。** 重跑 Step 3，再跑 `pytest tests/contract/test_ql_isolation.py -v`。

### Task 8: 索引往返、恢复质量、实际语言与能力版本

**Files:** Modify `codesense/index.py`、`codesense/project.py`、`codesense/ql/frag.py`、`codesense/ql/context.py`、`codesense/ql/__init__.py`、`codesense/ql/script.py`、`codesense/search.py`、`codesense/indexing/pipeline.py`、`codesense/lang/__init__.py`、`codesense/lang/python/__init__.py`、`scripts/evaluation.py`；Modify `tests/unit/test_index.py`、`tests/unit/test_search.py`、`tests/unit/ql/test_script.py`、`tests/unit/test_evaluation_script.py`；Create `tests/unit/test_python_index_compatibility.py`；依赖任务 6、7。

**Interfaces:**
- Element 追加默认字段 `qualified_name=""`、`parse_status="complete"`、`definition_line=0`；Hit 追加 `container=""`、`qualified_name=""`、`language=""`、`parse_status="complete"`。保留旧位置参数顺序和 name 含义。
- `ql/script.py::ALLOWED_ATTRS` 同步追加只读 Element 字段 qualified_name/parse_status/definition_line/language，container 已有；不开放其它内部属性或任意方法调用。字段与脚本访问在同一任务交付，任务 9 的 codegen 可直接使用。
- symbol row 保存 qualified_name、parse_status、definition_line，现有 span 为展示范围；诊断保存在 payload.scan_diagnostics，不把 lang dataclass 引入 QL。
- 在 ql/frag.py 新增 frozen `ParseDiagnostic(file: str, code: str, span: tuple[int, int, int, int], message: str = "")`；EvalContext 追加 `parse_diagnostics: tuple[ParseDiagnostic, ...] = ()`、`languages: tuple[str, ...] = ()`。Index.to_context 负责由 payload 转换，QL 不导入 lang 的 ScanDiagnostic。
- IndexMeta 追加 `parser_versions: tuple[tuple[str, str], ...] = ()`。PythonLanguage 提供可选 `parser_version() -> str`，包含 adapter 能力版本和安装的 tree-sitter/grammar 包版本；只在构建/版本校验时读取依赖元信息。
- lang 包提供 `adapter_versions(names: Sequence[str]) -> tuple[tuple[str, str], ...]`，按已注册 adapter 的可选 parser_version() 收集并稳定排序；没有版本方法的旧 adapter 不凭空产生版本。Project.build 与任务 10 的缓存检查共用此函数。
- Index.load/save 将新元数据的 JSON list 规范化为 tuple，format_version 保持 3；旧 Java 字段缺失用默认值。
- `Index.to_context()` 按 meta.language 的逗号分隔实际语言加载全部可用 adapter expansions；缺某个 adapter 不妨碍其已有 lexical 数据读取。
- `_rank()` 透传身份/状态；`_why()` 对 recovered 追加可识别提示。仅当 ctx.parse_diagnostics 非空时，SearchResult.notes 在原有 notes 末尾追加一条全局诊断计数与返回文件状态摘要；无诊断时内容和顺序保持，既有 notes[0] 不移动。不逐条倾倒整库诊断，也不宣称恢复结果完整。
- 评测脚本实际使用手写 `_hit_dict`，不是 asdict：显式追加 container/qualified_name/language/parse_status 四项，身份字段 getattr 默认空串、parse_status 默认 complete，兼容旧 Hit、ClaudeHit、CodeGraphHit。覆盖最终 hits 和 primary["hits"] 两处调用及其中的 backfill，不只在内存 Hit 上验证；任务 10 对落盘 mapping 再评分。旧 JSON 缺四个元数据字段在评分侧按空串读取，不以空 container 猜方法归属，也不把未知解析状态当成已验证完整。

- [x] **Step 1: 写失败测试。** `test_legacy_v3_java_index_loads_with_default_quality`；`test_python_quality_identity_and_diagnostics_round_trip`；`test_mixed_index_preserves_scoped_java_framework_expansion_after_reload`；`test_recovered_hit_keeps_owner_and_reports_partial_parse`；`test_empty_search_still_reports_index_parse_diagnostics`；`test_optional_parser_version_does_not_load_grammar_on_import`。断言空结果也能通过 ctx 报告解析不完整，不能仅在有 Hit 时标记。增加 `test_parse_notes_append_without_changing_existing_first_note`（含无诊断反例）、`test_hit_dict_preserves_python_identity_and_quality`、`test_hit_dict_accepts_legacy_hit_without_new_fields`，检查实际 JSON round-trip 后四项完整；`test_script_where_reads_element_identity_and_parse_fields` 覆盖四个白名单属性，`__class__` 等内部属性仍拒绝。
- [x] **Step 2: 验证 RED。** Run `pytest tests/unit/test_python_index_compatibility.py tests/unit/test_index.py tests/unit/test_search.py tests/unit/ql/test_script.py tests/unit/test_evaluation_script.py -v`。
- [x] **Step 3: 实现往返与质量传播。** 保存的是语言中立 JSON 字段；恢复字段为 additive evidence/notes，不改原 lexical 分数；旧 Java 索引不因本次改动强制重建。
- [x] **Step 4: 验证 GREEN。** 重跑 Step 2，执行任务 6 的 Python/Java integration；通过真实 `_hit_dict` → JSON 保存/读取确认新增 Hit 元数据完整，不再以“dataclass 可以 asdict”代替调用链验证。

### Task 9: Python targets 与 imports/references 端点一致性

**Files:** Modify `codesense/ql/compile/spec.py`、`codesense/ql/compile/relation_endpoints.py`、`codesense/ql/compile/plan.py`、`codesense/ql/compile/emit.py`、`codesense/search.py`、`codesense/llm/schema.py`、`codesense/llm/compiler.py`、`codesense/llm/codegen.py`；Modify `tests/unit/ql/compile/test_relations.py`、`tests/unit/ql/compile/test_planner.py`、`tests/unit/ql/compile/test_emit.py`、`tests/unit/llm/test_schema.py`、`tests/unit/llm/test_compiler.py`、`tests/unit/llm/test_codegen_prompt.py`、`tests/unit/test_search.py`；Create `tests/integration/test_python_queries.py`；依赖任务 8。

**Interfaces:**
- KIND_ALIASES/TARGET_ALIASES 中 `function -> (function, method, constructor)`；`method -> (method, constructor)`；`variable -> (variable, field)`；schema 增加 variable，既有 enum 保留；同步 compiler.py PROMPT 的 target 清单与 codegen 提示，不只改 schema。
- `relation_endpoint_strata()` 为 imports 分别建立 file→declaration、file→file 两层；目标声明可映射自身和 owner file，映射回 logical candidate 时不重复计数。
- 软 references 保留 declaration→declaration、file→declaration，并增加 declaration→file、file→file 两层；目标文件通过现有 owner 映射关联 logical candidate。各层总体按声明/文件角色计算，物理边与重复 kind 不重复计数；relation_destinations、关系接地校验与 Boost 共用同一分层。只说明模块层引用成立，不把它描述为对模块内每个函数的精确引用。
- 新增 `resolve_result_endpoint(anchor: Frag, ctx: EvalContext, *, result_side: str, edge: Sequence[str]) -> Frag` 于 relation_endpoints.py，供 ResolveResultRelation 与编译脚本共用。imports 对源端按 owner file、目标端按声明及 owner file 做物理映射；返回真实一跳物理端点，由公共 target 再约束。
- imports 分支的精确方向：result_side="source" 时，物理目标为 `anchor | project(anchor, ctx, edge="in_file", kind="file")`，再沿 imports backward；result_side="target" 时，物理源为 `project(anchor, ctx, edge="in_file", kind="file", include_self=True)`，再沿 imports forward。直接文件 anchor 必须保留；不把目标模块展开为全部声明。
- helper 遍历 `dict.fromkeys(edge)`，按 kind 分别执行后用 Frag.__or__ 合并：仅 imports 分支可扩展 anchor 到 owner file；references/calls 等分支始终使用原始 anchor，不共享 imports 扩展后的节点。普通 anchor 与 boosted anchor 分别走同一规则。重复 kind 不重复执行；交换元组顺序不改变节点、分数与规范化证据集合，不要求 append-only 证据序列的展示顺序相同。
- ResolveResultRelation.apply 与 emitter 仅在 `"imports" in step.edge` 时走该 helper；其它结果关系保持原 `project(..., direction="backward"/"forward")`。emit.py 的 `_HEADER` / `_IMPORTED_NAMES` 同步导入并保留 helper 名，避免命名碰撞；不修改 references-only 既有断言来迁就新实现。原始 project() 保持一跳语义，不识别 Python 语言名。
- 任务 8 的只读属性白名单供 codegen where 表达式使用；软 references 的文件映射不扩散到硬 references-only 投影，后者继续从原 anchor 做原始一跳。
- `search.py::_FILE_OUTPUT_REQUEST` 的语言词由 java/source 扩展到 java/python/source，保留原句式边界；覆盖 `find python files ...`，避免把普通“函数处理 python files”误判为文件输出。
- `QueryUnderstanding.understand()`、`ScriptGenerator.generate()/repair()` 及 `_generation_prompt()` 追加 keyword-only `languages: Sequence[str] = ()`；`_understand_query()` 同样追加该默认参数。planned、ultra-codegen 和 codegen 从 ctx.languages 透传；旧直接调用不传时保持原 prompt 文本，传入时追加实际语言说明。
- Python annotation 表示 decorator，type hint 不是 annotation target；modifier 的完整逐 unit IR 仍不在本次。更新 stub/monkeypatch 的签名以接受并检查新 keyword，不重新调用模型模拟语言选择。

- [x] **Step 1: 写失败测试。** `test_function_target_keeps_python_function_and_java_callables`；`test_method_target_excludes_module_function`；`test_variable_target_keeps_python_globals_and_existing_fields`；`test_compiler_prompt_lists_variable_target`；Python file-output 正反例。生成 where 表达式使用任务 8 已放行的只读字段。
- [x] **Step 2: 写关系失败测试。** 用内存 fixture 覆盖 file→file module import 与 file→declaration symbol import，断言软 lift/Boost 和 result/source、result/target 均不漏边；`test_compiled_import_result_matches_plan_for_both_endpoint_kinds` 比较 Plan/脚本节点和证据，包含直接文件 anchor；Java imports 测试原样保留。新增 `test_soft_references_supports_module_file_targets`，断言 file→file、declaration→file 的 strata、总体/映射与 Boost 正确；`test_mixed_import_reference_edges_do_not_expand_reference_anchor` 确保 owner file 上额外 references 不被原声明 anchor 误带入；再测元组倒序、重复 kind、boosted anchor 和 helper 名碰撞。保留 `test_result_relation_emission_matches_plan` 的 references-only direction/source 断言。
- [x] **Step 3: 验证 RED。** Run `pytest tests/unit/ql/compile tests/unit/ql/test_script.py tests/unit/llm/test_schema.py tests/unit/llm/test_compiler.py tests/unit/llm/test_codegen_prompt.py tests/unit/test_search.py -v`。
- [x] **Step 4: 实现 aliases、共同端点函数、脚本 emitter 与语言提示。** 不复制第三套 imports 映射；stats 使用分层总体。新增提示上下文不改 route 的付费调用次数；用 stub 捕获 prompt 验证语言信息。
- [x] **Step 5: 验证 GREEN。** 重跑 Step 3，并执行 `pytest -m slow tests/integration/test_python_queries.py tests/integration/test_file_target_queries.py -v -rs`。模块函数、decorator、调用方、文件 target 均有确定性查询测试。

### Task 10: 限定名评分、统一测试文件规则和缓存能力检查

**Files:** Modify `evaluation/retrieval_metrics.py`、`scripts/evaluation.py`；Create `tests/unit/evaluation/test_python_retrieval_metrics.py`；Modify `tests/unit/test_evaluation_script.py`；依赖任务 8、9。

**Interfaces:**
- `_function_name(value, *, qualified: bool = False) -> str` 保留默认 Java 口径；Python 文件调用 qualified=True，只去签名不去 lexical owner。
- 新增 `_hit_callable_name(hit, *, file: str) -> str` 与 `_hit_class_name(hit, *, file: str) -> str`；Python 优先非空 qualified_name，其次已有的限定 name，再用 container+name，简单模块名原样保留，不补猜 owner；类命中同理保留 nested class 限定名，且保留 class kind 检查。Java 默认口径保持。
- `_location_metrics` 与 `_prefix_metrics` 共用上述 hit 身份提取，gold 的函数名归一化同样按文件保留 Python lexical owner。覆盖总指标、at_k、primary、trace 和 query_plus_trace_answer；不能只修 location 分支使整体指标与 cutoff 指标分叉。prefix 仍按原始 hit 位置单次累积，新增身份处理不反复扫描每个前缀。
- `_is_test_file()` 委托任务 3 的 is_test_source，Java 规则保持；Python `test_*.py`、`*_test.py`、`test.py`、`conftest.py` 被统一排除。
- saved mapping 的四个新增元数据缺失时默认空串，避免 KeyError。任务 8 的 `_hit_dict` 序列化契约在此以离线评分闭环验证，旧报告不补造缺失的 owner；CodeGraph/Claude 已提供的限定名不被再次截断。
- `_open_project(..., *, base_commit=None, required_languages: tuple[str, ...] = ())`；验证 meta 的实际语言及对应 parser_version，再决定复用。旧 Java 无 Python 要求时继续复用；缺 Python 能力的缓存重建。
- 在 `_select_records()` 之后、`for case_number, record in enumerate(records, 1)` 之前，按 `(repo, base_commit)` 对整个选中流的 `answer / trace_answer / candidate_answers` 文件扩展名预聚合 `required_languages_by_key`，稳定排序后传入首次 `_open_project`；缓存 key 与聚合 key 使用相同的 repo/commit 规范化。选中指应用 RUN_ONLY/START_FROM 等筛选后的候选流；QUERY_LIMIT 按实际非 skipped 记录计数，预聚合可覆盖更多候选，不得简单切前 N 条漏掉后续 Python 需求。同仓库不同 commit 分别聚合；不按当前第一条 record 决定能力。聚合线性扫描所选记录及其 gold locations，不按每次 open 重扫整批。

- [x] **Step 1: 写评分失败测试。** gold `A.run` + hit `B.run` 为 0；container=A/name=run 正确命中；模块 run 不冒充 A.run；outer.inner 与 nested class 保留限定名。`test_total_and_at_k_share_python_callable_and_class_identity` 覆盖正确命中位于 rank 2 的 cutoff 1/2 以及 primary/trace/augmented；`test_saved_report_round_trip_preserves_python_metrics` 覆盖 runtime Hit → 实际 `_hit_dict` → JSON → mapping，最终与 primary/backfill 的总指标和各 at_k 一致；旧报告字段缺失无异常、无虚构 owner；Java 同样例仍按原简单名评分。`test_python_test_file_classification_matches_index_and_mining` 对齐四种文件名，并保留评分显式纳入测试文件的选项。
- [x] **Step 2: 写缓存失败测试。** `test_python_request_rebuilds_legacy_empty_index`；`test_python_adapter_version_change_rebuilds_cache`；`test_unchanged_python_version_reuses_index`；`test_legacy_java_cache_is_not_invalidated_by_python_registration`。增加 `test_java_first_python_later_aggregates_languages_before_open`、`test_language_requirements_are_grouped_by_repo_and_commit`、`test_required_languages_include_trace_and_candidate_answers` 及筛选/QUERY_LIMIT/skipped 组合；断言该 key 第一次 open 已收到两种语言，无需中途覆盖索引。使用 fake Project，不加载模型或真实重建缓存。
- [x] **Step 3: 验证 RED。** Run `pytest tests/unit/evaluation/test_python_retrieval_metrics.py tests/unit/evaluation/test_retrieval_metrics.py tests/unit/test_evaluation_script.py -v`。
- [x] **Step 4: 实现上述接口。** Python 评分路径以文件后缀/声明语言判定，不更改 gold 内容来适配错误命中；保留其它 baseline 已提供的限定名。共享评分改变后同时跑 Claude/CodeGraph runner 的契约测试。
- [x] **Step 5: 验证 GREEN。** 重跑 Step 3，加 `pytest tests/unit/evaluation/test_claude_runner.py tests/unit/evaluation/test_codegraph_runner.py -v`；两者是当前已有测试文件，不创建镜像测试。

### Task 11: TaskFlow 离线覆盖验收、文档和全量检查

**Files:** Create `evaluation/python_adapter_validation.py`、`scripts/validate_python_adapter.py`、`tests/unit/evaluation/test_python_adapter_validation.py`；Modify `README.md`、`docs/current-search-pipeline.md`、`docs/ql-operator-reference.md`、`evaluation/README.md`、`CHANGELOG.md` 和本计划的验证记录；依赖任务 1–10。

**Interfaces:**
- frozen `AdapterValidationResult` 包含 checked snapshots/files/symbols、missing symbols、owner/span mismatches、parse diagnostics 及输入 identity。
- `validate_python_benchmark(benchmark: Path, projects_dir: Path) -> AdapterValidationResult`：只读取 benchmark 与已存在的 repo/base_commit 快照；不 clone、checkout、修复源码或调用 LLM。
- 脚本只定义顶部 BENCHMARK/PROJECTS_DIR/OUTPUT 参数并在 main 注入，与现有调试入口一致；OUTPUT 默认为独立验收路径，拒绝覆盖输入，不改 scripts/evaluation.py 的默认 benchmark。
- 报告记录 benchmark 内容哈希、repo/full base_commit、当前 CodeSense revision/dirty、parser identities 与失败原因；dirty 运行明确为开发验收，不冒充正式 benchmark。

- [x] **Step 1: 写失败测试。** 临时 Python repo + 人工 JSONL：准确 class/method/module function 通过；错 owner、缺 snapshot、错 HEAD、基线缺文件分别记录并使验收不通过；不把当前已有目录的名称当实际 HEAD。重复 repo/commit/file 只扫描一次；完整源码与现有 FunctionGrounder AST 结果交叉核对。
- [x] **Step 2: 验证 RED。** Run `pytest tests/unit/evaluation/test_python_adapter_validation.py -v`。
- [x] **Step 3: 实现 verifier 与薄入口。** evaluation 单向调用核心 Python scanner 与索引身份，禁止 codesense 导入 evaluation；以 file+lexical name+定义范围比较，缺失或生产文件分类冲突不自动从 gold 删除。
- [x] **Step 4: 验证 GREEN。** 重跑 Step 2。再针对 `outputs/taskflow_python/codesense-task-query.jsonl` 和 `evaluation/projects/taskflow` 已有快照执行离线核对，报告写入新临时目录。输入记录数实时读取，本次已观察到 16 条但不硬编码；不覆盖正式 JSONL/索引。
- [x] **Step 5: 更新面向使用者的文档。** 说明 Python/Java 支持范围、decorator 与 type hint 区别、recovered 结果、未支持动态语义及重建规则；CHANGELOG 将“已确认设计”推进为实际完成内容，不提前声称已实现。
- [x] **Step 6: 完整检查。** Run `ruff check .`、`ruff format --check .`、`pytest`、`pytest -m slow -rs --ignore=tests/integration/test_llm_judge.py`（排除付费真实 LLM 测试）。对缺 grammar/缺产物的 skip、端口或超时环境失败、先前 planned 已知问题分别说明；不得把环境失败改为宽泛 skip 让数字变绿。
- [x] **Step 7: 复核变更边界。** `git diff --check`、`git status --short`，确认未修改源码快照、密钥、既有正式输出或用户无关改动。只有完成设计列出的首版能力与验收后，才能把本计划状态标为已实施。

## 计划自检与验收记录

- 已核对设计第 3 节错误恢复 → 任务 1、2、6、8；第 4 节声明/decorator → 任务 2、3；第 5–6 节文件与关系 → 任务 1、4、5、6、9。
- 已核对第 7 节跨语言 satisfier → 任务 3、7、8、9；第 8 节查询/评分接线 → 任务 8、9、10；第 9 节验收 → 任务 11。
- Review Focus 各项均已落到对应任务的命名测试；每个任务包含 RED、实现、GREEN。
- 2026-11-30 按用户代码对照审查和补充方案修订设计与本计划，覆盖项见下表；已删除“saved report 自动 asdict”假设、Stage 2 补写 qualified_name 的歧义及独立派生 references provenance 的旧表述。
- 设计修订阶段只进行了文档检查；随后按用户授权在当前工作区实施，以下记录区分实现测试、离线覆盖与真实模型评测。
- 各任务按失败测试、实现和回归验证推进；部分实际测试合并执行，详细日志保留在本地实施 ledger。付费真实模型评测不在本次执行范围。

| 审查项 | 任务 | 关键验收 |
|---|---|---|
| `_hit_dict` 丢失字段 | 8、10 | 实际 JSON round-trip 后四项元数据与总指标/at_k 保持 |
| 首条记录决定缓存语言 | 10 | Java-first/Python-later、三类 gold 来源、按 repo/commit 聚合 |
| 任意路径后缀劫持导入 | 4 | 深层 json/logging/types 反例、真实顶层同名模块、空 init、namespace 限制 |
| class 可见性及 Stage 1/2 混淆 | 1–4、8 | 方法裸名跳过 class；定义处 decorator；Stage 1 canonical postings；lexical qualified_name 往返 |
| calls/imports 未派生 references | 5、6 | 同源元数据、反向调用/导入查询、去重后的 relation_counts |
| imports helper 改变既有脚本 | 9 | 仅含 imports 时切换 helper；references-only 旧断言保留 |
| 混合 edge 污染 anchor | 9 | 独立 kind 分支、两种方向、文件 anchor、boost、重复 kind 和规范化证据 |
| references 漏掉模块目标 | 9 | 四类物理端点、共享软校验/Boost；硬 references 保持一跳 |
| 总指标与 at_k 分叉 | 10 | callable/class 共用提取，primary/trace/augmented 与 cutoff 1/2 |
| prompt、只读属性、notes 与测试路径遗漏 | 3、8–10 | variable/Python file 请求、沙箱正反例、notes[0]、四类文件名和挖掘分类 |
| GraphBuilder 无效开销及依赖笔误 | 6、11 | adapter 图路径不构造/observe/build；Stats.edges 总数；禁止 codesense 导入 evaluation |

### 2026-11-30 首版实现验收

- 任务 1–11 已在当前 `dev` 工作区实施，保留原有未提交的 TaskFlow 改动，未 commit/push。
  核心提供 tree-sitter 扫描、作用域/导入/关系、诊断和身份往返；QL、prompt、报告、评分与缓存已接通。
- 实现时补充了兼容默认字段 `conditional/imported_module/parameter_kind/deletion/deferred`，
  表达条件绑定、实际导入模块、接收者参数槽、删除和求值时序；旧位置参数构造保持兼容。
  `PythonScopes` 接收局部 diagnostics，返回 found/missing/uncertain 与候选，不把未知值当成功绑定。
- Java 的历史 trace 分类与评分分类原本不同，保留各自行为；Python 的测试路径规则统一。
  新增文件目标 strata 后，软关系统计按角色过滤 degree，避免改变原有 Java lift。
- 完整独立复审发现并修复四类确定性误连：未知闭包局部值借用 owner 身份、推导式变量泄漏、
  class-suite global 写入遗留旧导出、多源码根中缺失导出被忽略。新增回归覆盖首个 iterable、
  eager/generator 时序与 walrus。报告用 exclusive create 发布，空 benchmark 不能通过验收。
  修复经过失败复现及回归验证；独立复审本身未在修复后再次执行。
- 定向验证包括：230 项索引/搜索/序列化测试、587 项 QL/LLM/search 测试、
  91 项评分/缓存/现有 baseline 契约，以及 5 项真实 Python 查询集成测试，均通过。
  这些是分阶段测试集，存在交集，不相加作为总覆盖数。
- 最终 `ruff check .`、`ruff format --check .`、`git diff --check` 通过。
  `pytest`：**1439 passed、2 failed、118 deselected**；两项失败在实施前基线已存在：
  `test_timeout_kills_child_and_keeps_partial_output`（CodeGraph 短超时下未捕获预期 stdout），
  `test_benchmark_viewer_keeps_independent_repository_relative_default`（现有脚本 TaskFlow 默认值与 viewer 默认值断言不一致）。
  未为本功能修改这些默认值或放宽断言。放开本地 loopback 后，原先 13 项端口权限失败消失。
- `pytest -m slow -rs --ignore=tests/integration/test_llm_judge.py`：**114 passed、1441 deselected**。
  有意排除付费真实 LLM judge；其余慢测试没有 skip。未执行真实模型检索效果评测。
- 重新读取现有 TaskFlow 输入及真实 HEAD：**11 个快照、62 个文件、53 个唯一 gold 符号、
  1950 个扫描声明**；missing/owner-span mismatch/failure 均为 0，保留 2 条解析诊断。
  报告写入本次运行的新临时目录，未覆盖正式 benchmark、索引或源码快照。
  CodeSense 工作区为 dirty，故这属于开发覆盖验收，不代表真实模型检索质量。

### 2026-12-01 提交前复核

- 按用户要求整理当前工作区为功能提交；原有 TaskFlow 手动输入、报告路径和 retry query
  参数单独提交，未重置运行参数。同步两项默认路径断言，并让临时 benchmark 的 viewer
  失败测试显式关闭手动筛选，避免继承真实运行的 query ID。
- `ruff check .`、`ruff format --check .`、`git diff --check` 通过。
  默认 `pytest` 为 **1441 passed、118 deselected**；
  `pytest -m slow -rs --ignore=tests/integration/test_llm_judge.py` 为
  **114 passed、1441 deselected**，没有 skip；未运行付费真实 LLM judge。
- 本轮 CodeGraph 超时回收测试通过，未修改其实现或超时断言；上一节的失败数字保留为
  2026-11-30 的历史验证记录，不作为当前测试结果。现有离线覆盖报告也仍按原运行的
  dirty 状态解释，不因随后提交代码就升级为正式模型检索证据。
