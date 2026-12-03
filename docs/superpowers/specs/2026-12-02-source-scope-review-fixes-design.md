# 源码范围审核问题修复设计

日期：2026-12-02；最近修订：2026-12-03。状态：已批准并实施；验收结果见配套计划的实施记录。

前置设计：[源码发现与索引范围策略](2026-12-02-git-submodule-support-design.md)。本稿针对
审核确认的五项问题，不改变已有本地源码优先、默认黑名单可覆盖、可选子模块补全的策略。
不修改解析、关系/词项构建、检索算法、评分、评估下载器或 Index 格式，不增加 CLI 参数。
既有未提交实现保留；修复按配套计划在原工作区增量实施，不提交或推送。

## 方案选择

| 做法 | 判断 |
| --- | --- |
| 在现有“父目录也匹配就丢弃”逻辑上增加正向/反向例外 | 容易修好白名单后重新破坏 vendor 放行或子仓库排除，拒绝继续沿用该布尔近似。 |
| 复用现有 GitIgnoreSpec 的匹配语义，额外策略独立处理 | 推荐；无需新依赖，规则来源/作用域保留，默认黑名单、通路和 include 有明确边界。 |
| 改成依赖 git ls-files 枚举 | 与无 Git、未跟踪本地代码也应索引的要求冲突，不采用。 |

以下方案已由用户审核并授权实施。实施计划与验证记录见
[审核问题修复计划](../plans/2026-12-02-source-scope-review-fixes.md)。

第二轮审核的处理：接受目录 include 的范围缺口、Git 所属异常回传、状态契约、路径坐标和
综合目录决策的补充。审核所称“GitIgnoreSpec 总是后匹配者胜出”不准确：0.12.1 还区分文件与
目录匹配；子 info/exclude 的 core.py 不会被父 !vendor/ 放行，但 private/ 会。不能用前一个
示例证明全部正确。下文明确跨仓库边界，并取消对内部正则目录标记的依赖。

## 一、下载地址与初始化前置检查

Ref.url 只保存成功解析的地址；相对地址无法解析时设为空，同时保存一条有明确原因的
metadata_insufficient。不能保留 ../dep.git 让后续把它当成可用地址，也不再追加第二条
泛化的“mapping/URL/pin unavailable”覆盖原因。
网络 URL 还须有合法主机与端口结构；https:// 等不完整地址同样属于元信息不足，不进入
传输或名额分支。模块选择、深度限制和最终缺口筛选统一使用综合目录决策：所有活跃语言
都拒绝的目录不下载、不占名额，也不报告选中源码缺失。

处理顺序：

```mermaid
flowchart TD
    A[模块路径在所选范围] --> B{已有本地内容?}
    B -->|是| C[扫描现有内容 不初始化]
    B -->|否| L{是否 local 模式?}
    L -->|是| M[missing_local 不校验传输]
    L -->|否| D{pin 和解析地址可用?}
    D -->|否| E[metadata_insufficient 不占补全名额]
    D -->|是| F{最终传输地址允许?}
    F -->|否| G[preparation_blocked / transport_denied]
    F -->|是| H[核对预算 加锁并重查目录]
    H -->|其他进程已填充| C
    H -->|仍缺失且可安全初始化| I[执行初始化 计入模块名额]
    I --> J[成功扫描 或保存具体 Git 失败]
```

同一模块的重试不重复扣模块数量。锁内发现已由其他进程填充时不扣初始化名额。
max_modules 的语义是本轮实际执行初始化的不同模块数，地址/版本不完整的记录不占名额。
_initialize 返回内部 InitializationOutcome(started, result, error)：result 为 GitResult 或 None，
error 为 Exception 或 None。锁失败、锁内发现已填充、前置校验失败均 started=False；经过
校验并实际进入初始化调用才置 True，重试不重复计算。异常也保留 started，调用方先按其
更新计数再处理结果，不让超时或异常路径丢失真实尝试。此类型不进入持久 payload。

GitClient.validate_submodule_transport(url: str) -> None 为无副作用校验，不允许的传输抛出
TransportDeniedError(ValueError)。prepare 在预算判断前调用，initialize_submodule 在 Git
写操作前复验，避免把“禁止尝试”当成“尝试失败”。不增加传输协议或 CLI 开关。

