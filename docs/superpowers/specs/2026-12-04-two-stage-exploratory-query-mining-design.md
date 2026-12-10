# 两阶段隔离式模糊语义 Query 生成设计

日期：2026-12-04。状态：已获用户授权并完成代码实施；自动化验证与已知门禁失败见计划末尾。

> 本文承接 [2026-11-26 逐切片语义检索 Query 生成设计](2026-11-26-sequential-trace-query-mining-design.md)
> 与 [2026-11-27 轨迹事件证据缓存设计](2026-11-27-trace-event-evidence-cache-design.md)，
> 仅改造 `sequential` 模式下的 Query 生成与上下文总结解耦链路；搜索事件识别、复合命令抽取、
> 任务切分、答案监督与基线存在性清洗均保持不变。

---

## 1. 背景与问题证据

对当前 TaskFlow Python 数据源（`outputs/taskflow_python/trace-cases.jsonl`，共 47 条）
及已产出的 16 条 benchmark 样本（`outputs/taskflow_python/codesense-task-query.jsonl`）做定量与抽样核查，
发现现阶段生成的 Query 普遍偏“实现规格书问答题”或“搜索结果倒推”，未能体现工程师在任务前期
**尚不熟悉代码库结构时的模糊语义探索**目标：

| 实测指标 / 现象 | 实测数据 | 对应代码与根因 |
| --- | --- | --- |
| TaskFlow `issue_statement` 携带精确规格书 | **47 / 47**（100%）包含 `## Requirements` 与 `## Interface`，直接给出目标文件路径、私有函数/属性名和修改步骤；裁掉后剩余问题描述长度 **405–3818 字符（中位数 1217 字符），无一条 < 100 字符** | `evaluation/query_mining.py` 将完整 `issue_statement` 原样送入 `_sequential_query_prompt`，并允许自由引用其中全部细节。 |
| 写 Query 与总结搜索结果耦合在同一请求 | 16 条样本中存在直接点名搜索符号（如 Row 0: *"...specifically the `prepare_multipart` function?"*）及混入修复方案语态（如 Row 2: *"...and where should a new debug representation helper for Qt objects be added?"*；Row 7: *"...and how can they be replaced with public enumerations..."*） | `_sequential_query_prompt` 将 `CURRENT SEARCH AND LATER OBSERVATIONS`、`BETWEEN SEARCHES`、`FOLLOWUP` 与写 Query 放在同一次 LLM 调用中，仅靠软提示抑制后视泄漏。 |
| 后续任务缺少搜索前纯文本 `THOUGHT` | 16 条中 **5 条**（Row 1/4/6/10/15，均为 `task_index >= 1`）的 `before_search` 为 `(none)`，agent 直接发出 `bash`/`grep` | 说明不能简单删掉搜索事件来消除后视泄漏——否则 Query 生成器无从得知该任务究竟聚焦于 issue 的哪个子方面。 |
| 单条 Query 过长、多问串烧 | 16 条平均 **24.2 词**（最长 **36 词**），过半为 2–3 个 `and how / and where` 拼接的复合长句（如 Row 2/3/7/11/12/14） | Prompt 缺少前期模糊语义探索的正反例与长度/单焦点约束；`_exploratory_query_error` 仅拦截 `.py` 路径与极短 `find foo()`。 |
| 批量切换新模型时的工程风险 | `OpenAIQueryGenerator.generate` 遇到超时/429/5xx 直接吞异常返回 `None`，无重试；`scripts/mine_trace_queries.py` 默认覆盖原输出文件 | 切换到 `gemini-4-hydrogen`（经 `api.poixe.com`）跑全量时，偶发网络抖动会静默丢样本，且无法保留旧版对照。 |

**结论**：仅替换更强的生成模型（如 `gemini-4-hydrogen`）无法从根源解决“规格剧透”和“后视泄漏”；必须在信息可见性层面把“知情总结”与“盲写 Query”物理隔离。

---

## 2. 目标与非目标

### 目标

