# `project()` 反向依赖衰减与 Hub 扇出阻尼设计

> 日期：2026-12-07（按审阅意见完成修订与全路由复核）  
> 状态：设计定稿（已补全四路由复核，待编写实施计划）  
> 关联代码：`codesense/ql/operators/project.py`、`codesense/ql/frag.py`、`codesense/ql/context.py`、`evaluation/script_replay.py`  
> 可复现复核产物：`outputs/replay/project-damping-verification-2026-12-07.json`（由 `/Users/huangzhuochen/.gemini/antigravity/brain/cfbfa389-aa86-4b05-8602-3da8dec7e305/scratch/verify_project_damping_full.py` 生成）

---

## 1. 背景与具体 Case 发现的问题

### 1.1 问题浮现：`qwen4-max` 上线后 `Cls@20` 异常大跌

在 `taskflow_python`（16 题 Python，含 8 题 class gold）上将模型从 `qwen3.7-plus` 升级至 `qwen4-max` 后，整体趋势符合“模型越强效果越好”：`planned` 全维度大幅提升，`codegen` 拿到 `File@20=89.06% / Fn@20=54.69%`，`ultra-codegen` 拿到 `Fn F1=12.11% / Fn@20=51.79%`，且 Brief 16/16 一次通过、均耗时从 `101.5s` 降至 `35.0s`。

但 **`Cls@20` 却在两条脚本路由上同时大幅下滑**（对比 `codesense-evaluation-qwen3.7-1206-4.json` vs `codesense-evaluation-qwen4-1206-4.json`）：

| 路由 | `qwen3.7-plus` `Cls@20` | `qwen4-max` `Cls@20` | 变化 | 8 道含类题 Top 20 均含 `class` 数 |
|---|---:|---:|---:|---:|
| `lexical` | 53.57% | 53.57% | — | `3.62` |
| `codegen` | 53.57% | **31.25%** | **−22.32pp** | `2.88 → 1.50`（Case 4/8/16 为 **0 个类**） |
| `ultra-codegen` | 51.79% | **39.29%** | **−12.50pp** | `2.62 → 1.88`（Case 8 为 **0 个类**） |

按单题拆解（8 题含 class gold，单题权重 `12.50pp`）：
- `ultra-codegen` 的 **−12.50pp 跌幅 100% 来自 Case 8**（其余 7 题 `Cls@20` 与 `qwen3.7-plus` 一致）；同时 Case 13（`qutebrowser/misc/elf.py`）的 `File@20` / `Fn@20` 跌至 `0%`。
- `codegen` 的 **−22.32pp** 来自 Case 8（−12.50pp）+ Case 9（−12.50pp）+ Case 4（−3.57pp），部分被 Case 10（+6.25pp）抵消。

### 1.2 逐阶段实证：Case 8（`qutebrowser/qutebrowser`）

- **Query**：*"How are Qt runtime and distribution version strings parsed and compared in existing checks?"*
- **Gold Class**：`class DistributionInfo`（`qutebrowser/utils/version.py`）
- **Gold Functions**：`version_check`、`check_qt_version`、`version_info` 等

`qwen4-max ultra-codegen` 生成了语义合理的 4 步脚本：
1. `base = match(...)`（明确包含 `"DistributionInfo": 0.55`、`"distribution": 0.6`、`"version_check": 1.0`）；
2. `call_sites = project(anchor, edge="calls", direction="backward")`、`members = project(anchor, edge="contains", direction="forward")`，再 `candidates = base | call_sites | members`；
3. `weighted = boost(candidates, reach(context, edge=("calls", "contains"), ...))`；
4. `final = cohere(weighted, ...)`。

在本地缓存索引上逐阶段复现的真实排名变化如下：