模块级元信息诊断先收集为事实，待范围与本地内容判定后再输出最终诊断，避免先回调
is_gap=False、再修改持久报告为 True。相同根因只输出一条，补齐 expected_commit 和最终
is_gap；回调与报告保持一致。metadata_insufficient、blocked_local_state 与 fetch_failed
不能互相覆盖成泛化 materialization_denied。

诊断与状态固定为以下契约；不为组合情况扩展一套新状态机：

| 本地与模式事实 | ModuleResult.status | 主要 SourceDiagnostic.code / is_gap |
| --- | --- | --- |
| 范围排除或 submodules=ignore | excluded | 不报告缺失；非法路径声明另报 invalid_submodule_path。 |
| fetch，缺源码，URL/pin 不足 | metadata_insufficient | metadata_insufficient / True，合并缺失字段与解析根因。 |
| fetch，缺源码，传输不允许 | preparation_blocked | transport_denied / True，不占名额。 |
| local，缺源码 | missing_local | missing_local / True，元信息不足附在同一诊断说明中，不另发竞争性主诊断。 |
| 本地已有内容，URL/pin 不足 | indexed_local | metadata_insufficient / False；仍扫描本地内容，不验证传输。 |
| 本地 Git 损坏 | blocked_local_state | blocked_local_state，is_gap 依第三节的内容事实；可附元信息说明。 |
| 实际 Git 初始化失败 | fetch_failed | network_unreachable 或 fetch_failed / True；保留脱敏 stderr、returncode。 |
| 限额／时间／锁等待耗尽 | preparation_limit 或 preparation_blocked | preparation_limit 或 prepare_timeout / True；未开始初始化则不占模块数。 |

超时发生在真实初始化期间时 status=fetch_failed、code=prepare_timeout、计入名额；发生在
初始化之前时 status=preparation_blocked、code=prepare_timeout、不计名额。不同独立事实
可以分别说明，但同一元信息根因不重复输出，所有最终诊断在回调和 report 中完全一致。

验收示例：a 相对地址无 remote、b HTTPS 地址完整，max_modules=1。a 不调用初始化，
b 仍可获得名额；a 只有元信息根因，没有 transport/materialization 的派生误诊。

## 二、规则匹配与通路分开判断

### Git 忽略层

删除 `rule.matches(current) and not rule.matches(parent)` 这一过滤条件。父目录和当前文件
都匹配某个模式，不代表当前文件的匹配无效，也不能简单恢复所有正向规则。

使用当前依赖 pathspec 0.12.1 的 GitIgnoreSpec：

- 每条规则保留 rule_id、repository、priority、base、原始模式及来源行序。repository 是
  经验证的所属 worktree，不是规则所在目录；没有 Git 的目录使用选中源码根作为规则域。
- 同一仓库内 global(0) < info(10) < gitignore(20)，同类规则由浅至深、同文件按行序。
  不再把所有仓库按 priority 混排。一个仓库内的原生匹配结果由 GitIgnoreSpec 给出。
- 用内部 ScopedPattern 包装原 GitWildMatchPattern，按原 base 转换候选路径坐标；其 match_file
  返回原 matcher 的结果。以 GitIgnoreSpec 的公开 Pattern 构造接口组合，不重写模式文本，
  不调用其私有 _match_file。
  候选相对规则 base 为 . 时返回 None，防止 * 等模式匹配规则根自身；其后代照常匹配。
- 完整 match_file 结果交给 GitIgnoreSpec，目录继承与文件匹配优先级不自行重写。
  check_file 的 include/index 用来取得胜出规则；include=None 代表该规则域没有裁决。
- 内部 RuleMatchEvidence 只记录 rule_id、repository、candidate_path、is_dir、ignored。
  candidate_path 是本次实际检查的目录或文件，不推导正则 matched_anchor。目录 include
  按下文记录实际解除的规则，不再依赖“文件自身／目录继承”这一额外分类。

跨仓库边界采用本轮的明确设计选择：先求外层规则域，再求更深的已验证仓库规则域；内层
若有明确匹配，则由内层结果裁决；若无匹配则继承外层结果。此前已被拒绝且没有合法通路
的父目录不能借此穿透。子模块身份本身不解除默认黑名单，也不触发全树扫描。

