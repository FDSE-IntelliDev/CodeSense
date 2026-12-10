# CodeSense 与 Claude Code 统一 Token 消耗统计与 Viewer 展示设计

日期：2026-12-08。状态：已实施并完成离线验收；全仓保留计划列明的 4 项既有失败。配套实施计划见 [2026-12-08-unified-token-usage-accounting.md](../plans/2026-12-08-unified-token-usage-accounting.md)。

---

## 1. 背景与问题证据

在同基准 TaskFlow Python v3（`outputs/taskflow_python/codesense-task-query-1204.jsonl`，16 题）上完成 CodeSense 与 Claude Code 的全量对照后，发现两类阻碍论文级公平成本对比的缺口：

1. **CodeSense 侧完全未采集 LLM Token 消耗**：
   - CodeSense 的 4 个 LLM 调用入口（`codesense/llm/brief.py`、`compiler.py`、`codegen.py`、`judge.py`）均直接访问 OpenAI 兼容 `/chat/completions`，在解析 `response.json()["choices"][0]["message"]` 后丢弃了 `response.json()["usage"]`。
   - 评测报告（`outputs/taskflow_python/codesense-evaluation-*.json`）中 `runtime` 字段缺失，无法与 Claude Code 并排对比 Token 消耗与 LLM 调用轮次。
2. **OpenAI 兼容协议与 Anthropic 协议的 Prompt Cache 统计口径正好相反，直接对比极易误读**：
   - 以 [claude-evaluation-taskflow-qwen3.7-1206.json](../../../evaluation/claude/outputs/claude-evaluation-taskflow-qwen3.7-1206.json)（16/16，固定 `qwen3.7-plus`）实测为例：
     - `input_tokens` 均值仅 **98.2**，`output_tokens` 均值 **3,767.0**（表面相加仅 `3,865` tokens）；
     - 但 Anthropic 协议的 `input_tokens` **不包含**缓存项，实际 `cache_creation_input_tokens` 均值 **26,232.6**、`cache_read_input_tokens` 均值 **341,211.8**（20.0 轮多步对话前缀反复重放），四项合计 **371,309.6** tokens/题。
   - 反之，OpenAI 兼容协议（含阿里云百炼 `/compatible-mode/v1`）的 `prompt_tokens` **已经包含** `prompt_tokens_details.cached_tokens`（隐式前缀缓存命中）。若不按协议统一拆分，就会把 Anthropic 漏算或把 OpenAI 重复累加。
3. **Viewer 展示缺少“简洁总消耗 + 按需展开细分”的统一入口**：
   - 现有 `evaluation/viewer/runtime.py` 只读取原始 `input_tokens` / `output_tokens` / `total_tokens`，既不展示 `cache_creation` / `cache_read`，也没有把折算后的综合消耗放进单 query 卡片与顶部总体对比表。

---

## 2. 目标与非目标

### 目标

1. **统一规范化 Token Schema（`token-usage:1`）**：将 OpenAI Chat Completions、Anthropic Messages 与零 LLM 基线统一归一化到 **4 个互斥原子桶**，确保两端数学口径 100% 一致、无重复、无遗漏。
2. **CodeSense 全链路无遗漏采集**：覆盖 `brief`、`understanding`、`codegen`、`codegen_repair`、`judge` 全部真实 HTTP 请求；**失败重试、修复调用与降级前已发出的请求必须全部归账**，绝不隐藏成本。
3. **Claude 与零 LLM 基线同口径对齐**：Claude 保留原有 `runtime.usage`/`model_usage` 不变，新增规范化 `runtime.token_usage`（`llm_calls` 优先统计 `session.jsonl` 唯一 API `message.id` 数）；`lexical`（无 judge）与 `CodeGraph` 显式标记 `protocol="none"` 真实零消耗，区别于“缺失未上报（`null`）”。
4. **报告级汇总与历史报告无损兼容**：在 `evaluation/retrieval_report.py` 统一汇总 `summary[route]["token_usage"]`（含成功题统计与全部执行总计）；对已保存的旧版 Claude 报告，在 Viewer 内存加载阶段从 `runtime.usage` 无损派生 `token_usage`，**无需重跑历史实验即可横向对比**。
5. **Viewer 可展开折算展示**：默认折叠显示当前 query（或路线均值）的**折算最终 Token 消耗**（占 1 列，视觉克制）；点击展开箭头（`<details>`）显示与统一 Schema 一一对应的 **`Input`（唯一新输入）/ `Cached`（缓存读）/ `Output`（输出）** 细分、原始累计值、LLM 轮次及分阶段明细。

