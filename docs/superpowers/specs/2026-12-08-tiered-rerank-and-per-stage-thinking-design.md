# 分层保留 Snippet Rerank 与分阶段 `enable_thinking` 控制设计

> 日期：2026-12-08（Rev.2，已采纳首轮设计审核意见）  
> 状态：2026-12-09 已实现核心代码与单测；待执行拆分消融实验  
> 关联文档：[扩展候选池与可选 Snippet Rerank 设计](2026-12-08-candidate-expansion-and-snippet-rerank-design.md)、[PATH 与受限 BODY 索引字段设计](2026-12-08-path-and-body-index-fields-design.md)、[Claude 源码范围对称性设计](2026-12-08-claude-source-scope-symmetry-design.md)、[统一 Token 消耗统计设计](2026-12-08-unified-token-usage-accounting-design.md)

---

## 1. 背景与 12-08 实证诊断

### 1.1 `no_rerank` vs 首版 `rerank` vs Claude（`__prod` 同口径，TaskFlow Python 16 题）

在 2026-12-08 完成三项前置改造（Claude `__prod` 源码范围对称、v4 `PATH/BODY` 索引、候选池扩展 + 首版 Snippet Rerank）后，同模型 `qwen3.7-plus`、同源码范围（排除测试文件）的实测对照如下：

| 配置 / 路由 | 完成 | File P | File@20 | File F1 | Fn@20 | Fn F1 | Cls@20 | File MRR | Fn MRR | Cls MRR | 均值轮次 | 有效 Token | Reasoning 占比 | 均耗时 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`no_rerank / lexical`** | 16/16 | 24.6% | 89.1% | 36.5% | 61.5% | 13.2% | 53.6% | 77.8% | 39.4% | 50.0% | 0.0 | 0 | — | 0.2s |
| **`no_rerank / planned`** | 16/16 | 25.8% | 89.6% | 36.8% | 56.8% | 12.6% | 41.1% | 76.0% | 37.9% | 29.0% | 1.1 | 10,747 | 70.2% | 55.4s |
| **`no_rerank / codegen`** | 16/16 | 25.0% | **91.7%** | 36.9% | 58.0% | 12.2% | 41.1% | 74.7% | 43.9% | 34.6% | **1.0** | **4,587** | **90.1%** | 43.2s |
| **`no_rerank / ultra-codegen`** | 16/16 | 26.6% | 88.0% | 38.8% | 57.4% | 12.6% | 53.6% | 74.3% | 43.1% | 29.5% | 2.0 | 18,358 | 82.6% | 97.2s |
| **`rerank(v1) / codegen`** | 16/16 | **55.0%** | 84.9% | **62.7%** | 64.3% | **22.5%** | 51.8% | 92.2% | 64.2% | 46.2% | 2.0 | 12,832 | 83.6% | 79.7s |
| **`rerank(v1) / ultra-codegen`** | 16/16 | 54.2% | 81.8% | 58.9% | 60.1% | 20.6% | 56.2% | **100.0%** | **66.2%** | 44.2% | 3.0 | 27,746 | 82.0% | 143.5s |
| **`Claude-1208-t20`** | 11/16 | 39.6% | 90.9% | 52.8% | 63.6% | 16.0% | 91.7% | 95.5% | 55.8% | 45.9% | 12.3 | 65,344 | — | 73.2s |
| **`Claude-1208-t50`** | 16/16 | 37.1% | **93.8%** | 51.0% | 59.4% | 13.0% | 81.2% | 93.8% | 48.5% | 48.4% | 14.2 | 68,624 | — | 77.0s |
| **`Claude-1208-t100`** | 16/16 | 44.0% | 92.2% | 55.1% | **65.8%** | 20.9% | 81.2% | 91.9% | 51.7% | 39.2% | 15.8 | 73,182 | — | 81.1s |

> 注：有效 Token 按 `codesense/llm/usage.py::effective_token_count` 口径统计（`uncached + 1.25 * cache_create + 0.1 * cache_read + 1.0 * output`）；`Claude-t20` 有 5/16 题触发 `error_max_turns` 未完成，表中质量指标为已完成的 11 题均值。