这意味着：父 !vendor/ 不覆盖子 info/exclude 的 core.py 或 private/；子 .gitignore 中的
!core.py、!private/ 可以在自身规则域内撤销对应 info/exclude。**父仓库精确写出的
!vendor/dep/core.py 也不能覆盖子仓库本地明确排除**；需要覆盖时用用户 CLI include。
这个精确文件边界是本轮推荐选择，不声称是 Git 跨子模块递归的原生语义，也不声称此前
已经单独确认。普通子目录的 .gitignore 仍属于同一仓库，并非每个 base 都创建新规则域。

规则域登记通过 SourceScope.register_repository(worktree: Path) -> None 完成，只接受
经 read_git_context 验证的仓库；add_ignore/add_rule_source 增加可选 repository: Path，
未指定时归属最长已登记祖先，否则归属源码根。规则 base 保留原始锚点，允许初始源码根
位于祖先 worktree 内。新增规则域、规则、逻辑排除均统一使决策与 matcher 缓存失效。

不读取 pathspec regex、ps_d、私有 _match_file，不重写正则或模式文本。vendor/** 在
0.12.1 中可能没有目录标记分组，这不影响公开 matcher 的结果。由于不再依赖内部字段，
保留 pathspec>=0.12.1,<1；最低版本行为、公开接口及特殊模式用对照测试保护，不修改依赖。

### 默认黑名单、通路与 CLI include

这些是 CodeSense 自己的范围策略，不塞进 GitIgnoreSpec 冒充原生 Git 规则：

1. 硬边界、输出产物、submodule_ignore、用户 exclude 先执行；不允许通路或 include 绕过。
2. 父目录不可遍历则拒绝后代。父目录是 traverse-only 时，只允许沿授权目标的前缀继续，
   其他兄弟不能因为 !*.py 等通用叶规则而落入索引。
3. Git 显式忽略父目录且未撤销时，Git 后代反向规则不穿透；只有默认黑名单拦父目录时，
   路径导向的后代反向规则可生成通路。通路授权记录规则/目标，不只存一个 traverse=True。
   CLI 临时解除父目录的 Git 阻挡，不使其他 Git 反向规则重新获得额外通路授权。
4. 进入实际授权目标后解除对应的默认祖先阻挡；后代新命中的 .venv/build/tests 等默认规则
   继续执行。!*.py 与 !**/*.py 不创建全局通路。