### 非目标（本轮刻意不动）

- **不改动 `codesense/ql/` 任何代码**：严格遵守 `ARCHITECTURE.md` 与 `tests/contract/test_ql_isolation.py`，QL 层保持纯标准库。
- **不改动索引格式、检索算法、排序打分与 Prompt 内容**。
- **不在落盘 JSON 中写死定价或折算权重**：底层报告只保存纯净的原子 token 计数；折算系数仅作为展示/对比层显式参数使用，确保云厂商调整折扣后历史报告仍可无损重算。
- **不修改或重写磁盘上已有的历史报告 JSON 文件**。

---

## 3. 核心数据契约：统一 Token Schema（`token-usage:1`）

### 3.1 四互斥原子桶与派生不变量

任意一次搜索或评测（无论底层是 OpenAI 兼容端点、Anthropic 端点还是本地零 LLM 检索），统一映射为四个**互不重叠**的原子桶：

| 原子桶字段 | 物理含义 | Anthropic / Claude 映射 | OpenAI 兼容 / 百炼映射 |
| :--- | :--- | :--- | :--- |
| `uncached_input_tokens` | 普通非缓存输入 | `input_tokens` | `prompt_tokens - cached_tokens - cache_creation`（下界钳位 0） |
| `cache_creation_input_tokens` | 显式缓存写入输入 | `cache_creation_input_tokens`（缺省 0） | `prompt_tokens_details.cache_creation_input_tokens`（缺省 0） |
| `cache_read_input_tokens` | 缓存命中读取输入 | `cache_read_input_tokens`（缺省 0） | `prompt_tokens_details.cached_tokens`（缺省 0） |
| `output_tokens` | 模型总输出（**统一含思考/推理 token**） | `output_tokens` | `completion_tokens` |

**强制数学不变量（双端完全等价）**：
- `unique_input_tokens = uncached_input_tokens + cache_creation_input_tokens`（本次真正新送入上下文的唯一输入量）
- `total_input_tokens = unique_input_tokens + cache_read_input_tokens`（模型多轮前向处理累计输入量）
- `total_tokens = total_input_tokens + output_tokens`（未折算累计总处理量）
- `reasoning_tokens`（可选诊断子项）：来自 OpenAI `completion_tokens_details.reasoning_tokens` 或 Anthropic 非零 `thinking_tokens`；仅做展示括号备注，**绝不再叠加进 `output_tokens`**。

### 3.2 单 query 序列化格式（写入 `route_result["runtime"]["token_usage"]`）

```json
{
  "schema_version": "token-usage:1",
  "protocol": "openai_chat",
  "llm_calls": 2,
  "usage_available": true,
  "uncached_input_tokens": 4100,
  "cache_creation_input_tokens": 0,
  "cache_read_input_tokens": 1200,
  "unique_input_tokens": 4100,
  "output_tokens": 980,
  "reasoning_tokens": 420,
  "total_input_tokens": 5300,
  "total_tokens": 6280,
  "stages": [
    {
      "stage": "brief",
      "calls": 1,
      "usage_available": true,
      "uncached_input_tokens": 1800,
      "cache_creation_input_tokens": 0,
      "cache_read_input_tokens": 0,
      "unique_input_tokens": 1800,
      "output_tokens": 360,
      "reasoning_tokens": 140,
      "total_input_tokens": 1800,
      "total_tokens": 2160
    },
    {
      "stage": "codegen",
      "calls": 1,
      "usage_available": true,
      "uncached_input_tokens": 2300,
      "cache_creation_input_tokens": 0,
      "cache_read_input_tokens": 1200,
      "unique_input_tokens": 2300,
      "output_tokens": 620,
      "reasoning_tokens": 280,
      "total_input_tokens": 3500,
      "total_tokens": 4120
    }
  ]
}
```