### 1.2 两个核心痛点的严谨归因

1. **痛点 A：首版 Rerank 存在确认的同运行文件删漏（`-3.13pp`）**
   - **归因边界说明**：上表中 `no_rerank` 与 `rerank(v1)` 是两次独立在线运行，两条生成路线的 16 条脚本与重排前 Top-20 本身存在生成波动，因此**跨运行差值（如 `91.7%` vs `84.9%`）不能全部归因于 Rerank**。
   - **同一次运行内的严格配对对比（`pre_rerank → final`）** 证实了 Rerank 确实造成了 Gold 文件删漏：

| 路线（同次运行 `rerank(v1)`） | `pre_rerank` File@20 | `final` File@20 | Rerank 净变化 |
| :--- | :---: | :---: | :---: |
| `codegen` | `88.02%` | `84.90%` | **`-3.13pp`** |
| `ultra-codegen` | `84.90%` | `81.77%` | **`-3.13pp`** |

   - **行为诱因**：
     1. 首版 Prompt 强调“You may drop clearly unrelated peripheral noise rather than padding up to `{limit}`”，引导模型过度精简（平均从 `pool_limit` 条候选里只保留 `11.6–11.9` 条 / `3.3` 个文件，对比 Claude 平均保留 `15.6–16.8` 条 / `5.8` 个文件）；
     2. 切片器 `codesense/source/snippets.py` 最多只提供前 `18` 行 / `600` 字符（源码缺失时仅回退到 `signature + doc`），长函数或类方法的关键实现可能位于截断线之后；首版 Prompt 未明确“片段证据不足不得判定为无关”，容易导致长函数/协同文件被误删；
     3. 实测同时表明，单纯提高数量底线不足以覆盖全部删漏：`codegen` 的 Case 8、14 已返回 `11`、`14` 条，`ultra-codegen` 的两个删漏 case 也已返回 `10` 条，仅靠 `min_keep=10` 不会在这些题上触发——解决多文件删漏的核心必须依赖 **Prompt 分层保留 + 截断保守规则**，并通过文件级留删审计验证效果。

2. **痛点 B：默认开启深度思考，各阶段 `reasoning_tokens` 占总输出的 70%–90%**
   - 拆解 12-08 报告各阶段的均值 Token 构成：

| 阶段 | 所属模块 | 均值输入 Token | 均值输出 Token | 其中 `reasoning_tokens` | Reasoning 占比 |
| :--- | :--- | :---: | :---: | :---: | :---: |
| `understanding` | `codesense/llm/compiler.py` | 7,149 | 2,943–3,012 | 2,058–2,118 | **69.9%–70.3%** |
| `brief` | `codesense/llm/brief.py` | 7,296 | 2,893–3,512 | 2,149–2,719 | **74.3%–77.4%** |
| `codegen` | `codesense/llm/codegen.py` | 1,964–5,875 | 2,342–3,002 | 2,085–2,720 | **89.0%–90.6%** |
| `rerank` | `codesense/llm/rerank.py` | 4,861–6,043 | 2,247–2,483 | 1,748–1,962 | **77.8%–80.1%** |

   - **结论边界**：极高的 `reasoning_tokens` 占比说明延迟与输出 Token 上存在显著优化空间（目前 1–3 次调用耗时达 `43.2s–143.5s`）；但**关闭深度思考后各阶段的真实质量影响与实际加速比属于待验证假设**，需通过分阶段独立开关做消融验证，不能预设“质量无损”。

### 1.3 明确非目标（Non-Goals）

- **暂不修改 `FieldWeights`（`path`/`body` 权重）或放宽 `Main-File Cluster` 阈值来特判单题（如 Case 13 `elf.py`）**：在仅有 16 题单一 Python 数据集的情况下，针对单个 hard case 添加启发式绕过规则或调高 `body` 权重存在明显过拟合风险，可能伤害 Java/大型仓库的 `MRR` 与精度；相关权重调整留待跨语言大样本集上做系统消融。
- **不改变 Rerank 的 strict JSON Schema**：仍沿用 `{"selected": [{"id", "relevance", "reason"}]}`，避免引入额外格式解析风险。
- **不改变 `lexical` 路由豁免契约**：`route == "lexical"` 保持零 LLM、跳过扩展与重排。