1. **物理隔离规格书与后视信息**：Query 生成阶段只能看到裁剪后的问题描述与搜索前合法上下文，物理上看不到 `## Requirements`、`## Interface`、本次搜索命令、工具输出与后续说明。
2. **保留多步调查的连贯性与焦点对齐**：通过 Stage 1 产出的去标识化 `goal_focus` 与时间截断后的 `prior_context`，确保 `task_index >= 1` 仍能准确对齐该任务对应的检索子意图。
3. **产出贴近真实前期探索的模糊语义 Query**：单焦点、简洁、只问“现有代码如何工作/在哪里处理”，不照抄内部符号/路径，不夹带“如何修改/在哪里新增”的修复设计语态。
4. **完整可观测与平滑对比**：在 `provenance` 与运行摘要中完整记录两阶段输入输出与重写轨迹，默认写新输出文件以便与旧版逐条对照，并为批量调用补齐瞬时故障重试。

### 非目标（本轮刻意不动）

- **不改搜索事件识别与证据缓存**：保持 `evaluation/trace_search.py` 与 `evaluation/trace_evidence.py` 现有逻辑不变。
- **不改任务切分策略**：保持 `evaluation/task_segmentation.py` 不变，确保同一批 trace 切出相同的任务与 gold 集合，便于控制变量评估 Query 质量提升。
- **不改答案监督与清洗**：保持 `evaluation/task_supervision.py`、`evaluation/function_grounding.py`、`evaluation/answer_cleaning.py` 不变。
- **不破坏落盘契约与旧模式**：`PreparedQuery.issue_statement` 仍保存原始完整 issue 文本；`retrospective` 与 `episode` 模式保持兼容。

---

## 3. 整体架构：两阶段信息隔离

将 `evaluation/query_mining.py::_generate_sequential` 中每个任务的单次 LLM 调用拆分为 **Stage 1（上下文总结与意图提炼）** 与 **Stage 2（盲写模糊语义 Query）** 两个严格解耦的阶段：

```mermaid
flowchart TD
    A["TraceCase + Segment + SupervisedTask"] --> B["Stage 1: 上下文总结 & 意图提炼<br/>(可见完整 Issue + 搜索命令/结果 + 后续)"]
    B --> C["actions / findings / open_questions<br/>校验 event_ids 后写入 history"]
    B --> D{"eligible 且 exploratory == true?"}
    D -- "否 (context_only 或非探索性)" --> E["仅保留摘要供后续任务使用，不产出 Query"]
    D -- "是" --> F["goal_focus 泄漏闸门<br/>检查文件路径与未公开内部符号"]
    F -- "命中泄漏" --> F1["最多 1 次脱敏重写<br/>仍命中则占位遮蔽"]
    F -- "干净" --> G["Stage 2: 盲写前期模糊语义 Query<br/>(仅见裁剪 Issue + prior + before + goal_focus)"]
    F1 --> G
    G --> H["程序化后置质检<br/>路径/符号泄漏/方案语态/多问串烧"]
    H -- "首次违规" --> H1["带违规原因反馈重写 (最多 1 次)"]
    H1 --> H2{"二次质检通过?"}
    H -- "通过" --> I["写出 PreparedQuery + 完整 provenance"]
    H2 -- "是" --> I
    H2 -- "否" --> J["按具体原因记入 skipped & task_diagnostics"]
```

### 信息可见性矩阵

| 上下文区块 | Stage 1（总结与意图提炼） | Stage 2（盲写 Query） | 说明 |
| --- | :---: | :---: | --- |
| 完整 `issue_statement`（含 `Requirements`/`Interface`） | 可见 | **不可见** | Stage 1 需要理解完整任务背景 |
| 裁剪后 `issue_problem`（剥离 `Requirements`/`Interface`） | — | **可见** | 保留 Problem/Summary/Steps/Expected vs Actual |
| `PRIOR INVESTIGATION ALREADY KNOWN`（`observed_at < cutoff`） | 可见 | **可见** | 合法的搜索前历史发现 |
| `INITIAL EXPLORATION`（仅 `task_index == 0`） | 可见 | **可见** | 搜索前初始探索背景 |
| `CURRENT TASK BEFORE FIRST SEARCH`（含 `cutoff` 轮纯文本 `THOUGHT`） | 可见 | **可见** | 搜索前发言；Stage 2 Prompt 忽略其中的改造计划语气 |
| `CURRENT SEARCH AND LATER OBSERVATIONS` | 可见 | **不可见** | 物理隔离 grep/命令与代码输出 |
| `BETWEEN SEARCHES` / `FOLLOWUP` | 可见 | **不可见** | 物理隔离搜索中及搜索后的结论 |
| `segment_summary` | 不可见 | **不可见** | 避免切分摘要中的符号/路径回流 |
| 去标识化 `goal_focus`（经泄漏闸门校验） | 产出 | **可见** | 唯一合法的跨阶段意图桥梁 |