### 3.3 缺失值、部分上报与零消耗区分

| 场景 | `protocol` | `llm_calls` | `usage_available` | 四个原子桶 |
| :--- | :--- | :---: | :---: | :--- |
| 真实零 LLM 路线（`lexical` 且 `judge=False`、`codegraph-search`） | `"none"` | `0` | `true` | 全为 `0` |
| LLM 路线正常完成且每次 HTTP 响应均带 `usage` | `"openai_chat"` / `"anthropic_messages"` | 实际请求数（`>= 1`） | `true` | 精确非负整数 |
| LLM 路线发出多次调用，其中任意一次响应未返回 `usage`（或失败吞掉未返回） | 对应协议 | 实际请求数 | `false` | 聚合顶层为 `null`（`stages` 中保留各自已知/未知状态，绝不把缺失按 `0` 凑和） |
| 测试 stub / mock 绕过 `_ask()` 未发生真实调用 | — | — | — | `runtime` 省略或 `token_usage=null`，不伪造 `0` |

### 3.4 展示层折算公式（仅用于展示与对比，不写死进原始计数）

采用 Anthropic / 阿里云百炼显式缓存通行系数（集中定义于单一常量，支持调用方显式覆写）：

$$\text{折算 Token} = \text{uncached\_input} + 1.25 \times \text{cache\_creation} + 0.1 \times \text{cache\_read} + \text{output}$$

- 当无缓存命中（`cache_creation == 0` 且 `cache_read == 0`）时，折算 Token 严格等于 `uncached_input + output == total_tokens`。
- 以 `claude-evaluation-taskflow-qwen3.7-1206.json` 16 题均值为例：`98.2 + 1.25 × 26,232.6 + 0.1 × 341,211.8 + 3,767.0 ≈ 70,777` tokens/题（清晰区分于未折算的 `371,310` 与误读的 `3,865`）。

---

## 4. 模块架构与数据流

```mermaid
flowchart TD
    subgraph CS["CodeSense (OpenAI-compatible)"]
        A1["brief.py / compiler.py / codegen.py / judge.py<br/>每次 _ask() 记录 body.get('usage')"] --> T["codesense/llm/usage.py<br/>UsageTracker (ContextVar + 显式注入)"]
        T --> S["codesense/search.py::search()<br/>SearchResult.runtime"]
        S --> E["scripts/evaluation.py<br/>写入 route_result['runtime']"]
    end

    subgraph CL["Claude Code (Anthropic Messages)"]
        C1["evaluation/claude/runner.py::_runtime()<br/>normalize_anthropic_usage() + session 唯一 message.id"] --> C2["写入 route_result['runtime']['token_usage']"]
    end

    subgraph CG["Zero-LLM Baselines"]
        G1["lexical (judge=False) / codegraph-search"] --> G2["zero_token_usage() (protocol='none', calls=0)"]
    end

    E --> R["evaluation/retrieval_report.py::summarize()<br/>summary[route]['token_usage']"]
    C2 --> R
    G2 --> R
    R --> V["evaluation/viewer/<br/>reports.py (旧报告无损补算) + runtime.py / live.py / comparison.py<br/>折算 Token 可展开箭头"]
```

### 4.1 `codesense/llm/usage.py`（新建）

- 职责：提供唯一的归一化与累加实现，避免 `evaluation/` 与 `codesense/` 重复实现两套逻辑。
- 核心导出：
  - `TOKEN_USAGE_SCHEMA = "token-usage:1"`
  - `DEFAULT_CACHE_WRITE_WEIGHT = 1.25`、`DEFAULT_CACHE_READ_WEIGHT = 0.10`
  - `TokenUsageRecord`（frozen dataclass + `to_dict()`）
  - `normalize_openai_usage(raw, *, calls=1)` / `normalize_anthropic_usage(raw, *, calls=None)` / `zero_token_usage()`
  - `effective_token_count(token_usage, *, cache_write_weight=..., cache_read_weight=...)`
  - `extract_token_usage(runtime)`：优先读 `runtime["token_usage"]`，缺失时从旧报告 `runtime["usage"]` 无损派生
  - `UsageTracker` + `track_usage()`（基于 `contextvars.ContextVar`，单 query 隔离、无全局泄漏，支持并发）+ `record_active_openai_usage(stage, raw_usage, *, model="", tracker=None)`。

