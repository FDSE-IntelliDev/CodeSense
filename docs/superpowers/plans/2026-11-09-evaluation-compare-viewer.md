# Evaluation Compare Viewer Implementation Plan

> 用户已批准轻量方案并要求直接实现；当前会话inline execution，测试先行，完成后统一审查。无commit/push授权。

**执行记录：** 已实施；新增读取/对齐测试先RED后GREEN，页面用Node DOM fixture和本地HTTP验证，已有viewer保持兼容。只读审查发现的缺gold、未知计时口径、缺count三项均有复现测试并已修复。当前实际两份报告12条query对齐、共48行结果，均满足可比条件。ruff/format通过；最新默认pytest为1141 passed、1项已有CodeGraph超时/stdout偶发失败、43 slow deselected。没有运行真实LLM、修改报告或commit/push；未做像素级浏览器验收。

**Goal:** 按query并排查看多个已有评估报告的指标和检索详情。
**Architecture:** 独立comparison adapter/page，复用read_evaluation_report和LiveEvaluationViewer；旧页面默认不变。
**Tech Stack:** Python标准库、现有HTTP/SSE、原生JS/CSS、pytest、Node DOM fixture。
**Spec:** [design](../specs/2026-11-09-evaluation-compare-viewer-design.md)

## Global Constraints

- 保留dirty工作区，不改报告、索引、搜索或计分，不调用LLM；仅用conda codesearch运行测试。
- REPORTS/PORT为用户批准的手动参数；业务函数接收参数，无导入期IO或起服务。
- query_id对齐；缺失不当零；不一致不高亮优劣；旧字段不伪造。

## Review Focus

1. 报告重排/部分覆盖不能错位；query_id缺失/重复拒绝。
2. metadata/gold不一致仍展示，但不高亮。
3. error/skipped/missing/zero/None不能混为零分。
4. 多route和多report标签不冲突，primary与最终指标不混淆。
5. 不可信query/path/script以文本渲染，旧viewer和直接运行入口不退化。

## Task 1: 对齐和兼容接口

Files: evaluation/evaluation_compare_viewer.py, evaluation/evaluation_viewer.py, evaluation/live_results.py; tests/unit/evaluation/test_evaluation_compare_viewer.py。

- [x] 写测试并运行RED：乱序/并集/同名route；重复/缺ID；不一致；四种非正常状态；metadata保留。
- [x] 实现 `read_comparison_reports(reports: Mapping[str, Path]) -> dict[str, object]`；线性构建ID索引，保留各报告evaluation；不重算分数。
- [x] reader保留base_commit与config；LiveEvaluationViewer.start新增可选page参数，默认页不变。
- [x] 针对性GREEN。

## Task 2: 页面、服务与交付

Files: 同上新模块，evaluation/README.md, CHANGELOG.md；新增测试。

- [x] 写DOM渲染和HTTP服务测试，观察RED。
- [x] 实现 `comparison_page() -> str` 和 `start_comparison_viewer(reports, *, port=8768)`；原始指标、加分、多K、折叠详情、未评测/警告、安全文本。
- [x] 配置默认REPORTS、PORT，main只打印访问地址并阻塞到Ctrl+C。
- [x] 用当前两份12-query报告只读smoke；ruff check .、ruff format --check .、默认pytest。不要清空addopts以免选中真实LLM slow用例。
- [x] 一次统一只读审查，报告基线失败与未验证视觉项。保留工作区，不commit/push。