---

## 2. 设计一：5 个 LLM 模块独立的 `enable_thinking` 控制

### 2.1 目标与语义约定

- 为 5 个 LLM 调用模块（`brief.py`、`codegen.py`、`compiler.py`、`judge.py`、`rerank.py`）提供**各自独立**的 `enable_thinking` 开关，支持单模块精细消融。
- 严格遵守 `AGENTS.md` 参数流规范：**命令行 / 评估脚本顶部参数 → `LlmConfig` / 构造函数注入**，不进配置文件、不在底层写死模型厂商默认行为。
- **三态配置值（`bool | None`）**：
  - `None`（默认）：**不向请求 JSON 注入 `enable_thinking` 字段**，沿用服务端默认行为，确保对 OpenAI 官方、vLLM 及其他非 DashScope 兼容网关 100% 无副作用；
  - `False`：在请求 JSON 中注入 `"enable_thinking": False`，显式关闭深度思考；
  - `True`：在请求 JSON 中注入 `"enable_thinking": True`，显式开启深度思考。
- **构造器覆盖与继承的四态区分**：
  - 在 `codesense/llm/config.py` 中定义模块级哨兵 `INHERIT_THINKING = object()`，用于区分“未传入（继承 config）”与“显式传入 `None`（强制恢复服务端默认、不发字段）”：
    - 构造器默认 `enable_thinking = INHERIT_THINKING` → **继承 `config.<stage>_enable_thinking`**；
    - 构造器显式传入 `enable_thinking=None` → **强制覆盖为 `None`（不发该字段，即使 config 设为 `True`/`False`）**；
    - 构造器显式传入 `enable_thinking=True/False` → **强制覆盖为开启 / 关闭**；
    - 传入任何其他类型（如 `"false"`、`1`、`0`）→ **立即抛出 `ValueError`**。

### 2.2 `LlmConfig` 扩展与统一校验（`codesense/llm/config.py`）

在 `codesense/llm/config.py` 中定义公共校验函数、哨兵对象以及 5 个显式字段：

```python
ThinkingStage = Literal["brief", "codegen", "compiler", "judge", "rerank"]

#: Sentinel for per-client constructors: inherit the stage setting from LlmConfig.
INHERIT_THINKING: Final[object] = object()


def validate_enable_thinking(
    value: object,
    *,
    name: str = "enable_thinking",
    allow_inherit: bool = False,
) -> bool | None | object:
    """Validate enable_thinking values (bool, None, or optional INHERIT_THINKING)."""
    if allow_inherit and value is INHERIT_THINKING:
        return value
    if value is None or isinstance(value, bool):
        return value
    raise ValueError(f"{name} must be a bool or None, got {type(value).__name__}")


@dataclass(frozen=True, slots=True)
class LlmConfig:
    api_key: str
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    timeout: float = 60.0
    brief_enable_thinking: bool | None = None
    codegen_enable_thinking: bool | None = None
    compiler_enable_thinking: bool | None = None
    judge_enable_thinking: bool | None = None
    rerank_enable_thinking: bool | None = None

    def __post_init__(self) -> None:
        if not self.api_key:
            ...
        for stage in ("brief", "codegen", "compiler", "judge", "rerank"):
            field = f"{stage}_enable_thinking"
            validate_enable_thinking(getattr(self, field), name=field)

    def enable_thinking_for(self, stage: ThinkingStage) -> bool | None:
        """返回指定 LLM 阶段生效的 enable_thinking 三态值（None 表示不发送该字段）。"""
        return getattr(self, f"{stage}_enable_thinking")

    def thinking_payload(
        self,
        stage: ThinkingStage,
        override: object = INHERIT_THINKING,
    ) -> dict[str, bool]:
        """构造可选的请求体扩展字段；同时校验 override，值为 None 时返回空字典。"""
        validate_enable_thinking(override, name="enable_thinking", allow_inherit=True)
        value = self.enable_thinking_for(stage) if override is INHERIT_THINKING else override
        return {} if value is None else {"enable_thinking": value}
```