| 执行阶段 | Top 20 门槛分 | Top 20 中 `class` 数 | `fn version_check` 排名 / 分数 | **`class DistributionInfo` 排名 / 分数** |
|---|---:|---:|---|---|
| **1. `base`（纯 `match`）** | `0.3530` | 1 | **`#1`** / `0.6639` | **`#4`** / `0.4993` |
| **2. `base \| call_sites \| members`** | **`0.6639`** | **0** | **`#24`** / `0.6639`（本体被挤出） | **`#28`** / `0.4993` |
| **3. `boost(reach(context))`** | `0.6639` | **0** | `#25` / `0.6639` | **`#39`** / `0.4993` |
| **4. `cohere`（最终 Top 20）** | **`0.7215`** | **0** | `#18` / `0.7967` | **`#40`** / `0.4993` |

Step 1 结束时，前 5 名分别是 `#1 version_check`、`#2 qt_version`、`#3 check_qt_version`、**`#4 class DistributionInfo`**、`#5 _chromium_version`。但执行 Step 2 的 `project` + `|` 后：
- `anchor` 经 `project(..., edge="calls", direction="backward")` 投影出 **235 个调用方**（`151 method + 80 function + 3 file + 1 variable`，**`0` 个 `class`**），其中高扇入工具函数 `version_check` 自身就有 **`22` 个调用方**；
- `members` 经 `project(..., edge="contains", direction="forward")` 投影出 **74 个成员**（`55 method + 5 function + 14 field`，**`0` 个 `class`**）。

### 1.3 根因剖析：不是模型随机性，而是 `project()` 的无衰减 Hub 克隆

查看 `codesense/ql/operators/project.py` 第 60 行：

```python
carried = src.evidence_for(source_id).merge(Evidence(unit_hits=(graph_hit,)))
```

该实现存在两个叠加问题：
1. **1.0× 无衰减克隆 + 无 Hub 扇出阻尼**
   - 高扇入公共辅助函数（如 Case 8 的 `version_check` 有 22 个调用方，Case 13 的 `qtwebengine_versions` 有几十个 UI 调用方）的**全部 1.0× 词项证据**被原封不动克隆给所有调用方；
   - Case 8 中 `_open_special_pages`、`connect_signal`、`_handle_ssl_support`、`set_muted` 等普通业务方法仅因调用了 `version_check(...)`，就集体拿到 `0.6639`（与锚点本体完全平齐），将 Top 20 门槛从 `0.3530` 顶高到 `0.6639`。
2. **并集叠加引发分数通胀，且结构性挤出 `class`**
   - 业务调用方只要顺带蹭到一个弱泛词（如 `_parse_yaml_backends_dict` 蹭到 `parse`），叠加 1.0× 克隆锚点分后即可飙升至 `0.98~1.09`，直接挤出锚点本体（Case 8 `version_check` `#1 → #24`；Case 13 `qutebrowser/misc/elf.py` 被 UI 调用方并列 `0.9797` 淹没成 `File@20=0%`）。
   - **为何 `class` 受创最重**：代码图中 `calls` 边只连 callable，`references` 反向边也几乎全部指向调用/引用它的方法和函数——`project(calls/references, backward)` 产出 **95%+ 是函数/方法、几乎 0% 是 `class`**。数据/实体类吃不到这层通胀红利，最先被挤出 Top 20。
   - **为何 `qwen3.7-plus` 未暴露、`qwen4-max` 暴露**：`qwen3.7-plus` 多写扁平 `match | match + cohere`，而 `qwen4-max` 几乎每题主动调用 `project(calls/references, backward)`，直接暴露该缺陷。

---

## 2. 离线实验探究过程与全路由复核结论

### 2.1 前两轮边范围筛选（确定只衰减反向依赖边）