### 4.2 CodeSense 四个 LLM 调用点与 `search.py`

1. **`brief.py`（stage `"brief"` / `"brief_repair"`）**：`RetrievalBriefExtractor.__init__` 接受可选 `usage_tracker: UsageTracker | None = None`；`_ask()` 拿到 `body = response.json()` 后立刻调用 `record_active_openai_usage(stage, body.get("usage"), model=self._config.model, tracker=self._usage_tracker)`（注意：**在校验 `choices` 与 Pydantic 之前记录**，确保即使后续 schema 校验失败触发 repair，首次调用的消耗也被完整记录）。
2. **`compiler.py`（stage `"understanding"` / `"understanding_repair"`）**：同上。
3. **`codegen.py`（stage `"codegen"` / `"codegen_repair"`）**：`generate()` 记录 `"codegen"`，`repair()` 记录 `"codegen_repair"`。
4. **`judge.py`（stage `"judge"`）**：`OpenAICompatibleJudge._ask()` 记录 `"judge"`；得益于 `ContextVar`，即便 `OpenAICompatibleJudge` 在 `Project` 初始化时构造、并被 `_CachingJudge` 包装，仍自动归账到当前 `search()` 的 `UsageTracker`。
5. **`codesense/search.py`**：
   - `SearchResult` 新增可选字段 `runtime: dict[str, object] | None = None`（默认值 `None`，100% 兼容既有调用与测试）。
   - `search()` 全程包裹在 `with track_usage() as tracker:` 中：
     - `requested_route == "lexical" and not judge` 且 `tracker.calls == 0`：生成 `zero_token_usage()`；
     - 其余情况若 `tracker.calls > 0`：生成 `tracker.snapshot()`；
     - 若发生 `ultra-codegen → codegen → lexical` 或 `planned → lexical` 降级，**降级前已消耗的所有 token 自动保留在同一个 `tracker` 中**；
     - 组装与 Claude 同结构的 `runtime` dict：
       ```python
       {
           "model_requested": getattr(llm, "model", None) if llm is not None else None,
           "usage_available": bool(token_record and token_record.usage_available),
           "search_elapsed_ms": elapsed * 1000,
           "token_usage": token_record.to_dict(),
       }
       ```
6. **`scripts/evaluation.py`**：
   - 若 `getattr(result, "runtime", None)` 非空，写入 `route_result["runtime"]`（含 `wall_elapsed_ms` 供对照）。

### 4.3 Claude Code 与 CodeGraph 基线对齐

1. **`evaluation/claude/runner.py`**：
   - 新增 `_count_session_api_calls(command: CommandResult | None) -> int | None`：若 `command.agent_trace.transcript` 存在，单次线性扫描 JSONL 统计携带 `message.usage` 的唯一 `message.id` 数量（精确到每次 Anthropic API 请求）；若 trace 关闭或不可用，回退到 `runtime.num_turns`。
   - `_runtime()` 保持所有既有字段原样不动，新增 `"token_usage": normalize_anthropic_usage(value.usage, calls=llm_calls).to_dict()`（含失败/预算耗尽但有 `usage` 的场景）。
2. **`evaluation/codegraph/runner.py`**：
   - 为每条成功/零命中 `codegraph-search` 记录补充轻量 `"runtime": {"model_requested": None, "usage_available": True, "search_elapsed_ms": ..., "token_usage": zero_token_usage().to_dict()}`，使多报告对比表对零 LLM 工具呈现清晰的 `0` 而非误导性的 `—`。

### 4.4 报告汇总（`evaluation/retrieval_report.py`）与旧报告内存补算