### 三个关键防泄漏“暗门”及阻断方式

1. **暗门 A：`goal_focus` 成为二传手**
   Stage 1 能看到 `Requirements` 与搜索结果，若在 `goal_focus` 中顺手写出函数名或路径，会向 Stage 2 间接剧透。
   **阻断**：Stage 1 Prompt 硬性禁止标识符与路径 + 程序化 `goal_focus` 泄漏闸门（命中时触发最多 1 次脱敏重写，仍残留则用占位符遮蔽后才传入 Stage 2）。
2. **暗门 B：`findings` 混入未来修改方案，污染后续任务（`task_index >= 1`）**
   若 task 0 的 Stage 1 把 `Requirements` 中的改造要求写进 `findings`，会经 `PRIOR INVESTIGATION` 传入 task 1 的 Stage 2。
   **阻断**：Stage 1 Prompt 严格要求 `actions`/`findings` 只总结本任务 trace 事件中实际观察到的代码现状与动作，禁止抄录 `Requirements` 中的改造目标；代码层沿用既有 `parse_context` 的 `event_ids` 强制绑定校验。
3. **暗门 C：`task 0` 的开场 `THOUGHT` 夹带“改造计划”语气**
   实测 TaskFlow 的 `event 1` 常见类似 *"I'll inspect the URI multipart implementation ... then add the requested encoder-selection helper"* 的开场白。
   **阻断**：Stage 2 Prompt 显式指示忽略 `BEFORE FIRST SEARCH` 中“准备新增/重构什么”的修复计划部分，只抽取“当前要调查哪块现有机制”的线索；同时后置质检拦截修复方案语态的 Query。

---

## 4. 模块级详细设计

### 4.1 Issue 规格书剥离（`evaluation/query_mining.py`）

新增纯函数：

```python
_SPEC_SECTION_HEADER = re.compile(
    r"(?im)^##\s+(?:Requirements|Interface)\b"
)

def _issue_problem_only(issue_statement: str, *, min_chars: int = 80) -> tuple[str, bool]:
    """Strip SWE-bench Pro specification sections (Requirements/Interface) for query synthesis."""
```

- 在 `issue_statement` 中查找 `_SPEC_SECTION_HEADER` 首次出现位置并截断其后内容。
- **兜底保护**：若未匹配，或截断后 `strip()` 长度 `< min_chars`，返回 `(issue_statement, False)`，确保 Open-SWE 或极短 issue 不受影响；否则返回 `(stripped, True)`。
- 仅将 `stripped` 传入 Stage 2；`PreparedQuery.issue_statement` 与 Stage 1 保持原始 `issue_statement`。

### 4.2 `TraceContext` 搜索前文本边界微调（`evaluation/task_context.py`）

现状问题：`TraceContext.render`（第 153–156 行）按 `event.index < cutoff` 二分，导致当 `event.index == cutoff` 的 assistant 消息同时包含纯文本说明（或 `reasoning_content` / `think` 调用）与搜索工具调用时，纯文本部分也被划入 `during_and_after`，造成 `before_search` 为空。

调整规则：
- 对 `event.index == cutoff` 且 `event.role.lower() == "assistant"` 的事件：
  - 若其包含纯文本说明（`event.text.strip()`、对应 `raw_messages[cutoff].reasoning_content` 或 `think` 调用）**且**同时包含非 `think` 的工具调用：
    - 将**仅含文本与 `think`（不含其他 tool call）**的视图渲染到 `before_search[cutoff]`；
    - 将**仅含非 `think` 工具调用**的视图渲染到 `during_and_after[cutoff]`。
  - 若该事件不含任何搜索前说明文本，保持现状，完全放在 `during_and_after[cutoff]`。
- `select_context(history, cutoff, ...)` 仍严格执行 `entry.observed_at < cutoff`，不引入任何搜索后历史。
- 当 `cutoff` 出现在 `before_search` 中时，它代表搜索发出前的思维说明，可以合法作为 Stage 2 的 `query_basis_event_ids` 候选；工具调用与工具结果事件 ID 仍严格隔离在 `before_ids` 之外。

### 4.3 Stage 1：上下文总结与去标识化意图提炼

**执行范围**：按原始顺序遍历 `segments[:max(eligible) + 1]`（与现有剪枝逻辑一致）。所有任务均执行 Stage 1；`task_index not in eligible` 的任务只执行 Stage 1（维护 `history`），不进入 Stage 2。