前两轮零 LLM 固定脚本消融对比了“全边衰减”、“双向 `calls/references/imports` + 正向 `contains`（`calls_ref`）”与“仅反向 `calls/references/imports`（`calls_bwd`）”，关键结论如下：
- **全局固定衰减会误伤小扇出精确跳转**：统一 `decay=0.5` 会导致 `Jv-q4 codegen` `Cls@20` 从 `68.18%` 降至 `50.00%`、`Py-q3.7 codegen` `Cls@20` 从 `53.57%` 降至 `47.32%`；
- **正向依赖边不应衰减**：`calls_ref` 对正向投影衰减会导致 `Jv-q4 Case 1 ultra-codegen` `Fn@20` 丢 1 题（`71.43% → 57.14%`）、`Jv-q3.7 Case 1 codegen` `File@20` 丢 1 题（`84.72% → 76.39%`）；
- **只对反向依赖边（`direction="backward"` 且 `edge in {"calls", "references", "imports"}`）做衰减与 Hub 阻尼**，既精准压制 1-to-N 扇入洪水，又完整保护正向投影、`in_file`、`contains`（含宿主类反向投影）及继承/覆盖边（`implements/extends/overrides`）。

### 2.2 统一契约下的四路由完整复核（含 `Fn@5`、三种 MRR、`planned` 与 `lexical`）

为消除第一轮复核中发现的口径差异（`len(selected)` vs 按边类型计扇出）、结构证据重复累加隐患以及 `Fn@5` / 三种 MRR / `planned` 缺失问题，按本文第 3 节定稿的**统一契约**（按 `(source_id, relation.kind)` 去重目标数计 `fanout` + `Evidence.score_channels()` 同源结构见证取 `max`），在 4 份报告 × 4 条路由（`lexical`、`planned` 固定已保存 `understanding`、`codegen`、`ultra-codegen`）上完整重跑并保存产物至 `outputs/replay/project-damping-verification-2026-12-07.json`。

#### 基线复现与零漂移确认
- **112 组脚本基线**及 `lexical` / `planned` 基线的既有指标（`File@20`、`File MRR`、`Fn@5`、`Fn@10`、`Fn@20`、`Cls@20`、`Cls F1`）与原报告 **0.00pp 精确一致**；
- **`lexical`**：4 份报告全部参数档位 **0.00pp 零漂移**；
- **`planned`（固定 `understanding`）**：4 份报告全部参数档位（`d=1.0 / 0.85 / 0.80 / 0.70, k=5.0`）全部 9 项指标均为 **0.00pp 零漂移**：
  - `Py-q4 planned`：`File@20 78.65 / File MRR 68.75 / Func MRR 31.32 / Class MRR 42.41 / Fn@5 28.35 / Fn@10 43.97 / Fn@20 47.99 / Cls@20 58.04`
  - `Jv-q4 planned`：`File@20 65.28 / File MRR 44.72 / Func MRR 27.38 / Class MRR 23.86 / Fn@5 42.86 / Fn@10 42.86 / Fn@20 57.14 / Cls@20 40.91`
  - `Py-q3.7 planned`：`File@20 60.94 / File MRR 62.50 / Func MRR 34.22 / Class MRR 31.25 / Fn@5 14.43 / Fn@10 23.14 / Fn@20 32.74 / Cls@20 26.79`
  - `Jv-q3.7 planned`：`File@20 80.56 / File MRR 33.31 / Func MRR 28.23 / Class MRR 20.45 / Fn@5 42.86 / Fn@10 57.14 / Fn@20 57.14 / Cls@20 45.45`

#### `codegen` 与 `ultra-codegen` 参数档位全指标对比（`pivot = 5.0`）

##### A. `Py-q4`（`qwen4-max`，16 题 Python）