- 在 `_summarize()` 中，为每条 route 增加 `summary[route]["token_usage"]`（仅当至少一条记录可提取到 `token_usage` 时输出，避免污染不相关旧测试快照）：
  - `schema_version`: `"token-usage:1"`
  - `queries_with_usage`: 有效（`"metrics" in result`）且 `usage_available == True` 的 query 数
  - `all_executed_with_usage`: 包含失败/超预算但有 `usage` 的全部执行 query 数
  - `completed`（基于有效题均值/中位/P95/总和）：
    - `llm_calls`: `{mean, median, p95, sum}`
    - `unique_input_tokens`: `{mean, median, p95, sum}`
    - `uncached_input_tokens`: `{mean, median, p95, sum}`
    - `cache_creation_input_tokens`: `{mean, median, p95, sum}`
    - `cache_read_input_tokens`: `{mean, median, p95, sum}`
    - `output_tokens`: `{mean, median, p95, sum}`
    - `reasoning_tokens`: `{mean, sum}`（仅对上报非 `null` 的 query 求均值）
    - `total_tokens`: `{mean, median, p95, sum}`
  - `all_executed_sum`：包含报错题的实际总消耗（防止高失败率隐藏真实账单）。
- **旧报告离线无损补算（`evaluation/viewer/reports.py`）**：
  - 类似 `complete_saved_mrr()`，新增 `complete_saved_token_usage(records, summary_routes)`：仅在内存中为缺失 `summary[route]["token_usage"]` 但单题已有 `runtime.usage`（如 `claude-evaluation-taskflow-qwen3.7-1206.json`）的报告派生统一汇总，不改写磁盘文件。

---

## 5. Viewer 交互设计（可展开折算 Token 消耗）

### 5.1 核心交互组件：`tokenUsageCell(tokenUsage, mode)`（`evaluation/viewer/runtime.py`）

单 query 与汇总表共用同一套可展开 `<details>` 组件（纯原生 DOM + `textContent`，无 `innerHTML` 安全风险）：

- **折叠态（默认，占 1 列）**：
  - 显示折算最终 Token 消耗（保留整数，千分位格式化）：
    - 单 query：`▸ 70,785`（零 LLM 显示 `0`；缺失显示 `—`）
    - 汇总表均值：`▸ 70,777 /题`（零 LLM 显示 `0`；缺失显示 `—`）
- **展开态（点击 `▸` 箭头展开，精准对应统一 Schema）**：
  ```text
  ▾ 70,785  (折算 = uncached + 1.25×write + 0.1×read + output)
    Input (唯一新输入) : 26,331  (uncached: 98 + cache_write: 26,233 ×1.25)
    Cached (缓存读)   : 341,212  (×0.1)
    Output (输出)     : 3,767    [若有 reasoning_tokens 则括注 (含思考: 420)]
    原始累计 / 轮次   : 371,310 tokens · 20 轮
    [若有 stages 明细] : brief(1): 2,160 · codegen(1): 4,120
  ```

### 5.2 各页面集成位置

1. **多报告对比页（`evaluation/viewer/comparison.py`）**：
   - **顶部总体对比表（`renderOverallComparison` 的 `final` 表）**：新增 4 列——**`折算 Token（均值）`**（带展开箭头，展开后展示 `Input / Cached / Output / 原始累计 / 轮次` 均值）、**`LLM 轮次`**（均值）、**`Tokens / Gold Hit`**（每命中 1 个正确文件或函数的折算 Token 成本）与 **`Recall / 10K 唯一输入`**。`primary` / `augmented` 子表沿用现有列，不重复堆砌。
   - **顶部“效果 × 成本 Pareto 曲线图”区块（新增，见 5.3 节）**：紧接在总体对比表下方，用零外部依赖 SVG 直观绘制所有已选报告/路线在“成本-质量”平面上的散点与 Pareto 前沿折线。
   - **单 query 对比卡片（`renderRecord`）**：
     - 保留并升级顶部 `runtimeTable(rows)`：新增 **`折算 Token`**（带展开箭头，直接给出该 query 下各 route 的总消耗与细分）与 **`LLM 轮次`**，同时保留模型、API ms、检索 ms、准备 ms 与 CLI 费用估计等既有列，确保 `test_claude_viewer_runtime.py` 等既有断言全部兼容。
2. **单报告实时 / 离线页（`evaluation/viewer/live.py`）**：
   - **顶部“本次评估整体效果”总表（`renderSummaryOverview`）**：`final` 行新增 **`折算 Token（均值）`**（可展开箭头）与 **`Tokens / Gold Hit`** 列；若报告含 $\ge 2$ 条路线且存在有效 `token_usage`，在总表下方同样复用同一 SVG 曲线组件渲染本报告各路线的成本-质量图。
   - **单 query 的各 route 卡片（`renderRoute`）**：通过 `appendRuntime` 自动复用升级后的 `runtimeTable`，每一题的每一路都可以直接看到折算总 Token 并点开细看 `Input / Cached / Output / stages`。