**输出 JSON 契约**：

```json
{
  "task_index": 0,
  "exploratory": true,
  "goal_focus": "Understand how multipart form file attachments are currently encoded during HTTP request preparation.",
  "non_exploratory_reason": "",
  "actions": [
    {"text": "Searched for multipart request encoding logic in HTTP utilities.", "event_ids": [2, 3]}
  ],
  "findings": [
    {"text": "Multipart file payloads are currently base64-encoded by default.", "event_ids": [3]}
  ],
  "open_questions": []
}
```

**字段与校验规则**：
1. `actions`、`findings`、`open_questions`：完全沿用 `evaluation/task_context.py::parse_context` 校验，所有 `event_ids` 必须属于当前任务实际渲染的事件集合。即使 `exploratory` 为 `false` 或后续 Stage 2 失败，合法的 `actions/findings/open_questions` 仍合入 `history` 供后续任务使用。
2. `exploratory`（`bool`）：
   - `context_only` 任务允许省略或为 `false`。
   - 对 `eligible` 任务：若本次搜索纯粹是查单一定向符号声明、查 git log/提交历史、或纯验证修改结果，设为 `false` 并填写 `non_exploratory_reason`；系统记录 `skip_reason = "non_semantic_query"`，跳过 Stage 2。
3. `goal_focus`（`str`）：
   - 当 `eligible` 且 `exploratory == true` 时必填，要求 1–2 句纯功能/行为/职责描述。
   - Prompt 显式禁止在 `goal_focus` 中出现：文件路径、扩展名、函数/方法/类名、私有属性名、配置键名、shell 命令词、以及“新增/重构/替换”等修改方案。

### 4.4 禁止泄漏符号表与 `goal_focus` 闸门

对每个进入 Stage 2 的 `eligible` 任务，确定性构建 `forbidden_symbols: frozenset[str]`（复杂度线性于任务答案与搜索命令长度）：

1. **候选来源集合（仍须通过下方形态闸门）**：
   - 本任务 `supervised.answer` 中所有 `functions`（取简单名与完整限定名）与 `classes`；
   - 本任务 `supervised.answer` 中文件的非泛化 stem 候选（排除 `utils`、`helpers`、`__init__`、`base`、`main`、`models`、`common`、`config`、`core`、`types`、`bar`、`app` 等通用短词）；最终仅保留 `play_iterator`、`affiliate_server`、`update_work` 等具有内部标识符形态的名称；
   - 本任务搜索命令（`segment` 内搜索 `tool_call` 参数）中显式检索的代码标识符（满足 `snake_case`、前导下划线 `_foo`、或内部 `CamelCase` 如 `PrioritizedISBN`/`SolrUpdateState`/`PlayIterator`）。
2. **形态闸门与豁免（避免误杀正常领域术语）**：
   - 必须含 `.`（如 `MerakiModule.request`、`lower.parse`）、含 `_`（包括 `snake_case`、`_private`、`__dunder__`），或为多词 `CamelCase`，才进入禁止表；长度过滤保持不变。
   - 通用技术/协议/组件专有名词（如 `HTTP`/`JSON`/`URL`/`URI`/`Qt`/`QObject`/`QtWebEngine`/`ELF`/`Solr`/`HTML`/`XML`/`UTF`/`ASCII`/`SQL`/`YAML`/`MARC`/`ISBN`/`API`/`CLI`/`MIME` 等）；
   - 单个普通词（如 `request`、`parse`、`match`、`urls`、`Application`、`Submit`、`List`、`String`）不因来自 gold 或未在问题原样出现而被禁止。问题中出现 `requests`、`parsing`、`matching` 等词形变化也不影响这一规则。
   - 接受的取舍：裸模块名 `configtypes`、`eventfilter`、`modeman`、`textbase` 放行；`configtypes.py`、`urls.py`、`parse.py` 等文件名和路径继续由 `_LEAK_PATH` 独立拦截。
   - `problem_text` / `prior_text` 参数保留以兼容已有调用，禁止表不再以词是否出现于这些文本中作为判断依据。