| 路由 | 方案 | File@20 | File MRR | Func MRR | Class MRR | Fn@5 | Fn@10 | Fn@20 | Cls@20 | Cls F1 |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `codegen` | `baseline (1.0/0)` | 89.06 | 64.44 | 34.54 | 15.83 | 29.17 | 32.29 | 54.69 | 31.25 | 30.00 |
| | `d=1.0 k=5` | 92.19 | 67.88 | 37.84 | 19.65 | 29.17 | 32.29 | 54.69 | 56.25 | 43.33 |
| | **`d=0.85 k=5`（选定）** | **92.19** | **68.29** | **38.76** | **20.42** | **29.17** | **45.83** | **54.69** | **56.25** | **42.08** |
| | `d=0.80 k=5` | 92.19 | 68.18 | 38.21 | 20.51 | 29.17 | 44.79 | 53.65 | 56.25 | 44.17 |
| | `d=0.70 k=5` | 90.10 | 68.60 | 38.27 | 22.43 | 35.42 | 44.79 | 53.65 | 56.25 | 42.08 |
| `ultra-codegen` | `baseline (1.0/0)` | 80.73 | 75.10 | 40.24 | 18.46 | 30.06 | 37.72 | 51.79 | 39.29 | 34.58 |
| | `d=1.0 k=5` | 88.54 | 80.83 | 45.59 | 19.71 | 31.62 | 45.54 | 58.04 | 51.79 | 38.75 |
| | **`d=0.85 k=5`（选定）** | **88.54** | **81.20** | **47.21** | **20.99** | **36.83** | **50.74** | **64.29** | **64.29** | **52.08** |
| | `d=0.80 k=5` | 88.54 | 77.72 | 45.96 | 21.09 | 30.58 | 44.49 | 56.47 | 64.29 | 51.25 |
| | `d=0.70 k=5` | 88.54 | 78.75 | 50.89 | 21.20 | 30.58 | 50.74 | 65.33 | 64.29 | 48.75 |

##### B. `Jv-q4`（`qwen4-max`，12 题 Java）

| 路由 | 方案 | File@20 | File MRR | Func MRR | Class MRR | Fn@5 | Fn@10 | Fn@20 | Cls@20 | Cls F1 |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `codegen` | `baseline (1.0/0)` | 80.56 | 56.67 | 50.00 | 25.40 | 57.14 | 57.14 | 57.14 | 68.18 | 28.58 |
| | `d=1.0 k=5` | 80.56 | 56.67 | 47.62 | 25.40 | 57.14 | 57.14 | 57.14 | 68.18 | 28.58 |
| | **`d=0.85 k=5`（选定）** | **80.56** | **56.67** | **47.62** | **25.30** | **57.14** | **57.14** | **57.14** | **68.18** | **28.58** |
| | `d=0.80 k=5` | 80.56 | 54.58 | 47.62 | 25.30 | 57.14 | 57.14 | 57.14 | 68.18 | 28.58 |
| | `d=0.70 k=5` | 80.56 | 53.89 | 47.62 | 25.61 | 57.14 | 57.14 | 57.14 | 68.18 | 27.67 |
| `ultra-codegen` | `baseline (1.0/0)` | 80.56 | 44.83 | 39.87 | 8.97 | 57.14 | 57.14 | 71.43 | 54.55 | 16.98 |
| | `d=1.0 k=5` | 80.56 | 44.83 | 39.87 | 8.97 | 57.14 | 57.14 | 71.43 | 54.55 | 16.98 |
| | **`d=0.85 k=5`（选定）** | **80.56** | **43.44** | **37.49** | **9.63** | **57.14** | **57.14** | **71.43** | **63.64** | **26.07** |
| | `d=0.80 k=5` | 80.56 | 43.44 | 37.49 | 9.63 | 57.14 | 57.14 | 71.43 | 63.64 | 26.07 |
| | `d=0.70 k=5` | 80.56 | 43.16 | 37.01 | 9.77 | 42.86 ↓ | 57.14 | 71.43 | 63.64 | 26.07 |

##### C. `Py-q3.7`（16 题 Python）与 `Jv-q3.7`（12 题 Java）回归护栏