- **三处统一校验**：`LlmConfig.__post_init__`、各客户端 `__init__`（调用 `validate_enable_thinking(..., allow_inherit=True)`）、以及 `thinking_payload()` 内均做校验，确保无论是经 `LlmConfig` 还是直接实例化客户端传入 `"false"` 等非法值，都在构造期或调用期被立刻拦截。
- `__repr__` 仍绝不打印 `api_key`。

### 2.3 5 个模块的独立接入

每个 LLM 客户端类的 `__init__` 均新增关键字参数 `enable_thinking: object = INHERIT_THINKING`，在 `__init__` 中立即调用 `validate_enable_thinking(enable_thinking, allow_inherit=True)` 并保存为 `self._enable_thinking`：

| 模块文件 | 类名 | 阶段键 | 注入方式（在 `json={...}` 中展开） |
| :--- | :--- | :---: | :--- |
| `codesense/llm/brief.py` | `RetrievalBriefExtractor` | `"brief"` | `**self._config.thinking_payload("brief", self._enable_thinking)` |
| `codesense/llm/codegen.py` | `ScriptGenerator` | `"codegen"` | `**self._config.thinking_payload("codegen", self._enable_thinking)` |
| `codesense/llm/compiler.py` | `QueryUnderstanding` | `"compiler"` | `**self._config.thinking_payload("compiler", self._enable_thinking)` |
| `codesense/llm/judge.py` | `OpenAICompatibleJudge` | `"judge"` | `**self._config.thinking_payload("judge", self._enable_thinking)` |
| `codesense/llm/rerank.py` | `SnippetReranker` | `"rerank"` | `**self._config.thinking_payload("rerank", self._enable_thinking)` |

> 说明：
> - 修复重试调用（`brief_repair`、`understanding_repair`、`codegen_repair`）分别复用所属模块（`brief` / `compiler` / `codegen`）的 `enable_thinking` 设置；
> - `codesense/search.py` 经 `llm: LlmConfig` 构造这 5 个客户端时默认不传 `enable_thinking`（即 `INHERIT_THINKING`），自然继承 `LlmConfig` 的分阶段配置。

### 2.4 CLI 与 `scripts/evaluation.py` 参数流水线

1. **CLI（`codesense/cli.py`）**：在 `query` 子命令中提供 5 个三态选项（接受 `auto | on | off`，分别映射为 `None | True | False`，默认 `auto`）：
   - `--brief-thinking {auto,on,off}`
   - `--codegen-thinking {auto,on,off}`
   - `--compiler-thinking {auto,on,off}`
   - `--judge-thinking {auto,on,off}`
   - `--rerank-thinking {auto,on,off}`
2. **评估脚本（`scripts/evaluation.py`）**：顶部参数区新增 5 个带清晰注释的独立变量，并在生成的评估报告 `config` 字段中记录 `thinking` 字典（便于实验回溯与对比）：
   ```python
   # 分阶段 LLM 深度思考开关（None=沿用服务端默认且不发该字段，True=开启，False=关闭）
   BRIEF_ENABLE_THINKING: bool | None = None     # ultra-codegen 检索简报阶段（codesense/llm/brief.py）
   CODEGEN_ENABLE_THINKING: bool | None = None   # codegen / ultra-codegen 脚本生成阶段（codesense/llm/codegen.py）
   COMPILER_ENABLE_THINKING: bool | None = None  # planned 结构化意图理解阶段（codesense/llm/compiler.py）
   JUDGE_ENABLE_THINKING: bool | None = None     # 可选 intent 语义裁判阶段（codesense/llm/judge.py）
   RERANK_ENABLE_THINKING: bool | None = None    # Stage 2B 代码片段重排阶段（codesense/llm/rerank.py）
   ```
   > 评估脚本默认值全部保持 `None`（沿用服务端默认），消融时按实验矩阵显式切换对应阶段，避免把多个变量默认混改在一起。

---

## 3. 设计二：温和分层 Snippet Rerank

### 3.1 设计原则：排序优先、保守剔除、截断不误杀

