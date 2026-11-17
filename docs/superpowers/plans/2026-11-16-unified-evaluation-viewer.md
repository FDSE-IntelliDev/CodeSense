# Unified Evaluation Viewer Implementation Plan

> 用户已确认设计和runtime要求，inline execution；TDD后统一审查，不提交或推送。

**Goal:** 一个入口完成目录选报告、单结果查看和多结果对比。
**Architecture:** ReportCatalog负责只读发现/稳定读取；共享适配函数将已读snapshot对齐；独立localhost API，页面复用单双渲染器，runtime单一实现。旧调用接口不变。
**Tech Stack:** Python标准库HTTP/JSON、原生JS/CSS、pytest、Node DOM。
**Spec:** [design](../specs/2026-11-16-unified-evaluation-viewer-design.md)

## Global Constraints

- 当前dirty dev原地增量修改，保留Claude等已有工作；无LLM、评分、索引、报告写入、自动浏览器或Git操作。
- 端口/ROOTS从入口注入；默认8767、三个用户指定目录。比较继续拒绝不唯一query_id；旧单模式仍可查看。
- metadata/gold/耗时/None等保护不退化，runtime总量不估算。

## Review Focus

1. 相同文件名、目录增删、JSON写入中，不能错配/丢上次结果。
2. ID只能读取获准目录中的普通文件，refresh后或load时换成符号链接也拒绝。
3. 竞态旧请求不能覆盖新选择；比较至少两份文件而非两个routes。
4. 缺runtime字段/Total Tokens/费用不能补零或推算，失败运行仍展示已记录成本。
5. 新共享渲染必须保留单报告摘要和Claude详情，旧API/实时SSE不被离线加载状态干扰。

## Task 1: 目录和已读报告适配

Files: evaluation/viewer_catalog.py（新）；evaluation/evaluation_viewer.py纯normalise函数；evaluation/evaluation_compare_viewer.py新增compare_snapshots；tests/unit/evaluation/test_viewer_catalog.py（新）。

- [x] 添加发现、缓存、刷新、选取、损坏/删除、ID/符号链接、legacy单模式测试，运行RED。
- [x] 实现ReportCatalog(roots)、refresh()、load(ids,mode)，使用opaque IDs和稳定读取，只缓存摘要。compare_snapshots(reports,sources)不重新读盘。
- [x] GREEN；记录完成。

## Task 2: 共享组件与runtime

Files: evaluation/viewer_runtime.py（新）、evaluation/viewer_page.py（新）；live_results.py和evaluation_compare_viewer.py增加connect=False组件模式；tests/unit/evaluation/test_unified_viewer_page.py（新）。

- [x] runtime完整/缺字段/失败成本、组件无SSE、完整单模式与多模式、请求竞态的Node测试RED。
- [x] 共享runtime表/原始详情；可信模板通过HTMLParser提取脚本/CSS并放入独立JS闭包（无iframe、不复制渲染器）；目录与模式控制fetch API。
- [x] GREEN并回归原页面测试。

## Task 3: 服务、兼容入口、文档和验收

Files: evaluation/viewer_server.py（新）；两个入口main包装；evaluation/README.md、CHANGELOG.md；tests/unit/evaluation/test_viewer_server.py（新）。

- [x] HTTP目录/选择/坏请求/缺失报告/localhost访问及入口包装RED。
- [x] API仅允许GET reports和POST load，不接受磁盘路径；独立server生命周期；原start_*接口和实时server不变。
- [x] 相关和默认测试、ruff/format；三目录实际只读smoke，一次fresh-context审查；记录边界，不重跑真实评估或改产物。

## 最终验收（2026-11-16）

- 定向回归 60 项通过，含真实 JS DOM、HTTP、目录/稳定读取和原 SSE/预载 API。
- `ruff check .`、`ruff format --check .`、`git diff --check` 通过。
- 默认 `pytest`：1221 passed、45 deselected、1 failed；失败仍为修改前已存在的 CodeGraph `test_timeout_kills_child_and_keeps_partial_output`（0.3s 内尚未输出 partial），本轮不扩大范围修改它。
- 本地三目录只读发现并加载 13 份报告，metadata warm refresh 不重读内容。
- 独立审查的两项 P2（渲染失败丢旧页面、单模式遗漏 script）已通过回滚和文本 script 折叠修复，新增回归覆盖。
- 未打开浏览器做像素级验收；未调用真实模型或重跑 benchmark；无 commit/push，用户已有 dirty 内容保留。