| 报告 / 路由 | 方案 | File@20 | File MRR | Func MRR | Class MRR | Fn@5 | Fn@10 | Fn@20 | Cls@20 | Cls F1 |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `Py-q3.7 codegen` | `baseline (1.0/0)` | 80.21 | 70.26 | 30.39 | 40.26 | 27.98 | 36.16 | 47.10 | 53.57 | 38.53 |
| | **`d=0.85 k=5`（选定）** | **80.21** | **70.41** | **30.54** | **40.26** | **27.98** | **36.16** | **47.10** | **53.57** | **38.53** |
| | `d=0.70 k=5` | 82.29 | 70.53 | 30.67 | 40.26 | 26.93 ↓ | 37.72 | 47.10 | 53.57 | 38.53 |
| `Py-q3.7 ultra-codegen` | `baseline` / **`d=0.85 k=5`** | 85.94 | 78.49 | 36.68 | 43.81 | 33.18 | 45.16 | 49.85 | 51.79 | 36.70 |
| `Jv-q3.7 codegen` | `baseline` / **`d=0.85 k=5`** | 84.72 | 56.05 | 34.52 | 20.65 | 42.86 | 57.14 | 57.14 | 50.00 | 19.27 |
| `Jv-q3.7 ultra-codegen` | `baseline` / **`d=0.85 k=5`** | 80.56 | 58.26 | 35.71 | 32.36 | 42.86 | 42.86 | 42.86 | 63.64 | 17.76 |

### 2.3 为何将默认值从 `0.70 / 5.0` 修订为 `0.85 / 5.0`

对比 `d=0.70` 与 `d=0.85`（`pivot = 5.0`），**`0.85 / 5.0` 全面消除了审阅指出的所有 Recall 与 `Fn@5` 回退，同时在 `Py-q4` 上拿到更高的 `File MRR`、`Fn@5` 和 `Cls F1`**：

1. **所有 Recall 指标（`File@20`、`Fn@5`、`Fn@10`、`Fn@20`、`Cls@20`）在 4 份报告 × 4 条路由上全部零回撤**：
   - 彻底消除了 `d=0.70` 的 4 项回退：`Jv-q4 U Fn@5`（`42.86% → 57.14%` 恢复）、`Py-q3.7 CG Fn@5`（`26.93% → 27.98%` 恢复）、`Py-q4 CG Fn@20`（`53.65% → 54.69%` 恢复）、`Jv-q4 CG File MRR`（`53.89% → 56.67%` 恢复）。
2. **`Py-q4` 强模型收益更全面**：
   - `codegen`：`File@20 +3.13pp (92.19%)`、`File/Func/Class MRR +3.85/+4.22/+4.59pp`、`Fn@10 +13.54pp (45.83%)`、`Cls@20 +25.00pp (56.25%)`、`Cls F1 +12.08pp`，全 9 项指标无一负向；
   - `ultra-codegen`：`File@20 +7.81pp (88.54%)`、`File/Func/Class MRR +6.10/+6.97/+2.53pp (81.20% File MRR)`、`Fn@5 +6.77pp (36.83%)`、`Fn@10 +13.02pp (50.74%)`、`Fn@20 +12.50pp (64.29%)`、`Cls@20 +25.00pp (64.29%)`、`Cls F1 +17.50pp (52.08%)`，全 9 项指标全线大涨。
3. **如实披露仅存的 4 项小幅 MRR 波动（全部集中于 `Jv-q4` 且均 `< 2.5pp`）**：
   - `Jv-q4 codegen`：`Func MRR −2.38pp`（`50.00% → 47.62%`），`Class MRR −0.10pp`（`25.40% → 25.30%`）；
   - `Jv-q4 ultra-codegen`：`File MRR −1.39pp`（`44.83% → 43.44%`），`Func MRR −2.38pp`（`39.87% → 37.49%`），同时 `Cls@20 +9.09pp`、`Cls F1 +9.09pp`、`Class MRR +0.66pp`。
   - 相比在 `Py-q4` 获得的 `+25pp Cls@20`、`+12.5~13.5pp Fn@10/20`、`+3.8~7.0pp` 三种 MRR 以及 `Jv-q4 U +9.09pp Cls@20`，这 4 项 `< 2.5pp` 的局部 MRR 权衡明确落在可接受范围内。

---

## 3. 具体设计方案

### 3.1 `project()` 衰减公式与 `fanout` 统一口径

定义受反向扇出衰减保护的依赖边集合：

```python
_BACKWARD_FANOUT_EDGES = frozenset({"calls", "references", "imports"})
```

对 `project(src, ctx, *, edge="in_file", direction="forward", kind=None, include_self=False, min_confidence=0.0)` 中的每个源节点 `source_id`：

