# Trace 搜索输入路径回退与 Class 级答案设计

> 状态：已审核；仅设计，尚未实现
>
> 日期：2026-10-15
>
> 范围：Open-SWE Java trace benchmark 的候选文件抽取、严格类接地与评测；不改变 CodeSense 搜索算法。

## 1. 背景与目标

当前 `parse_episode_candidates()` 只从搜索工具输出提取 Java 文件路径。例如 `grep -n "class Dfp" .../Dfp.java` 返回 `105:public class Dfp ...` 时，输出没有路径，尽管输入指定了 `Dfp.java`，该文件也无法成为搜索候选。后续 `view_range: [100, 115]` 能被识别为精确读取，Java AST 也能识别第 105 行的 `class Dfp`，但目前答案只有 `file` 和 `functions`，没有类级字段。

本设计完成两件事：

1. 对**所有已识别的搜索工具调用**，在输出缺少文件路径时，从同一调用的输入参数回退取得唯一、具体的生产 Java 文件路径；不为 `grep` 或任何单一命令写专用规则。
2. 为每个文件答案增加 `classes`；类名只有经过“搜索候选 → 精确读取类声明 → 后续独立使用 → base-commit AST 验证”才成为 class gold。

成功标准是上述 `Dfp.java` 可以成为文件候选；但单独一次 `view` 不能使 `Dfp` 自动成为 class gold。旧 JSONL 和已有文件、函数指标保持可读、可比。

## 2. 通用文件路径回退

路径提取以**一次已绑定搜索调用及其工具结果**为单位，保持现有 search episode 识别与 tool-call/result 绑定规则：

1. 首先解析工具输出中的生产 `.java` 文件路径。只要结果里存在可用文件路径，就以输出为准，不再用输入路径增补或覆盖结果。
2. 若输出没有可用文件路径，但至少有一条非空、非状态提示、非错误提示的命中行，则从该调用的结构化参数（例如 `path`、`file_path`）或命令参数中寻找具体 `.java` 文件。结构化字段和 shell 参数共用一个路径规范化、去重与唯一性判断，不按 `grep`、`rg` 等命令名分支。不得执行 trace 中的命令。
3. 回退仅在去重后**恰好有一个**具体、生产 Java 文件路径时生效。零个或多个文件、只有目录、通配符、测试文件、空输出、明确的无匹配或工具错误，均不凭输入制造候选。不能可靠区分“搜索模式字符串”与文件实参时，也不猜测。
4. 回退候选复用现有 workspace 路径规范化规则；若输出给出行号或声明文本，保留这些结果证据。后续文件使用门禁不变：补出的路径只是候选，不立即成为 gold。

例如输出 `105:public class Dfp ...`、输入指向唯一的 `.../Dfp.java`，得到 `Dfp.java` 候选；若输入同时指向 `A.java` 和 `B.java` 而输出不标文件，则不补路径。输入是 `src/main/java/` 或 `*.java` 时也不推断某个文件。

## 3. 答案结构与类接地

`CodeLocation` 保持按文件组织，增加默认空元组 `classes`。新记录序列化为：

```json
{"file":"hipparchus-core/src/main/java/org/hipparchus/dfp/Dfp.java",
 "classes":["Dfp"],"functions":[]}
```

旧代码构造 `CodeLocation(file, functions)` 仍可使用；旧 JSONL 缺失 `classes` 时按空列表解释。`answer`、`candidate_answers`、`trace_answer` 均采用同一结构，但不会从旧记录或最终回答推测缺失的类名。同一文件的类和函数各自去重。待确认类候选仅存在于接地过程，不在 JSONL 中另设字段；文件可先成为 gold，而 `classes` 仍为空。

AST 只把 Java 声明类型为 `class` 的声明纳入本阶段的类级接地；接口、枚举、record 和 annotation 暂不算 `classes`。精确读取范围必须覆盖**类声明行**才建立待确认类，不能因为读取类内部某个方法而利用类的完整 span 自动命中外层类。首版类身份为同一文件中的类名；如同文件中存在无法区分的同名嵌套类，跳过该类级答案，不猜测。

类 gold 沿用现有严格函数证据门禁：该文件必须来自当前任务选中的搜索 producer；精确读取和更晚的独立确认事件都必须属于同一任务，并且按原始 trace 顺序发生；确认事件须明确使用对应类或其文件；类声明必须存在于目标 `base_commit`。完整 trace 中较新的同文件搜索 producer 仍会取代旧 producer，不能把使用证据回填。任务级 gold 不使用最终 `finish` 回答或其他任务的事件确认类。若缺少仓库或 AST，退化为文件级答案，不伪造类级 gold。

## 4. 清洗、展示和评测

`answer_cleaning` 在现有 `file_exist`、`function_exist` 旁增加 `class_exist`，按固定的 base-commit Java AST 检查类是否真实存在；缺失于该版本的类不进入可评分 class gold，但原始答案和存在性标记保留供审计。

评测新增独立的 `gold_classes`、`matched_classes`、`class_recall`、`class_precision` 和 `class_f1`。匹配键为文件路径加类名，检索 hit 必须是 class 类型；不会用同名方法 hit 冒充类命中。没有可评分 class gold 时，class precision/recall/F1 为 `null`，不改变文件和函数分母。按 route 的汇总、trace-answer 辅助覆盖率和实时 viewer 对新字段做增量展示；旧记录缺少 `classes` 时继续按原口径运行。`candidate_answers` 不进入主 gold。

query viewer 在文件位置旁显示已确认的 `classes` 与 `functions`，不展示内部待确认类候选。评测脚本仍对每个任务、每个 route 只调用一次 `Project.search`；本设计不改变耗时口径。

## 5. 失败处理与验收

应以确定性测试覆盖：

- 输出含路径时优先输出；输出无路径但不同搜索工具的输入含唯一 Java 文件时回退成功；无路径、多个文件、目录、通配符、测试文件、空结果和错误结果均不制造候选。
- `Dfp.java` 的 `105:public class Dfp ...` 与唯一输入路径可形成文件候选；`view_range: [100, 115]` 只建立待确认 `Dfp`，更晚独立使用后才生成 class gold。
- 读取类内方法而未覆盖类声明行、跨任务确认、片段外确认、被更新 producer 覆盖、目标版本缺少类时，不生成可评分 class gold。
- 新记录的 `classes` 序列化、清洗、viewer 与 class 指标正确；旧 JSONL 缺字段时文件/函数评分不变。

提交前在 `codesearch` 环境执行 `ruff check .`、`ruff format --check .` 和 `pytest`。实施时保留当前 `dev` 中已有的未提交改动；实现与测试不提交模型、密钥或输出 JSONL。

## 6. 非目标

不改变 LLM 分片和 query prompt，不把单次读取当成类 gold，不把类名塞进 `functions`，不改造为通用的 `type/name` 答案体系，不支持把任意目录或多个输入文件猜成单个命中文件，也不执行 trace 工具命令。