Rerank 在 `limit`（默认 20）个槽位内追求三个协同目标（实际增益待消融验证）：
1. **保 `MRR` / `P@5`**：把直接实现目标的核心函数、主处理入口与宿主类顶到 Top-1~Top-5；
2. **减少多文件删漏（目标：收窄 `-3.13pp` 的 `File@20` 同运行掉点）**：保留跨文件协同调用方、配套配置/状态/类型定义，并在切片信息不足时不误删；
3. **保 `File F1` / `Fn F1`**：仅剔除从真实代码片段可**明确确认完全无关**的假阳性噪声。

### 3.2 新版 Prompt 设计（`codesense/llm/rerank.py::PROMPT`）

保持 `rerank_response_format()` 严格 JSON Schema 不变，将 `PROMPT` 升级为显式分层保留指令，并加入针对 `codesense/source/snippets.py` 有界切片（默认最多 `18` 行 / `600` 字符，或仅 `signature + doc`）的保守约束：

```text
You are reranking code retrieval candidates for a developer's query.

Query: {query}
Maximum results to keep: {limit}

Evaluate each candidate from its code snippet, file path, and structural
evidence—not just superficial name overlap.

Use tiered retention (rank first, prune conservatively):
- "high": Core handlers, entry points, primary implementations, and owning
  classes/types that directly answer the query. Place these first.
- "medium": Directly cooperating callers, callees, state/config helpers, or
  secondary files involved in the same workflow. Keep these after "high".
- "low": Indirectly related supporting definitions or cross-file counterparts
  that may still matter for understanding or modifying the feature. Keep these
  at the tail (up to {limit}) rather than dropping them aggressively.
- Drop a candidate ONLY when its code snippet clearly shows it is unrelated
  false-positive noise (for example, accidental keyword overlap in an unrelated
  subsystem).
- Snippets are bounded excerpts (and may be truncated, missing, or only show a
  declaration/signature). Do NOT drop a candidate merely because the relevant
  logic is not visible in the excerpt; when uncertain, keep it as "low" at the
  tail instead of deleting it.
- For multi-file tasks, try to keep at least one representative symbol from
  each relevant file instead of collapsing everything into a single file.
- Only select candidate IDs present in the list below; never invent IDs or
  duplicate them.

Candidates:
{candidates}

Return a JSON object matching the schema:
{{"selected": [{{"id": <int>, "relevance": "high"|"medium"|"low", "reason": "<brief reason>"}}]}}
```

### 3.3 典型输入与输出示例

以 12-08 实测中被首版 Rerank 剪塌至 5 条的 **Case 4（`qutebrowser` 模式管理与键位解析）** 为例：
- **输入**：扩展池 `M <= pool_limit` 条候选，覆盖核心文件 `modeman.py`、协同解析文件 `keyparsers.py` / `modeparsers.py`、配置枚举文件以及若干仅名字含 `mode` 的噪声（如 `HintManager`、`StatusBar`）。
- **首版行为**：模型只输出 `modeman.py` 的 5 个符号，把 `keyparsers.py` / `modeparsers.py` 全部删除。
- **新版分层输出示例**：
  ```json
  {
    "selected": [
      {"id": 1,  "relevance": "high",   "reason": "ModeManager.enter handles entering a mode and switching active parser"},
      {"id": 2,  "relevance": "high",   "reason": "ModeManager.leave exits current mode and restores previous state"},
      {"id": 4,  "relevance": "high",   "reason": "ModeManager owning class coordinating mode transitions and key parsers"},
      {"id": 7,  "relevance": "high",   "reason": "ModeManager.handle_event dispatches key events to active parser"},
      {"id": 11, "relevance": "medium", "reason": "BaseKeyParser.handle processes key events in keyparsers.py"},
      {"id": 14, "relevance": "medium", "reason": "NormalKeyParser implements normal-mode key dispatch in modeparsers.py"},
      {"id": 19, "relevance": "medium", "reason": "PassthroughKeyParser handles passthrough mode in modeparsers.py"},
      {"id": 23, "relevance": "medium", "reason": "Module-level enter/leave entry helpers in modeman.py"},
      {"id": 26, "relevance": "low",    "reason": "KeyMode enum referenced across mode transitions"},
      {"id": 29, "relevance": "low",    "reason": "KeyConfig lookup (excerpt truncated; retained conservatively)"}
    ]
  }
  ```