1. **`include_self=True` 的源节点自身**：**永远不衰减**（`scale = 1.0`），完整保留 `src.evidence_for(source_id)`。
2. **获取匹配边 `selected`**：
   - `direction == "forward"` → `ctx.edges.out_edges(source_id, kinds=kinds, min_confidence=min_confidence)`；
   - `direction == "backward"` → `ctx.edges.in_edges(source_id, kinds=kinds, min_confidence=min_confidence)`。
3. **统一 `fanout` 计数口径（按 `(source_id, relation.kind)` 统计去重目标节点数）**：
   - 仅在 `direction == "backward"` 且 `(ctx.project_backward_decay < 1.0 or ctx.project_hub_fanout_pivot > 0.0)` 时计算；
   - 在一次遍历 `selected` 中，仅对 `relation.kind in _BACKWARD_FANOUT_EDGES` 的边按 `relation.kind` 分组收集去重后的 `relation.source_id`（即反向投影的去重目标节点数；在 `EdgeKey = (source_id, target_id, kind)` 唯一的标准索引中与该类型入边数一致，自定义重复边存储下亦不会重复计数）；
   - **代数一致性**：因按 `relation.kind` 独立计数，一次混合边调用 `project(a, ctx, edge=("calls", "references"), direction="backward")` 与分别投影再并集 `project(a, ctx, edge="calls", direction="backward") | project(a, ctx, edge="references", direction="backward")` 产生**完全一致的 `fanout` 与 `scale`**；混合 `edge=("contains", "references")` 时，`contains` 边保持 `1.0×`，`references` 边仅按 `references` 去重目标数计算扇出；
   - 注：`fanout` 在 `kind` 过滤之前基于该源节点所有满足 `min_confidence` 的同类型入边计算，体现源节点在代码图中的真实 Hub 扇入度（不因调用方加了 `kind=` 过滤就把一个全局 Hub 伪装成低扇入节点）。
4. **单源节点单边类型传递系数 `scale`**：
   - `direction == "forward"` 或 `relation.kind not in _BACKWARD_FANOUT_EDGES`：`scale = 1.0`。
   - `direction == "backward"` 且 `relation.kind in _BACKWARD_FANOUT_EDGES`：
     $$\text{hub\_scale} = \begin{cases} \dfrac{1}{\sqrt{\text{fanout} / \text{pivot}}}, & \text{pivot} > 0 \text{ 且 } \text{fanout} > \text{pivot} \\ 1.0, & \text{其他} \end{cases}$$
     $$\text{scale} = \text{ctx.project\_backward\_decay} \times \text{hub\_scale}$$
5. **证据缩放与正确不变量**：
   - `scale == 1.0` 时走零拷贝快路径，直接复用 `src_ev`；
   - `scale < 1.0` 时，对 `src_ev.unit_hits` 中每条 `UnitHit` 同比例缩放 `score` 与 `term_weights`（`hit.score * scale`、`(tok, w * scale)`），`verdicts` 保持原样，新追加的 `graph_hit` 仍为 `score = 0.0`；
   - **语义边界（明确不变量）**：衰减与 Hub 阻尼**仅限制单次反向依赖传播的贡献上限**（避免无自身独立证据的纯调用方凭空与锚点平齐或淹没 Top 20），**不保证也不通过硬封顶强制最终节点总分低于源锚点**——若调用方本身具备独立的强词项命中，叠加衰减后的传播分后超过纯锚点属于合理行为；同理，同 `unit` 汇合时取 `max` 只保证取较强路径值，不强制直接命中必胜。

### 3.2 同源结构证据的合并契约（`codesense/ql/frag.py`）

为解决“同一条结构证据（如 `coherence` / `boost`）经未衰减路径（`0.20`）和衰减路径（`0.14`）汇合后，因 `UnitHit.score` 不同无法被 `Evidence.merge()` 精确去重，进而在 `Evidence.score_channels()` 中被错误累加为 `0.34`”的问题，明确以下局部契约：