### 5.3 性价比指标定义与纯前端 SVG Pareto 曲线图设计

#### 1. 三项统一性价比指标（在 `evaluation/retrieval_report.py` 与 Viewer 同步计算）

仅在存在有效 `token_usage`（`queries_with_usage > 0`）时计算；不把缺失补零，零 LLM 路线（`protocol == "none"`）清晰标为 `0` 成本而非除零无穷大：

| 指标名称 | 精确公式 | 边界规则与论文解释 |
| :--- | :--- | :--- |
| **① 单位有效命中成本** (`tokens_per_gold_file_hit` / `tokens_per_gold_fn_hit`) | $\frac{\sum_{q \in Q_{\text{valid}}} \text{EqTokens}(q)}{\sum_{q \in Q_{\text{valid}}} |\text{MatchedGold}(q)|}$ | 若命中总数为 0 则返回 `null`（显示 `—`）；零 LLM 路线为 `0`。直接回答“每找到 1 个真实答案文件/函数平均烧掉多少折算 Token”。 |
| **② 唯一输入信息效率** (`recall_per_10k_unique_input`) | $\frac{\text{MeanRecall} \times 100}{\text{MeanUniqueInput} / 10000}$（仅对 `MeanUniqueInput > 0` 的 LLM 路线计算） | 零 LLM 路线不计算比值（显示 `N/A (0 LLM)`，避免除零扭曲）；衡量模型每读入 1 万个新代码 token 换取的召回率，直接体现索引探针 vs 整文件盲翻的信息压缩比。 |
| **③ 质量-预算 Pareto 前沿** (`Quality @ Budget`) | 以 `(cost_x, quality_y)` 坐标集合计算非支配前沿（Pareto Frontier）：不存在另一方法满足 `cost_x' <= cost_x` 且 `quality_y' >= quality_y`（至少一项严格优） | 支持把 `CodeGraph` / `lexical`（0 token）、`codegen`（1 轮）、`ultra-codegen`（2 轮）、`ultra-codegen + rerank`（3 轮）以及受控 `Claude (max_turns = 3 / 5 / 10 / 100)` 绘制在同一张图上。 |

> **报告数据结构对齐**：在 `evaluation/retrieval_report.py::_summarize()` 的 `summary[route]["token_usage"]` 下新增 `matched_gold_counts: {"files": int, "functions": int, "classes": int}`（对应 `queries_with_usage` 子集的实际命中总数）。由此 Viewer 可随时用任意折算权重精确计算 `Tokens / Gold Hit` 而不在 JSON 里写死折扣系数。

实施边界：旧数据缺少某类 `matched_*` 数组时该计数为 `null`，不推断为零。
既有 normalized summary 仅在 query 数和四个原子桶累计值均与当前记录一致时补齐缺失计数。
`Recall / 10K` 仅在召回率与 token 统计覆盖相同的全部有效 query 时展示，覆盖不全时保持未知；
成本与质量图仍可显示已有统计，但明确提示覆盖差异。`log10(1+x)` 只用于非负成本，零点可绘制。
为验证这些分母，summary 同时保留无折扣权重的 `quality_evidence`（各质量指标数值样本数与均值）
及 `latency_evidence`（各计时来源的样本数和逐结果 `latency_scope`）。轮次轴使用
`queries_with_call_count`，质量轴使用所选指标实际数值样本数；两者不沿用 token 上报数。
仅当 token 与轮次均完整覆盖全部有效 query 时，才把整个路线标为 `N/A (0 LLM)`。
延迟轴明确区分 `wall_elapsed` / `search_elapsed`，核对逐结果范围覆盖，悬停显示实际秒值。
旧汇总若缺少上述证据，仅在成本子集校验一致时在内存中补齐缺失字段，原有字段均保留。

#### 2. 零外部依赖交互式 SVG 曲线图（`evaluation/viewer/runtime.py` 新增 `paretoChart(entries)`）