### 3.4 LLM 输出的 5 步后处理流水线

在 `codesense/llm/rerank.py` 与 `codesense/search.py::_rerank_snippets` 中按以下 5 步确定性处理 LLM 返回结果：

1. **全量合法解析与去重（`rerank.py::_parse_selections`）**
   - 去除 Markdown 代码围栏，提取 JSON 中的 `selected` 列表；
   - 过滤掉非整型/布尔 `id`、不在当前候选池内的幻觉 `id`、重复 `symbol_id`；
   - 将 `relevance` 归一化为 `"high" | "medium" | "low"`（异常值回落 `"medium"`），截断 `reason` 至 240 字符；
   - **关键修正**：不再在解析循环内达到 `limit` 时提前 `break`，而是先解析完所有合法条目（最多 `M <= pool_limit` 条，默认 `pool_limit = limit + pool_margin = 35`），再进入分层排序，防止排在数组后段的 `high` 被误截断。

2. **确定性稳定分层排序（`rerank.py::_parse_selections`）**
   - 定义层级优先级 `_RELEVANCE_RANK = {"high": 0, "medium": 1, "low": 2}`；
   - 对解析得到的全部合法 `selections` 执行 Python `sort(key=lambda item: _RELEVANCE_RANK[item.relevance])`（Timsort 保证稳定排序）：
     - 硬约束最终顺序为 **`[所有 high] → [所有 medium] → [所有 low]`**；
     - 同一层级内部**严格保持 LLM 给出的相对顺序**；
   - 时间复杂度 `O(M log M)`（其中 `M <= pool_limit`），开销可忽略。

3. **截断至 `limit`**
   - 稳定分层排序后再切片 `selections[:limit]`。

4. **可参数化的数量底线兜底（`search.py::_rerank_snippets`）**
   - **不新增硬编码阈值**：通过参数流水线注入 `rerank_min_keep: int = 10`（CLI `--rerank-min-keep` + `scripts/evaluation.py::RERANK_MIN_KEEP = 10` → `search(..., rerank_min_keep=...)` → `_rerank_snippets(..., min_keep=...)`，校验 `rerank_min_keep >= 0` 且非 `bool`），便于在消融中直接比较 `5 / 10 / 20`（或 `0` 关闭兜底）。
   - **明确边界**：`effective_min_keep = min(rerank_min_keep, limit, len(static_hits))` **仅保证最小返回条数、不保证文件覆盖**（例如多文件题已返回 11–14 条但误删某个文件时不会触发）；其作用仅是防止极端剪枝把 20 槽位砍塌。
   - 当 `len(llm_selected_ids) < effective_min_keep` 时，从未选中的 `static_hits` 按静态顺序补齐至 `effective_min_keep`，记录 `topped_up_count` 与 `status="completed_topped_up"`。
   - 请求失败、JSON 无效或有效选中为空时，保持原有 `status="fallback"` 无损退回 `static_hits`。

5. **物化 `Hit` 与沿用现有审计落盘位置（`SearchResult.rerank → route_result["rerank"]`）**
   - 按最终 `selected_ids` 顺序重新物化 `Hit`（`rank` 从 `1` 递增），保留原始静态 `score` 方便对照；
   - 仅给 **LLM 实际选中条目** 在 `hit.why` 前拼接 `rerank:{relevance}:{reason}`；静态补入项保持原 `hit.why`，**不伪造 LLM 层级**；
   - **沿用既有落盘路径**：直接在 `codesense/search.py::_rerank_snippets` 返回的 `SearchResult.rerank` 字典中扩展审计字段（由 `scripts/evaluation.py:551` 透传至 `route_result["rerank"]`，不写入会在搜索结束重装的 `runtime`）：
     ```python
     record = {
         "enabled": True,
         "status": status,                    # "completed" | "completed_topped_up" | "fallback"
         "elapsed": elapsed,
         "input_candidates": len(candidates),
         "output_count": len(annotated),
         "llm_selected_count": len(llm_selected),
         "topped_up_count": topped_up_count,  # 静态补入条数，独立于 tier_counts
         "min_keep": effective_min_keep,
         "dropped_count": dropped,
         "tier_counts": {                     # 仅统计 LLM 实际选中条目，不含静态补入项
             "high": ...,
             "medium": ...,
             "low": ...,
         },
         "input_file_count": len(input_files),
         "output_file_count": len(output_files),
         "kept_files": sorted(output_files),
         "dropped_files": sorted(input_files - output_files),  # 整文件被删清单，直接审计文件删漏
         "error": None,
     }
     ```
   - `fallback` 路径同样给出一致结构（`llm_selected_count=0`、`topped_up_count=0`、`tier_counts={"high": 0, "medium": 0, "low": 0}`、文件计数以 `candidates` vs `static_hits` 实算），保持 schema 稳定。
   - 继续保留 `route_result["pre_rerank"]` 指标审计，支持直接比对同运行 `pre_rerank → final` 变化。