- `codesense/ql/operators/select.py` 的 `boost()` / `cohere()` 通道名在其输入 Frag 已有通道范围内避重（如 `boost:label`、`boost:label#2`、`coherence`、`coherence#2`），并非跨独立分支的全局来源标识；
- 在同一节点的 `Evidence.unit_hits` 中，具有**相同签名 `(hit.unit, hit.signal, hit.detail, hit.field)`** 的结构命中按同一逻辑见证处理。这是计分契约，不证明真实来源相同；不同成员或独立分支产生相同签名、再投影到同一宿主时，也取最大值；
- 在 `Evidence.score_channels()` 中，结构通道按 `(hit.unit, hit.signal, hit.detail, hit.field)` **取 `max(score)`**，再按 `hit.unit` 汇总（保留同一 `unit` 内不同 `detail`/`field` 或不同 `unit` 通道之间的正常累加）。
- **效果**：
  - 同一条 `coherence`（`0.20` 与缩放后的 `0.14`）汇合后得 **`0.20`**，绝不膨胀为 `0.34`；
  - 不同 `unit` 通道名或不同 `signal/detail/field` 的结构贡献仍累加；需要保留独立来源累加时，使用不同的通道/label；本期不引入来源 ID；
  - `Evidence` 保持 append-only 与可序列化，不做全局重构。

### 3.3 参数注入、范围校验与 `script_replay` 对齐

在 `codesense/ql/context.py` 的 `EvalContext` 上新增两个查询期可消融参数：

| 字段名 | 类型 | 默认值 | 合法范围 | 还原旧行为 |
|---|---|---:|---|---|
| `project_backward_decay` | `float` | `0.85` | 有限非 bool 数值，且 `0.0 < value <= 1.0` | `1.0` |
| `project_hub_fanout_pivot` | `float` | `5.0` | 有限非 bool 数值，且 `value >= 0.0`（`0.0` 关闭 Hub 阻尼） | `0.0` |

两处入口落实**完全一致的校验逻辑**：
1. `EvalContext.__post_init__`：拒绝 `bool`、非有限数值（`NaN`/`Inf`）、`project_backward_decay <= 0` 或 `> 1`、`project_hub_fanout_pivot < 0`；
2. `evaluation/script_replay.py::_validate_context_overrides`：将两字段加入 `weights` 白名单，并显式校验 `0 < project_backward_decay <= 1` 与 `project_hub_fanout_pivot >= 0`（不能仅扩充键名白名单而漏掉 `> 0` / `<= 1` 边界校验），同时 `export_debug_scripts` 自动恢复对应覆盖值。

**脚本签名与白名单不变**：`project(...)` 公开签名不增加新参数，LLM 无需改变脚本写法，现有报告脚本零改动即可受益。

### 3.4 性能与时间复杂度

- **零额外图查询**：`targets_by_kind` 直接在已取出的 `selected` 列表上一次遍历完成，`O(len(selected))`；
- **按 `(source_id, relation.kind)` 惰性缓存缩放证据**：对每个源节点的每种受阻尼边，`_scale_evidence(src_ev, scale)` 最多构造**一次**并复用到该源节点下的全部同类型入边，避免为高扇入 Hub（如 22–100 条入边）重复分配 `UnitHit` 元组；
- 当 `direction == "forward"` 或关闭开关（`decay == 1.0 and pivot == 0.0`）时走 `O(1)` 零拷贝快路径。

### 3.5 `planned` 与索引/Prompt 兼容性

- `planned` 的 `plan.py`、`relation_endpoints.py` 与 `emit.py` 共用 `codesense.ql.operators.project` 和同一 `EvalContext`，天然保持 `Plan` 与发射脚本等价；固定 `understanding` 实测 4 份报告均 0.00pp 零漂移；
- 不改动索引格式，无需重建缓存索引；本期不改 `codegen.py` / `brief.py` Prompt，保持单变量可归因。

---

## 4. 验收标准与测试清单