3. **`goal_focus` 闸门执行流程**：
   - 检查 `goal_focus` 是否命中文件路径正则（`_EXPLORATORY_PATH` / `_SHELL_OR_PATH`）或 `forbidden_symbols`（按词边界大小写不敏感匹配，其中极短词长度 `< 4` 不参与子串匹配）；
   - **命中时**：触发最多 **1 次**轻量脱敏重写（仅传原 `goal_focus` 与命中的违规词列表，要求改写为纯行为概念，成本极低）；
   - **重写后若仍命中**：用确定性正则将残留的违规路径/符号替换为 `[the relevant component]`，保证 Stage 2 **在物理输入层面绝对不可见**这些泄露标识符，同时在 `provenance` 中记录 `goal_focus_sanitized: true`。

### 4.5 Stage 2：盲写前期模糊语义 Query

**触发条件**：仅当 `task_index in eligible` 且 Stage 1 返回 `exploratory == true` 且 `goal_focus` 非空时触发。

**输入结构**：
- `ISSUE PROBLEM STATEMENT`：`_issue_problem_only(case.issue_statement)` 的结果；
- `PRIOR INVESTIGATION ALREADY KNOWN`：`select_context(history, cutoff, max_prior_context_chars)` 的结果；
- `INITIAL EXPLORATION (query background only)`：仅 `task_index == 0` 提供；
- `CURRENT TASK BEFORE FIRST SEARCH`：搜索前说明（含 `cutoff` 轮分离出的纯文本）；
- `SEARCH FOCUS (behavior-level intent only)`：经 4.4 闸门放行/脱敏后的 `goal_focus`。

**Prompt 核心约束（版本 `trace-task-query-sequential-v3`）**：
1. **角色与视角**：假设你是刚接手该 issue、尚未熟悉代码库目录与符号命名的开发者，正在向**语义代码搜索引擎**提出一条前期探索查询，希望找到值得阅读的一组相关实现。
2. **四条硬准则**：
   - **单焦点、简洁**：只围绕一个核心行为、职责或交互提问，建议 **10–20 词**（硬上限 26 词）；禁止用 `and how ... and where ...` 拼装多个独立问题。
   - **只问现状，不问修改方案**：只问现有代码如何工作、在哪处理某机制；严禁问“应该在哪里新增辅助函数”、“如何替换/重构并保持兼容”等修复设计问题，即使 `BEFORE FIRST SEARCH` 里提到了修复计划也要忽略计划部分。
   - **模糊语义化表达**：使用业务行为、领域概念和组件职责表述；禁止出现具体文件路径、扩展名、shell 命令、函数/方法/类名、私有属性名（通用协议/领域术语如 `HTTP`/`multipart`/`Solr`/`ELF`/`Qt` 除外）。
   - **证据引用合规**：`query_basis_event_ids` 仅可引用 `PRIOR INVESTIGATION`、`INITIAL EXPLORATION` 或 `BEFORE FIRST SEARCH` 中出现的 event ID；仅依赖问题描述即可提出时填 `[]`。
3. **内置正反例 Few-shot（3 组）**：
   - **反例 1（照抄内部函数名）**：*"How does the URI module prepare multipart form data and encode file attachments, specifically the prepare_multipart function?"*
     **正例 1**：*"How are multipart form file attachments encoded when building HTTP requests in the URI module?"*
   - **反例 2（多问串烧 + 夹带修改方案）**：*"How are QObject instances currently formatted in debug log messages for focus changes, child events, and focused widgets, and where should a new debug representation helper for Qt objects be added?"*
     **正例 2**：*"Where are Qt objects formatted into debug log messages for focus and widget events?"*
   - **反例 3（问如何改造/兼容而非查现状）**：*"How are the legacy play iterator state constants currently used in the executor and strategy plugins, and how can they be replaced with public enumerations while preserving backward compatibility through deprecation warnings?"*
     **正例 3**：*"How are play iterator run and failure states represented and checked across the executor and strategy plugins?"*

**输出 JSON 契约**：

```json
{
  "task_index": 0,
  "status": "valid",
  "query": "How are multipart form file attachments encoded when building HTTP requests in the URI module?",
  "reason": "The issue reports that multipart uploads are always base64-encoded, so the developer needs to find where attachment encoding is performed.",
  "anchor_terms": ["multipart", "form data", "file attachment", "encoding", "URI module"],
  "semantic_constraints": ["encodes multipart file payloads when preparing HTTP requests"],
  "query_basis_event_ids": []
}
```

### 4.6 程序化后置质检与单次反馈重写

在 `evaluation/query_mining.py` 中扩展 `_exploratory_query_error(generated, *, forbidden_symbols=...)`：