---

## 4. 改动清单、测试与拆分消融计划

### 4.1 代码改动清单

| 文件 | 改动内容 |
| :--- | :--- |
| `codesense/llm/config.py` | 新增 `INHERIT_THINKING`、`validate_enable_thinking()`、5 个 `*_enable_thinking: bool \| None = None` 字段、`enable_thinking_for()` 与 `thinking_payload()` |
| `codesense/llm/brief.py` | 构造器新增 `enable_thinking: object = INHERIT_THINKING`（入口校验），`_ask` 展开 `thinking_payload("brief", ...)` |
| `codesense/llm/codegen.py` | 构造器新增 `enable_thinking: object = INHERIT_THINKING`（入口校验），`_ask` 展开 `thinking_payload("codegen", ...)` |
| `codesense/llm/compiler.py` | 构造器新增 `enable_thinking: object = INHERIT_THINKING`（入口校验），`_ask` 展开 `thinking_payload("compiler", ...)` |
| `codesense/llm/judge.py` | 构造器新增 `enable_thinking: object = INHERIT_THINKING`（入口校验），`_ask` 展开 `thinking_payload("judge", ...)` |
| `codesense/llm/rerank.py` | 1）构造器新增 `enable_thinking` 并展开 `thinking_payload("rerank", ...)`；2）升级分级保留 + 截断保守 `PROMPT`；3）`_parse_selections` 改为先全量解析去重 → 稳定分层排序（`high < medium < low`）→ 截断 `limit` |
| `codesense/search.py` | `search()` 与 `_rerank_snippets()` 接入参数化 `rerank_min_keep: int = 10`（含合法性校验）；在 `SearchResult.rerank` 审计块补充 `llm_selected_count`、`topped_up_count`、`min_keep`、`tier_counts`、`input_file_count`、`output_file_count`、`kept_files`、`dropped_files` |
| `codesense/cli.py` | `query` 子命令增加 5 个三态思考开关（`--{brief,codegen,compiler,judge,rerank}-thinking`）及 `--rerank-min-keep` 并透传至 `LlmConfig` / `search()` |
| `scripts/evaluation.py` | 顶部参数区增加 5 个独立 `*_ENABLE_THINKING` 变量（默认全 `None`）和 `RERANK_MIN_KEEP`（默认 `10`），附清晰注释，注入 `LlmConfig` / `search()` 并在报告 `config` 中落盘 |

### 4.2 单元测试覆盖计划

1. **`LlmConfig` 与 5 模块 `enable_thinking` 测试**：
   - 默认全 `None` 时，5 个模块发出的 JSON payload **均不包含** `enable_thinking` 键；
   - 分别在 `LlmConfig` 上单独置 `False`/`True` 时，仅对应模块发送 `"enable_thinking": False/True`，其余 4 个模块不受影响；
   - 构造器默认（`INHERIT_THINKING`）继承 `LlmConfig`；显式传 `enable_thinking=None` 可覆盖 `LlmConfig` 的 `False`/`True` 恢复不发字段；显式传 `True`/`False` 覆盖 `LlmConfig`；
   - 非法值（如 `"false"`、`1`）在 `LlmConfig`、各客户端构造器、`thinking_payload()` 三处均抛出 `ValueError`。