### 4.1 单元测试
1. **`project()` 衰减与混合边契约**（`tests/unit/ql/test_project.py` 或相关算子测试）：
   - `direction="backward"` + `calls`/`references`/`imports`：`fanout <= pivot` 时按 `decay` 精确缩放 `score` 与 `term_weights`；`fanout > pivot` 时按 `decay / sqrt(fanout / pivot)` 缩放；
   - `include_self=True` 源节点自身保持 `1.0×`；`in_file`、`contains`（正向与反向）、`implements`/`extends`/`overrides` 及所有 `direction="forward"` 边保持 `1.0×`；
   - **混合边与代数一致性测试**：
     - `project(a, ctx, edge=("calls", "references"), direction="backward")` 与 `project(a, ctx, edge="calls", direction="backward") | project(a, ctx, edge="references", direction="backward")` 分数严格一致；
     - `project(a, ctx, edge=("contains", "references"), direction="backward")` 中 `contains` 边保持 `1.0×`，`references` 边只按 `references` 去重目标数算扇出；
   - 重复同目标多条边存储下 `fanout` 按去重目标数计；
   - 关闭开关（`1.0 / 0.0`）精确还原旧行为；
   - `EvalContext` 非法边界值（`decay=0`、`-0.1`、`1.1`、`True`、`nan`、`inf`；`pivot=-1`、`True`、`nan`）均抛 `ValueError`。
2. **同源结构证据合并测试**（`tests/unit/ql/test_frag.py` / `test_select.py`）：
   - 构造分叉汇合反例：同一 `coherence` / `boost` 见证以 `0.20` 和经 `project` 衰减后的 `0.14` 合并到同一节点，验证最终结构通道分严格为 `0.20`（绝非 `0.34`）；
   - 验证两次独立的 `boost` / `cohere`（不同 `unit` 通道）仍正常累加。
3. **隔离、等价性与离线重放测试**：
   - `tests/contract/test_ql_isolation.py` 通过（`codesense/ql/` 纯标准库）；
   - `tests/unit/ql/compile/test_emit.py` 通过（`planned` 计划执行与发射脚本在反向 `project` 上严格等价）；
   - `tests/unit/evaluation/test_script_replay.py` 覆盖 `project_backward_decay`（含 `<=0` / `>1` 拒绝）与 `project_hub_fanout_pivot`（含 `<0` 拒绝）的校验、重放和导出恢复。

### 4.2 离线回归验收红线（以 `outputs/replay/project-damping-verification-2026-12-07.json` 为基准）

- **关闭开关（`project_backward_decay=1.0, project_hub_fanout_pivot=0.0`）**：4 份报告 × 4 条路由全部 **0.00pp 零漂移**；
- **默认参数（`0.85 / 5.0`）**：
  - `lexical`（4 份报告）与 `planned`（4 份报告固定 `understanding`）：全部 9 项指标 **0.00pp 零漂移**；
  - 全部 4 份报告 × `codegen` / `ultra-codegen` 的 **@5/@10/@20 召回（`File@20`、`Fn@5`、`Fn@10`、`Fn@20`、`Cls@20`）零回撤（`≥ 0.00pp`）**；
  - `Py-q4` 核心收益达标：`codegen Cls@20 ≥ +20pp`、`Fn@10 ≥ +10pp`；`ultra-codegen Cls@20 ≥ +20pp`、`Fn@20 ≥ +10pp`、`File@20 ≥ +5pp`、`File MRR ≥ +5pp`、`Fn@5 ≥ +5pp`；
  - `Jv-q4` 核心收益与 MRR 容忍红线：`ultra-codegen Cls@20 ≥ +8pp`、`Fn@20` 不下降；`File MRR` 回撤 `≤ 2.0pp`，`Func MRR` 回撤 `≤ 3.0pp`，`Class MRR` 回撤 `≤ 0.5pp`；
  - `Py-q3.7` 与 `Jv-q3.7` 全部 9 项指标零回撤（`≥ 0.00pp`）；
- **工程质量门禁**：`ruff check .`、`ruff format --check .` 与目标及回归 `pytest` 全绿。