| 检查项 | 判定条件 | 拒绝 / 重写原因码 |
| --- | --- | --- |
| 既有检查 | 缺 `semantic_constraints`、命中 shell/Java/Python 路径、命中纯 direct lookup | `missing_semantic_constraint` / `query_leaks_result` / `direct_lookup_query` |
| **新增 1：修复/设计方案语态** | 命中正则，如 `\bwhere\s+should\b.*\b(?:be\s+added|add|place|put|introduce)\b`、`\bhow\s+(?:can|should|to)\b.*\b(?:be\s+replaced|replace|refactor|extend|override|migrate|preserve\s+backward\s+compatibility)\b`、`\bto\s+(?:allow|support|enable)\s+(?:adding|passing|replacing)\b` | `design_or_fix_query` |
| **新增 2：未公开代码符号泄漏** | Query 命中 `forbidden_symbols` 中的标识符（词边界匹配） | `query_leaks_symbol` |
| **新增 3：冗长 / 多问串烧** | 词数 `> 26`，或同时包含多句问号，或命中 `,\s*and\s+(?:how|where|what)\b` | `compound_or_verbose_query` |

**单次反馈重写闭环**：
- 若 Stage 2 首次产出有效 JSON 但触发上述任一质检规则（或 `invalid_query_basis`）：
  - 构造一条简短的重写提示（只附带原 Stage 2 输出 + 具体违规原因与命中词/词数，不引入任何 Stage 1 信息），调用 Stage 2 重写 **最多 1 次**；
  - 若重写后通过全部校验，则接受该结果，并在 `provenance` 中记录 `query_rewritten: true` 与 `query_rewrite_reason`；
  - 若重写后仍未通过，则丢弃该任务并按最终原因码记入 `skipped` 与 `task_diagnostics`。

### 4.7 工程稳健性与脚本配置

1. **`OpenAIQueryGenerator` 退避重试（`evaluation/query_mining.py`）**：
   - 在 `__init__` 增加参数 `max_retries: int = 3`、`retry_backoff: float = 1.0`（遵循 `AGENTS.md` 参数经构造函数注入原则，单元测试可注入 `max_retries=0` 或 mock session）。
   - 对 `requests.RequestException`（含超时、连接重置）以及 HTTP 状态码 `{429, 500, 502, 503, 504}` 执行指数退避重试（`retry_backoff * 2**attempt`）；对 `400 / 401 / 403 / 404` 等确定性客户端错误立即失败不重试。
2. **入口脚本配置（`scripts/mine_trace_queries.py`）**：
   - 升级版本常量：
     - `CONTEXT_PROMPT_VERSION = "trace-task-context-v1"`
     - `SEQUENTIAL_QUERY_PROMPT_VERSION = "trace-task-query-sequential-v3"`
   - 更新 `TASKFLOW_OUTPUT = "outputs/taskflow_python/codesense-task-query-v3.jsonl"`，避免覆盖旧版 `codesense-task-query.jsonl`，便于直接做新旧 12-issue 横向对照。
   - 保留 `API_KEY_ENV = "CODESENSE_MINING_API_KEY"`（已实现），配合 `BASE_URL = "https://api.poixe.com/v1"`、`MODEL = "gemini-4-hydrogen"`。

---

## 5. 数据契约与向后兼容

- **`PreparedQuery` 顶层字段不变**：下游 `scripts/evaluation.py`、`evaluation/viewer/`、`evaluation/answer_cleaning.py` 零改动即可直接消费新产出的 JSONL。
- **`provenance` 新增审计字段**（均为向后兼容增量字段）：
  - `context_prompt_version`: `"trace-task-context-v1"`
  - `context_prompt`: Stage 1 完整输入（便于排查 `goal_focus` 提炼质量）
  - `goal_focus`: 传入 Stage 2 的最终抽象意图
  - `goal_focus_sanitized`: `bool`（是否触发过脱敏重写或遮蔽）
  - `issue_stripped_spec`: `bool`（是否裁剪了 `Requirements`/`Interface`）
  - `prompt`: Stage 2 最终输入（可肉眼审计是否存在任何泄漏）
  - `query_rewritten`: `bool`
  - `query_rewrite_reason`: `str | None`（触发首次重写的原因）