2. **Rerank 分层、底线与审计测试**：
   - 乱序输出 `[low, high_1, medium, high_2]` 经稳定分层排序后严格为 `[high_1, high_2, medium, low]`（同层保序）；
   - 候选数超 `limit` 时，排在数组后面的 `high` 先参与分层排序再截断，不会被提前丢弃；
   - `rerank_min_keep` 支持 `0 / 5 / 10 / 20` 参数注入（负数或 bool 抛 `ValueError`）；触发补齐时 `topped_up_count` 准确记录补入条数，`tier_counts` **仅统计 LLM 选中条目**、不把静态补入项计入任何 tier，且补入项 `hit.why` 不带 `rerank:` 前缀；
   - `SearchResult.rerank` 准确记录 `input_file_count`、`output_file_count`、`kept_files`、`dropped_files`（整文件被删清单）；
   - `lexical` 路由继续完全豁免 Rerank。
3. **契约与格式校验**：
   - `tests/contract/test_ql_isolation.py`、`ruff check .`、`ruff format --check .`。

### 4.3 拆分变量的消融验证计划（先隔离 Rerank，再测上游阶段）

> 以下收益目标均为**待验证实验假设**，每组实验只变动正交因子，避免归因混淆。

#### 阶段一：冻结完整候选池（`<= pool_limit` 条）的 Rerank 正交消融

为消除上游脚本生成波动，先冻结同一份完整候选池（包含扩展池第 1..`pool_limit` 条候选及其片段；注：现有 `pre_rerank.hits` 仅保存了 Top-20，冻结重放需保存/复用完整 `pool_limit` 候选列表，或先在零随机性的固定池快照上运行），固定 `rerank_min_keep=5` 跑 **2×2 对照**：

| 实验 | Rerank 策略 | `rerank` Thinking | 验证问题 |
| :--- | :---: | :---: | :--- |
| **R1** | 旧 Prompt + 原始顺序 | `None`（auto） | 冻结池基线（复现 `-3.13pp` 删漏与原延迟） |
| **R2** | 新分层 Prompt + 稳定分层排序 | `None`（auto） | **纯策略收益**：单独检验分层保留 + 截断保守规则能否收窄 `File@20` 删漏（目标验证 `dropped_files` 减少）且维持 `File F1` / `MRR` |
| **R3** | 旧 Prompt + 原始顺序 | `False`（off） | **纯关思考影响**：单独检验关闭 `rerank` 思考对耗时、Token 与排序质量的真实影响 |
| **R4** | 新分层 Prompt + 稳定分层排序 | `False`（off） | **叠加效果**：检验新策略在无思考模式下是否仍保持分层排序与文件覆盖 |

随后在胜出组合上单独扫描 `RERANK_MIN_KEEP ∈ {0, 5, 10, 20}`，观察 `topped_up_count` 与 `File@20` / `File F1` 权衡曲线（验证 `min_keep` 仅作数量兜底的实际边际效应）。

#### 阶段二：上游生成阶段的 Thinking 独立消融

固定阶段一选定的 Rerank 配置（及一组 `RERANK=False` 对照），逐项关闭上游阶段思考，检验质量与延迟变化假设：

| 实验 | 上游 Thinking 设置 | Rerank 设置 | 验证假设 |
| :--- | :--- | :--- | :--- |
| **U1** | 仅 `CODEGEN_ENABLE_THINKING=False` | 固定阶段一胜出配置 | 检验 `codegen` 关思考后脚本合法率、修复次数、`pre_rerank File@20` 是否无明显回退，以及单题耗时/Token 实测降幅 |
| **U2** | `BRIEF_ENABLE_THINKING=False` + `CODEGEN_ENABLE_THINKING=False` | 固定阶段一胜出配置 | 检验 `ultra-codegen` 两阶段关思考的质量与端到端延迟表现 |
| **U3** | `COMPILER_ENABLE_THINKING=False` | 固定阶段一胜出配置 | 检验 `planned` 关思考后的 schema 合法率与检索质量 |
| **U4** | 阶段二最优上游关闭组合 | `RERANK=False` | 检验无 Rerank 极速模式在关思考后的延迟、Token 与 `File@20` 表现 |