为了延续 Viewer **零第三方 JS/CDN 依赖、离线单文件可打开** 的工程原则，使用纯原生 `document.createElementNS("http://www.w3.org/2000/svg", ...)` 绘制响应式 SVG 曲线图：

- **交互切换控件（位于图表顶部，纯客户端切换不发请求）**：
  - **Y 轴（检索质量）**：下拉/胶囊切换 `File@20` / `Fn@20` / `Cls@20` / `File MRR` / `Fn MRR` / `File F1`；
  - **X 轴（成本维度）**：切换 `折算 Token（均值）` / `唯一新输入 Token` / `LLM 轮次` / `平均延迟 (s)`；
  - **X 轴刻度切换**：支持 **线性刻度** 与 **对数刻度（`log10(1 + x)`）**——因为 `lexical` (`0`)、`CodeSense` (`~5K–15K`) 与 `Claude` (`~70K–370K`) 跨多个数量级，默认开启对称对数刻度可让所有点清晰铺开不挤在左边缘！
- **视觉元素**：
  - 每个 `(report, route)` 渲染为一个带颜色图例与简短标签的圆点；
  - 同一类家族（例如 `Claude max_turns = 3 → 5 → 10 → 100` 或 `CodeSense lexical → codegen → ultra-codegen`）自动连成虚线轨迹，全局 **Pareto 最优前沿** 用加粗实线高亮串联；
  - 鼠标悬停（原生 SVG `<title>` + 轻量详情浮条）显示完整数据：`路线名 · Y 指标 · 折算 Token（含 Input/Cached/Output）· LLM 轮次 · Tokens/Gold Hit · 有效 query 数`；
  - 若所选报告的基准或有效 query 数不一致（沿用现有 `comparison.py` 不可比检测规则），在图表上方给出明确提示条（“当前所选报告基准或样本数不完全一致，曲线仅供跨实验趋势参考”）。
- **可测试性**：所有 SVG 节点均可通过 `test_claude_viewer_runtime.py` 同款 Node.js VM 沙箱无头渲染验证（断言 `<svg>`、点坐标、Pareto 前沿路径及无 XSS 注入）。

---

## 6. 性能与安全边界

- **时间复杂度**：单次 `search()` 内 `UsageTracker.record_openai()` 为 $O(1)$；Claude `session.jsonl` 计数单次线性扫描 $O(\text{bytes})$；报告记录收集与 Viewer 补算为线性扫描，精确中位数/P95 复用排序，整体汇总为 $O(N\log N)$。Viewer 仅在缺少 `token_usage` 时补算，不重新搜索。
- **安全性**：不记录 API Key、请求头、Prompt 正文或响应正文；Viewer 全部使用 `document.createElement` 与 `textContent`，杜绝 XSS。
- **兼容性**：`SearchResult` 新增字段有默认值 `None`；`runtime.usage` / `runtime.model_usage` 原样保留；旧版 JSON 报告可直接加载对比，无须重跑。

---

## 7. 验收标准

1. **双协议单测精确性**：验证 OpenAI（含 `prompt_tokens_details.cached_tokens`、`cache_creation_input_tokens`、`reasoning_tokens`）与 Anthropic（`input_tokens + cache_creation + cache_read`）归一化后满足全部数学不变量，且对缺失字段严格返回 `usage_available=False` 与 `null`。
2. **失败与修复归账**：mock 模拟 `brief` 首次 schema 失败 + repair、以及 `codegen` 失败降级 `lexical`，断言 `token_usage` 与 `llm_calls` 完整计入全部发出的请求。
3. **真实历史报告离线复核**：使用 `read_evaluation_report()` 加载 [claude-evaluation-taskflow-qwen3.7-1206.json](../../../evaluation/claude/outputs/claude-evaluation-taskflow-qwen3.7-1206.json)，确认 16/16 题自动派生 `unique_input=26,331`、`cache_read=341,212`、`output=3,767`、折算均值 `~70,777`，且 Node 渲染测试验证折叠态与展开态内容均正确显示。
4. **全量质量门禁**：`pytest tests/contract/test_ql_isolation.py`、新增与既有单测、`ruff check .`、`ruff format --check .` 全通过。