- **`MiningBatch` 与脚本摘要统计扩展**：
  - 保留原有 `sequential_calls`（总计 Stage 1 + Stage 2 + 重写，兼容既有测试与日志）；
  - 新增细粒度计数 `stage1_calls`、`stage2_calls`、`goal_focus_rewrite_calls`、`query_rewrite_calls`，写入 `model_calls` 摘要，方便监控新模型的实际调用开销与重写率。

---

## 6. 验证与验收计划

### 6.1 自动化单元测试

1. **`tests/unit/evaluation/test_task_context.py`**：
   - `cutoff` 事件同时含 assistant 纯文本/`think` 与工具调用时，文本进入 `before_search`、工具调用留在 `during_and_after`；
   - `cutoff` 事件仅含工具调用时，行为与旧版完全一致。
2. **`tests/unit/evaluation/test_query_mining.py`**：
   - `_issue_problem_only` 正确剥离 `## Requirements` / `## Interface`，并在剩余过短时安全回退；
   - 两阶段隔离验证：拦截送入 `generator.generate` 的每次 prompt，断言 Stage 2 的 prompt **不包含** `## Requirements`、`## Interface`、搜索命令字符串或工具输出内容；
   - `context_only` 任务与 `exploratory=false` 任务只调用 Stage 1，不调用 Stage 2，但 `actions/findings` 仍正确传递到后续任务的 `PRIOR INVESTIGATION`；
   - `goal_focus` 命中 gold 符号/路径时触发脱敏重写或占位遮蔽；
   - Stage 2 首次输出命中 `design_or_fix_query` / `query_leaks_symbol` / `compound_or_verbose_query` 时触发最多 1 次反馈重写，重写通过则保留，仍违规按具体原因跳过；
   - `OpenAIQueryGenerator` 对 429/5xx 重试后成功、对 400 不重试。
3. **`tests/unit/test_mine_trace_queries_script.py`**：
   - 适配两阶段调用桩，验证 `model_calls` 细分统计与 `provenance` 字段完整落盘。
4. 全量门禁：`ruff check .`、`ruff format --check .`、`pytest`。

### 6.2 人工与实跑对照验收（`gemini-4-hydrogen`）

在同一批 12 个 TaskFlow Python issue 上运行 `python scripts/mine_trace_queries.py` 生成 `codesense-task-query-v3.jsonl`，与旧版 `codesense-task-query.jsonl`（16 条）逐条对照以下指标：

| 验收维度 | 旧版现状（qwen3.7-plus, 单阶段） | 新版目标（gemini-4-hydrogen, 两阶段隔离） |
| --- | --- | --- |
| 平均词长 | 24.2 词（最长 36 词） | 12–20 词（无 > 26 词复合长句） |
| 内部符号 / 路径直接泄漏率 | 多条直接点名符号/具体实现蓝图 | **0%**（程序化闸门 + 人工抽检确认） |
| 夹带修改方案语态占比 | 多条含 `where should ... be added` / `how can ... be replaced` | **0%**（纯“现状行为/机制探索”） |
| 人工盲评“像前期模糊语义搜索”比例 | 偏规格书复述 | 绝大部分可直接作为真实开发前期语义搜索问题 |
| 有效产出条数（覆盖率） | 16 条（12 issues） | 与旧版基本持平（允许合理过滤纯定向非探索任务，但不因过严规则大面积丢样本） |


## 7. 实施补充（2026-12-04）

- cutoff 文本拆分尊重适配器顺序：Open-SWE 的同消息思考可拆入 before；TaskFlow 的前置文字
  已由适配器单独发出，因此调用事件的内联后置文字不会移到 before。原生工具以 `text` 回退
  作为参数时同样保留在 action 一侧。适配器与分片模块本身未修改。
- 共享路径闸门额外覆盖 JSON/YAML/TOML 等配置文件和可识别的仓库目录路径；
  `input/output`、`client/server` 等普通领域组合保留。
- 除列出的 provenance 外，还保存 `context_output`、`query_output`、`query_initial_output` 和
  `goal_focus_rewrite` 的输入/输出，方便复核脱敏与反馈重写。
- Stage 2 对短问题的规格回退再做边界裁剪；few-shot 使用虚构内部符号。
- 默认三次 HTTP 重试的物理请求数不纳入逻辑 `model_calls`；`query_and_context` 与其四个分项
  不应重复相加。
- 验证状态、既有 CodeGraph 门禁失败和未执行的真实模型验收见
  [计划的实施记录](../plans/2026-12-04-two-stage-exploratory-query-mining.md#2026-12-04-实施与验证记录)。