5. 目录 CLI include 解除目标和通路上**实际生效的**软约束。对 Git 正向规则，查询当前
   目录的有效结果：若被阻挡，记录胜出 rule_id，临时屏蔽后重新裁决，直到允许或无匹配；
   不能只解除最后一条而遗留此前被遮盖的阻挡。已被反向规则撤销的匹配不记录。
   记录 ReopenedRule(rule_id, include_target)，仅在该 include 目标子树内屏蔽这些规则的
   所有匹配，包括 * 或 vendor/** 对子文件的新匹配；通路上的放行只覆盖目标前缀，不能
   放开兄弟。屏蔽范围不能扩散到该 include 之外。
   目标及通路已有默认阻挡也解除，但目标以下新命中的默认目录/语言规则继续执行。
   后代 .gitignore 或此前不阻挡目标目录的独立文件规则继续执行，不按来源文件整体删除。
6. 最后按支持语言/adapter 资格分发文件；文件进入清单后沿用现有解析与构图。

例子：*、vendor/*、vendor/** 各自阻挡 vendor/infogami/ 时，目录 include 都能纳入
core.py；infogami/.gitignore 新增 secrets.py 仍排除该文件。对于 * + !*/ + !*.py，目录
原本允许，不能记录 * 为被 CLI 解除的约束，因此 Java 文件仍被排除。对本来允许的 vendor/
执行目录 include，也不会自动删除只匹配其子文件的 vendor/*；如要放行 infogami，明确
include vendor/infogami/。普通文件 include 只放行目标及必要通路，不扩大为整个目录。

内部缓存 DirectoryState(decision, corridor_targets, reopened_rules)，外部仍返回现有
SourceDecision。不建立新的持久状态机。新增规则重新计算实际阻挡，保持加载顺序无关。
若解除某条正向规则后，其他反向规则成为有效结果，其行为仍由 GitIgnoreSpec 裁决。

复杂度：模式仅在规则变化时编译；普通路径求值为 O(R)，R 为适用规则数，按目录/语言缓存。
解除阻挡最多迭代 R 次，朴素最坏 O(R²)，仅在实际 CLI 授权目录进行并缓存，不能对每个
文件重新执行。跨仓库按已登记祖先层次查询，不为每个文件运行 Git 或枚举全部仓库。

屏蔽规则后的 spec 视图按 (repository, suppressed) 缓存，随规则或规则域变更统一清除；
每个视图同时保留其索引到稳定 rule_id 的映射。缓存复用已编译 Pattern，避免为每个候选
重复过滤规则和构造 spec；不能把过滤后的 index 当作原始规则列表下标。
批量加入规则只标记规则域为 dirty，首次构建视图时排序一次，避免每加入一行就重排全域。

traverse-only 不读取其内部 .gitignore，也不通过任何元信息辅助入口间接加载该文件。

## 三、先验证 Git 所属，再读取规则；缺口以内容事实判断

read_git_context 增加内部可选 expected_worktree：

- 用户指定的初始源码根：允许它属于上级 worktree，保留仓库子目录索引和祖先规则支持。
- 遍历发现的嵌套 Git 根、声明子模块：要求 worktree 等于该目录的规范化路径。
- 先仅探测 show-toplevel；不匹配就抛出 GitContextMismatchError，不能继续读取
  info/global/祖先 .gitignore，更不能注入 scope。不能读完所有 ignore_sources 后才检查。
- 无 git 命令仍返回 None，正常索引本地文件。缓存包含查找角色/expected_worktree，防止
  根入口允许祖先的结果被嵌套入口误用；被拒绝上下文不缓存成可复用 GitContext。
- discovery 的默认元信息引导和 prepare 注入的回调使用同一约束，不能只修子模块循环。

明确接口为 read_git_context(root, *, client, timeout, expected_worktree: Path | None = None)
-> GitContext | None。GitContextMismatchError(ValueError) 保存 path、expected、actual；无效
上下文不登记规则域。discovery 独立调用生成 git_context_mismatch，保留普通源码扫描，
并按本地内容事实设置 is_gap。prepare 使用以下收集/认领流程，不在元信息回调里提前输出：

1. context_for 将所属异常按规范化路径与角色暂存到 mismatches，不立即 emit；失败事实可
   去重，但不能缓存成有效 GitContext。初次扫描可能先于嵌套模块声明的读取，这是正常顺序。
2. 每次 read_submodules 返回时即登记 known_refs，再决定是否按深度/预算入队。模块处理
   认领对应事实，生成一次 blocked_local_state，说明中保留 mismatch，并标记已输出。
3. 返回正常报告前统一收尾，包括预算耗尽后的收尾：剩余事实若已知为选中模块，则仍按
   模块身份生成最终诊断；未取得模块身份的路径生成 git_context_mismatch，不能断言它
   不是子模块。两类均按本地内容确定 is_gap，读取失败另报 read_failed，不当作空目录。
4. 最终诊断经同一 emit 同时进入 progress 和 report，不撤回或改写已发事件；同一所属
   根因不重复输出。这里只暂存需要后续身份分类的事实，不延迟所有无关进度事件。

metadata 回调沿用 Callable[[Path], object]：path==初始 root 允许祖先，其余路径要求自身
worktree。prepare 缓存键是 (规范化 path, expected_worktree)，明确区分两种角色。
expected 模式下，存在 .git 标记但 show-toplevel 未返回有效根时，同样抛所属异常，actual=None；
这与没有 git 可执行程序不同，后者保持正常 None 降级。无标记的普通无 Git 目录不报所属异常。

blocked_local_state 的诊断与现有文件扫描独立：

| 本地事实 | is_gap | 行为 |
| --- | --- | --- |
| 选中模块只剩 .git 残留，完全没有其他内容 | True | 源码明确缺失且补全被非空目录挡住；不覆盖残留。 |
| 有现有本地内容，仅 Git 元数据损坏 | 不因该原因单独置 True | 已有内容照常按范围索引，说明身份/版本无法核验。 |
| 现有选中源码读取失败 | True，由读取失败诊断给出 | 与 Git 元数据错误区分。 |
| 无 Git 的普通源码目录 | 不因此生成 gap | 直接索引。 |

“有本地内容”不是宣称与 pin 完全一致。这里仅避免把版本信息异常误判成源码缺失；不支持
语言、被排除内容也不因 Git 异常变成下载缺口。使用模块根的有界目录检查识别 only-.git，
不通过“支持语言文件数等于零”推断缺失，不为此第二次全树遍历。

## 四、受控更新策略排除，独立于物理硬边界

禁止 prepare 直接修改 scope.excluded。改为内部批量接口：

`SourceScope.exclude_subtrees(paths: Sequence[str], *, reason: str, origin: str) -> tuple[SourceDiagnostic, ...]`

- paths 是项目相对逻辑路径；统一分隔/规范化，拒绝空、项目根、绝对路径及 .. 越界。
- 在 Git 声明转 Ref 时也验证一次：子模块必须是父仓库的合法后代；合法模块若等于用户
  指定的索引根，只作为根的身份信息，不作为可忽略/补全的嵌套模块。
- 若符号链接指向边界外，拒绝其作为补全或排除目标。策略排除按已验证逻辑子树匹配；
  不因忽略一个别名，把另一个独立逻辑路径下的正常源码也自动排除。
- 输出产物仍使用规范化真实路径的硬排除，元数据别名和越界硬边界不变。不能混淆两种语义。
- 有效记录一次批量生效，统一清空决策/通路缓存；无效项返回 invalid_submodule_path，
  不修改其他有效范围，更不能把源码根加入排除集。
- submodules=ignore 使用 reason=submodule_ignore，不再记作 hard_boundary；它仍优先于 include。
- 私有保存排除集合；外部只读，新增/更新均须经过上述入口。

异常 path=. 在所有模式均得到元信息诊断，不进入可补全/可忽略 Ref；main.py 始终保留。
先查范围、后新增排除、再查同一路径必须得到更新后的结果。

路径校验顺序固定：先在父仓库坐标验证原始 local_path 非空、非 .、非绝对/越界且是合法
后代，再验证真实路径及符号链接边界，最后转换到用户源码根坐标。父 /repo 声明 path=.
永远非法；声明 vendor/dep 且用户根为 /repo/vendor/dep 时，相对结果 . 是合法根身份，
不生成待补全/待排除 Ref。源码根之外的合法兄弟模块不纳入本次清单，也不报告缺失。
gitlink 循环和仅 .gitmodules 声明的循环共用上述校验，非法声明优先报告 invalid_submodule_path，
不追加缺 pin 的 metadata_insufficient。空、未初始化模块作为用户根时允许从父仓库识别根
身份；已初始化模块作为用户根时使用自身 worktree，其内部合法嵌套模块仍按既定策略处理。

## 五、目录综合决策同时返回实际原因

新增 `SourceScope.traversal_decision(path: str) -> SourceDecision`，should_descend 仅返回该结果
的 traverse，discovery 记录同一个结果的 reason，不再另取 project.reason。

- 项目层拒绝：返回真实 hard_boundary / submodule_ignore / exclude / ignore / 默认原因。
- 项目允许，任意活跃语言允许遍历：继续；各语言文件资格仍分别判断。
- 项目允许，但所有活跃语言拒绝：reason=language_filter，origin 列出活跃拒绝语言，pattern
  记录实际规则摘要。计为 directory:language_filter，不能出现 directory:selected。

| 项目决策 | 语言综合结果 | 返回 included / traverse |
| --- | --- | --- |
| 不可遍历 | 任意 | False / False，保留项目原因。 |
| 仅通路 False / True | 至少一个允许遍历 | False / True，保留项目通路原因。 |
| 纳入 True / True | 至少一个允许遍历 | True / True，文件再按各语言判断。 |
| 项目可遍历 | 全部拒绝 | False / False，language_filter。 |

只有返回 included=True 的目录才读取内部 .gitignore 或引导嵌套 Git 规则。空 specs 在
SourceScope 构造、discover_sources、prepare_sources 入口均以 ValueError 明确拒绝，必须
先于 Git、扫描与补全副作用；build_index 继续保留现有无 adapter 的错误契约。

计数仍是实际剪枝目录数，不估算其内部未访问文件数；综合原因聚合不额外扩大文件范围，
文件最终资格仍由各语言决策确定，不改变评分。

## 验收矩阵

| 场景 | 必须得到的结果 |
| --- | --- |
| a 相对 URL 无 remote，b 完整地址，名额 1 | a 无初始化/无扣额，b 可执行；原因为单一 metadata_insufficient。 |
| `*`、`!*/`、`!*.py` | app.py 纳入，Main.java 排除，与 git check-ignore 对照一致。 |
| vendor/* + !vendor/infogami/ | 模块源码纳入，兄弟目录排除；与上一项同时成立。 |
| 父 !vendor/ + 子 info/exclude(core.py) | core.py 排除；子 .gitignore !core.py 可重新纳入。 |
| 父 !vendor/ + 子 info/exclude(private/) | private/core.py 排除；子 !private/ 可在本规则域撤销。 |
| 父精确 !vendor/dep/core.py + 子 info/exclude(core.py) | 子排除保留；CLI 文件 include 才能覆盖，前提是通路有效。 |
| vendor 定向通路 + !*.py | 邻居 .py 不得落入；通用叶模式不打开默认黑名单。 |
| 目录 include | 后代 tests/.venv/build 继续过滤；显式 include 对应后代才放行。 |
| include infogami/，阻挡为 * / vendor/* / vendor/** | 三种情况下 core.py 都纳入；后代 secrets.py 新规则保留。 |
| include infogami/，Git 白名单为 * + !*/ + !*.py | core.py 纳入，Core.java 排除；不误删未阻挡目录的 *。 |
| include 的目标目录有多条叠加阻挡 | 逐一解除实际阻挡；兄弟目录、独立后代规则不变。 |
| selected 的空 .git 回退父仓库 | 在读取祖先规则前拒绝；禁止读取通路 vendor/.gitignore，不受枚举顺序影响。 |
| 仅坏 .git / 坏 .git 加真实内容 | 前者有 gap；后者现有内容照常索引，不仅因元数据异常声称缺源码。 |
| 无 Git 命令 / 用户选仓库子目录 | 前者正常扫描；后者仍继承合法祖先规则及原锚点。 |
| discovery 独立遇到 Git 所属异常 | git_context_mismatch；无污染规则，已有内容保留；无 Git 不产生此诊断。 |
| 先缓存允许，再排除子树 | 后续查询立即拒绝，缓存不保留旧值。 |
| path=. / 绝对 / 越界 / 输出同根/祖先 | 异常模块不改变源码范围；既有输出边界回归保持。 |
| submodules=ignore | 未扫描已知模块，原因 submodule_ignore；其他本地文件保留。 |
| 仅 Java 的 example/ | 正确排除，directory:language_filter；混合语言允许 Python 分支。 |
| 项目通路 + 部分语言允许 / specs 为空 | 前者仍为 False/True 且不读内部规则；后者无副作用地抛 ValueError。 |
| 传输禁止 / local 缺失 / 本地内容缺 URL | 分别为 transport_denied / missing_local / 非 gap 的 metadata_insufficient。 |
| 锁内已被填充 / 初始化期间超时 | 前者不占名额且重新扫描；后者占一次名额，回调和 report 一致。 |

继续运行已有源码、Project/CLI、独立进程锁、真实语言解析回归；完整门禁仍为 ruff check、
ruff format --check、pytest。此前出现过 CodeGraph 0.3 秒超时；实施时重新核实并单列实际
失败，不把历史结果当成当前结果，不改评估来使门禁变绿。
规则匹配用本地 git check-ignore 与 pathspec 黑盒对照，不依赖真实网络或模型。

## 改动边界与迁移

预计涉及 source/{scope,git,prepare,discovery,models}.py、新增内部 matcher.py 及对应测试；
Project/CLI 继续消费原 payload/notes，不改变其业务逻辑。新 matcher 只处理已编译匹配及
规则域，scope 负责默认黑名单、通路、include 和逻辑排除；避免把两类算法继续堆进 scope。
pyproject.toml 保留现有依赖约束。不改 Index FORMAT_VERSION。范围策略实现版本提升为 source-scope:2，
旧索引仍可读，但需要重建对应索引才能得到修正后的范围；不自动下载或重建旧索引。

本稿所述修复已按配套计划实施；旧计划是前一轮实现的历史记录，不重跑整套初始建设。
README/CHANGELOG 已一次性记录最终行为与重建要求，未提交或推送。

2026-12-02 版本完成过独立 builder check；2026-12-03 实施后做了一次独立全功能代码审阅，
发现的通路、地址、语言范围、超时分类与规则加载性能问题均补回归测试后修复。没有用文档
检查代替实现验证；最终门禁结果记录在配套计划中。
