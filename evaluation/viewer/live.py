"""A dependency-free local viewer for incremental evaluation results."""

# ruff: noqa: E501 -- embedded HTML/CSS/JS is clearer without Python wrapping.

from __future__ import annotations

import copy
import json
import queue
import threading
from collections.abc import Mapping
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar

from .runtime import runtime_script
from .understanding import understanding_script

__all__ = ["LiveEvaluationViewer", "LiveResultStore", "viewer_page"]

Event = tuple[str, dict[str, object]]
Subscriber = queue.Queue[Event]


class LiveResultStore:
    """Thread-safe run state and fan-out queues for browser subscribers."""

    def __init__(self, meta: Mapping[str, object] | None = None) -> None:
        self._meta = copy.deepcopy(dict(meta or {}))
        self._records: list[dict[str, object]] = []
        self._summary: dict[str, object] | None = None
        self._subscribers: set[Subscriber] = set()
        self._lock = threading.Lock()
        self._closed = False

    def publish(self, record: Mapping[str, object]) -> None:
        """Append one completed query and notify current subscribers."""
        payload = copy.deepcopy(dict(record))
        with self._lock:
            if self._closed:
                return
            self._records.append(payload)
            subscribers = tuple(self._subscribers)
        for subscriber in subscribers:
            subscriber.put(("query", copy.deepcopy(payload)))

    def finish(self, summary: Mapping[str, object]) -> None:
        """Store and publish the final route summary without closing the page."""
        payload = copy.deepcopy(dict(summary))
        with self._lock:
            if self._closed:
                return
            self._summary = payload
            subscribers = tuple(self._subscribers)
        for subscriber in subscribers:
            subscriber.put(("summary", copy.deepcopy(payload)))

    def snapshot(self) -> dict[str, object]:
        """Return an isolated JSON-compatible view of the current run."""
        with self._lock:
            return self._snapshot_locked()

    def subscribe(self) -> tuple[Subscriber, dict[str, object]]:
        """Register first, then capture state under the same lock.

        The caller sends this snapshot before consuming its queue, so a query
        cannot fall into the gap between an HTTP snapshot and SSE subscription.
        """
        subscriber: Subscriber = queue.Queue()
        with self._lock:
            self._subscribers.add(subscriber)
            snapshot = self._snapshot_locked()
            if self._closed:
                subscriber.put(("close", {}))
        return subscriber, snapshot

    def unsubscribe(self, subscriber: Subscriber) -> None:
        """Remove a disconnected browser without affecting publishers."""
        with self._lock:
            self._subscribers.discard(subscriber)

    def close(self) -> None:
        """Wake all SSE handlers so the owning HTTP server can stop."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            subscribers = tuple(self._subscribers)
            self._subscribers.clear()
        for subscriber in subscribers:
            subscriber.put(("close", {}))

    def _snapshot_locked(self) -> dict[str, object]:
        return copy.deepcopy(
            {
                "meta": self._meta,
                "records": self._records,
                "summary": self._summary,
            }
        )


def viewer_page(*, connect: bool = True) -> str:
    """Return the data-independent single-page live evaluation UI."""
    page = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>CodeSense Live Evaluation</title>
  <style>
    :root { color-scheme:light; --ink:#182230; --muted:#667085; --line:#dbe2ea;
      --paper:#fff; --wash:#f5f7fa; --blue:#175cd3; --green:#067647; --green-bg:#ecfdf3;
      --red:#b42318; --red-bg:#fef3f2; --gray:#475467; --gray-bg:#f2f4f7;
      --amber:#b54708; --amber-bg:#fffaeb; --purple:#6941c6; --purple-bg:#f4f3ff; }
    * { box-sizing:border-box; }
    body { margin:0; color:var(--ink); background:var(--wash);
      font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }
    header { position:sticky; top:0; z-index:2; display:flex; justify-content:space-between;
      gap:20px; padding:18px 28px; color:#fff; background:#101828; box-shadow:0 3px 12px #10182833; }
    h1 { margin:0; font-size:21px; } header p { margin:3px 0 0; color:#d0d5dd; }
    #connection { align-self:center; padding:5px 10px; border-radius:999px; background:#344054; }
    main { max-width:1500px; margin:auto; padding:22px; }
    #summary { display:none; margin-bottom:18px; padding:16px; border:1px solid #b2ccff;
      border-radius:12px; background:#eff4ff; }
    .card { margin-bottom:20px; border:1px solid var(--line); border-radius:14px;
      background:var(--paper); box-shadow:0 6px 20px #1018280d; overflow:hidden; }
    .card-head { padding:17px 20px; border-bottom:1px solid var(--line); background:#fcfcfd; }
    .eyebrow { color:var(--muted); font-size:12px; overflow-wrap:anywhere; }
    .card h2 { margin:5px 0 0; font-size:18px; }
    .answers { padding:14px 20px; border-bottom:1px solid var(--line); }
    .answers h3,.route h3 { margin:0 0 9px; font-size:14px; }
    .routes { display:grid; grid-template-columns:repeat(auto-fit,minmax(330px,1fr)); }
    .route { min-width:0; padding:17px 20px; border-right:1px solid var(--line); }
    .route:last-child { border-right:0; }
    .route-meta { color:var(--muted); font-size:12px; }
    .metrics { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:7px; margin:12px 0; }
    .metric { padding:8px 9px; border-radius:8px; background:#f8fafc; }
    .metric b { display:block; font-size:16px; }
    .block-title { margin:14px 0 7px; color:var(--muted); font-size:11px;
      font-weight:700; text-transform:uppercase; }
    .row { margin:5px 0; padding:7px 9px; border-radius:7px; overflow-wrap:anywhere; }
    .matched { color:var(--green); background:var(--green-bg); }
    .missed { color:var(--red); background:var(--red-bg); }
    .candidate { color:var(--amber); background:var(--amber-bg); }
    .trace-answer { color:var(--purple); background:var(--purple-bg); }
    .extra { color:var(--gray); background:var(--gray-bg); }
    .neutral { color:var(--gray); background:#f8fafc; }
    .error { color:var(--red); white-space:pre-wrap; }
    .empty { color:var(--muted); font-style:italic; }
    #legend { margin-bottom:18px; padding:16px; border:1px solid var(--line);
      border-radius:12px; background:var(--paper); }
    .legend-group + .legend-group { margin-top:12px; }
    .legend-heading { margin-bottom:7px; font-size:12px; font-weight:700; color:var(--ink); }
    code { font:12px ui-monospace,SFMono-Regular,Menlo,monospace; }
    .ranked { border-collapse:collapse; width:100%; margin:10px 0; font-size:12px; }
    .ranked th,.ranked td { padding:5px; text-align:left; border-bottom:1px solid var(--line); }
    details { margin:12px 0; } summary { cursor:pointer; font-weight:600; }
    @media(max-width:760px) { header { position:static; display:block; } #connection { display:inline-block;
      margin-top:9px; } main { padding:12px; } .routes { display:block; } .route { border-right:0;
      border-bottom:1px solid var(--line); } }
  </style>
</head>
<body>
  <header><div><h1>CodeSense Live Evaluation</h1><p id="progress">等待评测结果</p></div>
    <div id="connection">连接中</div></header>
  <main><section id="legend">
      <div class="block-title">图例说明</div>
      <div class="legend-group">
        <div class="legend-heading">Search hits：每条搜索结果按其命中的答案类型着色</div>
        <div class="row matched">绿色 · gold_hit：命中该 query 的主标准答案（answer 字段）</div>
        <div class="row trace-answer">紫色 · trace_answer_hit：命中 trace 的最终答案（加分项，不属于主答案）</div>
        <div class="row candidate">黄色 · candidate_hit：命中候选答案（candidate_answers，弱相关加分项）</div>
        <div class="row extra">灰色 · extra：搜到但不属于任何答案，即多余结果</div>
      </div>
      <div class="legend-group">
        <div class="legend-heading">Answer diff：只展示 gold_answer，逐条标注是否被搜到</div>
        <div class="row matched">绿色 · matched：这条 gold 被搜索命中</div>
        <div class="row missed">红色 · missed：这条 gold 没被搜到（漏召回）</div>
      </div>
      <div class="legend-group">
        <div class="legend-heading">答案类型：gold / trace_answer / candidate 分别是什么</div>
        <div class="row matched">gold_answer（answer）：这条 query 自身的检索答案——搜索结果中后续 trace 确实打开/搜索/编辑过（有 usage evidence）的生产 Java 位置，是评分的主目标（强标注）。</div>
        <div class="row trace-answer">trace_answer：整个 issue 修复任务的最终答案——Agent 最终回答里可确定的代码定位，同一 trace 的多条 query 共享；作为加分项，不计入新增/删除/测试文件。</div>
        <div class="row candidate">candidate_answer：同一次搜索返回、但后续未观察到被使用的弱标注候选——弱监督、未确认相关，不是负例，与 gold 互斥。</div>
      </div>
    </section><section id="summary"></section><section id="records"></section></main>
  <script>
    __RUNTIME_SCRIPT__
    __UNDERSTANDING_SCRIPT__
    const seen = new Set();
    let routeOrder = [];
    let summaryMeta = {};

    function element(tag, className, text) {
      const node = document.createElement(tag);
      if (className) node.className = className;
      if (text !== undefined) node.textContent = String(text);
      return node;
    }

    function sequence(value) { return Array.isArray(value) ? value : []; }
    function mapping(value) { return value && typeof value === 'object' ? value : {}; }
    function metric(value) { return typeof value === 'number' ? value.toFixed(3) : '—'; }
    function metricValue(values, key) {
      // Legacy MRR records file relevance only; never copy it into symbol MRR.
      return values[key] ?? (key === 'file_mrr' ? values.mrr : undefined);
    }
    function functionName(value) {
      return String(value || '').trim().split('(', 1)[0].split('.').pop();
    }
    function goldPairKey(value) {
      return String(value.file || '') + '\u0000' + functionName(value.function);
    }
    function classPairKey(value) {
      return String(value.file || '') + '\u0000' + String(value.class || '');
    }
    function hitPairKey(value) {
      return String(value.file || '') + '\u0000' + functionName(value.name);
    }

    function appendRows(parent, rows, emptyText) {
      if (!rows.length) parent.append(element('div', 'empty', emptyText));
      rows.forEach(row => parent.append(row));
    }

    function answerRows(values) {
      const rows = [];
      sequence(values).forEach(answer => {
        const file = String(answer.file || 'unknown file');
        rows.push(element('div', 'row neutral', file));
        sequence(answer.functions).forEach(name => rows.push(element('div', 'row neutral', file + ' :: ' + name)));
        sequence(answer.classes).forEach(name => rows.push(element('div', 'row neutral', file + ' :: class ' + name)));
      });
      return rows;
    }

    function rawAnswers(evaluation) { return answerRows(evaluation.answer); }
    function rawTraceAnswers(evaluation) { return answerRows(evaluation.trace_answer); }

    function goldDiff(metrics) {
      const rows = [];
      const matchedFiles = new Set(sequence(metrics.matched_files).map(String));
      const matchedFunctions = new Set(sequence(metrics.matched_functions).map(goldPairKey));
      const matchedClasses = new Set(sequence(metrics.matched_classes).map(classPairKey));
      sequence(metrics.gold_files).forEach(file => {
        const name = String(file);
        rows.push(element('div', 'row ' + (matchedFiles.has(name) ? 'matched' : 'missed'), name));
      });
      sequence(metrics.gold_functions).forEach(item => {
        const name = String(item.file || '') + ' :: ' + String(item.function || '');
        rows.push(element('div', 'row ' + (matchedFunctions.has(goldPairKey(item)) ? 'matched' : 'missed'), name));
      });
      sequence(metrics.gold_classes).forEach(item => {
        const name = String(item.file || '') + ' :: class ' + String(item.class || '');
        rows.push(element('div', 'row ' + (matchedClasses.has(classPairKey(item)) ? 'matched' : 'missed'), name));
      });
      return rows;
    }

    function traceAnswerDiff(metrics) {
      return goldDiff({
        gold_files: metrics.files,
        gold_functions: metrics.functions,
        gold_classes: metrics.classes,
        matched_files: metrics.matched_files,
        matched_functions: metrics.matched_functions,
        matched_classes: metrics.matched_classes,
      });
    }

    function hitRows(routeResult) {
      return sequence(routeResult.hits).map(hit => {
        const location = String(hit.file || '') + ':' + String(hit.line || 0);
        const hitStatus = String(hit.label || 'unlabeled_hit');
        const label = '#' + String(hit.rank || 0) + ' ' + String(hit.kind || '') + ' ' +
          String(hit.name || '') + ' — ' + location + ' · ' + metric(hit.score) +
          ' · ' + hitStatus + (hit.source ? ' · ' + String(hit.source) : '');
        const className = hitStatus === 'gold_hit' ? 'matched' :
          hitStatus === 'trace_answer_hit' ? 'trace-answer' :
          hitStatus === 'candidate_hit' ? 'candidate' : 'extra';
        const row = element('div', 'row ' + className, label);
        if (hit.why) row.append(element('div', 'route-meta', hit.why));
        return row;
      });
    }

    function renderMetrics(parent, metrics) {
      const grid = element('div', 'metrics');
      [['Observed file precision','observed_file_precision'],['File recall','file_recall'],
       ['File F1','file_f1'],
       ['File MRR','file_mrr'],['Func MRR','function_mrr'],['Cls MRR','class_mrr'],
       ['First file rank','first_gold_rank'],
       ['Function precision','function_precision'],['Function recall','function_recall'],
       ['Function F1','function_f1'],
       ['Class precision','class_precision'],['Class recall','class_recall'],['Class F1','class_f1']]
        .forEach(([label, key]) => {
          const item = element('div', 'metric', label);
          item.append(element('b', '', metric(metricValue(metrics,key))));
          grid.append(item);
        });
      parent.append(grid);
    }

    function renderAtK(parent, metrics, title) {
      const entries = Object.entries(mapping(metrics.at_k)).sort((a,b) => Number(a[0]) - Number(b[0]));
      if (!entries.length) return;
      parent.append(element('div', 'block-title', title + ' · K 按代码元素计数'));
      const table = element('table', 'ranked');
      const header = element('tr');
      ['K','File Recall','Function Recall','Class Recall','File MRR','Func MRR','Cls MRR',
       '有效 query (file/function/class)'].forEach(
        text => header.append(element('th', '', text)));
      table.append(header);
      entries.forEach(([k, raw]) => {
        const values = mapping(raw);
        const row = element('tr');
        row.append(element('td', '', k));
        ['file_recall','function_recall','class_recall','file_mrr','function_mrr','class_mrr'].forEach(
          key => row.append(element('td', '', metric(metricValue(values,key)))));
        row.append(element('td', '', values.queries === undefined ? '—' :
          [values.queries,values.function_queries,values.class_queries].join('/')));
        table.append(row);
      });
      parent.append(table);
    }

    function renderPrimary(parent, primary) {
      if (!Object.keys(primary).length) return;
      const details = element('details');
      details.append(element('summary', '', '补齐前 primary'));
      const metrics = mapping(primary.metrics || primary);
      renderMetrics(details, metrics);
      renderAtK(details, metrics, 'Primary query answer');
      renderMetrics(details, mapping(metrics.query_plus_trace_answer));
      renderAtK(details, mapping(metrics.query_plus_trace_answer), 'Primary query + trace answer');
      if (Array.isArray(primary.hits)) appendRows(details, hitRows(primary), '没有原始结果');
      parent.append(details);
    }

    function renderRoute(evaluation, routeName, rawResult) {
      const routeResult = mapping(rawResult);
      const metrics = mapping(routeResult.metrics);
      const section = element('section', 'route');
      section.append(element('h3', '', routeName));
      const actual = routeResult.actual_route ? 'actual: ' + routeResult.actual_route : 'not completed';
      section.append(element('div', 'route-meta', actual + ' · ' + metric(routeResult.elapsed) + 's'));
      const stats = mapping(routeResult.retrieval_stats);
      if (Object.keys(stats).length) {
        section.append(element('div', 'route-meta', '返回 ' + stats.returned_count + ' / 请求 ' +
          stats.requested_limit + ' · 不同文件 ' + stats.unique_file_count +
          (stats.underfilled ? ' · 未填满预算' : '')));
        if (routeResult.primary) section.append(element('div', 'route-meta', '原始 ' +
          stats.primary_returned_count + ' + lexical 补齐 ' + stats.backfill_count));
      }
      const supplementation = mapping(routeResult.supplementation);
      if (supplementation.attempted) section.append(element('div', 'route-meta',
        'Lexical 补齐为近似结果，未验证原脚本关系' +
        (supplementation.error ? ' · ' + String(supplementation.error) : '')));
      if (routeResult.error) section.append(element('div', 'error', routeResult.error));
      appendRuntime(section, routeResult, routeName);
      appendUnderstanding(section, routeResult.understanding);
      section.append(element('div', 'block-title', 'Query answer metrics'));
      renderMetrics(section, metrics);
      renderAtK(section, metrics, 'Query answer');
      section.append(element('div', 'block-title', 'Query + trace answer metrics'));
      renderMetrics(section, mapping(metrics.query_plus_trace_answer));
      renderAtK(section, mapping(metrics.query_plus_trace_answer), 'Query + trace answer');
      renderPrimary(section, mapping(routeResult.primary));
      section.append(element('div', 'block-title', 'Query answer diff'));
      appendRows(section, Object.keys(metrics).length ? goldDiff(metrics) : rawAnswers(evaluation), '没有标准答案');
      section.append(element('div', 'block-title', 'Trace answer diff'));
      appendRows(section, Object.keys(mapping(metrics.trace_answer)).length ?
        traceAnswerDiff(mapping(metrics.trace_answer)) : rawTraceAnswers(evaluation), '没有 trace answer');
      section.append(element('div', 'block-title', 'Search hits'));
      appendRows(section, hitRows(routeResult), '没有搜索结果');
      if (routeResult.script) {
        const script = element('details');
        script.append(element('summary', '', 'Script'), element('pre', '', routeResult.script));
        section.append(script);
      }
      return section;
    }

    function renderRecord(record) {
      if (!record || seen.has(record.key)) return;
      seen.add(record.key);
      const evaluation = mapping(record.evaluation);
      const card = element('article', 'card');
      const head = element('div', 'card-head');
      head.append(element('div', 'eyebrow', String(record.repo || '') + ' · ' +
        String(record.instance_id || '') + ' · query ' + String(record.key || '')));
      head.append(element('h2', '', evaluation.query || '(empty query)'));
      card.append(head);
      const answers = element('section', 'answers');
      answers.append(element('h3', '', 'Query answers'));
      appendRows(answers, rawAnswers(evaluation), '没有标准答案');
      answers.append(element('h3', '', 'Trace answers'));
      appendRows(answers, rawTraceAnswers(evaluation), '没有 trace answer');
      answers.append(element('h3', '', 'Candidate answers'));
      appendRows(answers, answerRows(evaluation.candidate_answers), '没有候选答案');
      card.append(answers);
      const routes = element('div', 'routes');
      const values = mapping(evaluation.routes);
      // Preserve configured order without hiding a new route in an SSE event
      // or a report whose metadata still lists only the older strategies.
      const names = [...new Set([...routeOrder, ...Object.keys(values)])];
      names.forEach(name => routes.append(renderRoute(evaluation, name, values[name])));
      card.append(routes);
      document.getElementById('records').append(card);
      document.getElementById('progress').textContent = '已完成 ' + seen.size + ' 条 query';
    }

    function renderSummaryOverview(parent, routeSummary, meta) {
      // Use saved aggregates, including their own sample counts. Missing primary
      // data is never replaced with final metrics or fabricated zero scores.
      const entries = Object.entries(routeSummary);
      if (!entries.length) return;
      parent.append(element('div', 'block-title', '本次评估整体效果'));
      parent.append(element('div', 'route-meta',
        'final：最终返回结果；primary：lexical 补齐前的脚本结果。' +
        '两者有效 query 数可能不同；Func/Cls MRR 均值仅包含有对应 gold 的 query。' +
        '离线加载时可按保存的结果补算缺失 MRR；其余缺失指标显示 —。'));
      const wrap = element('div');
      wrap.style.overflowX = 'auto';
      const table = element('table', 'ranked summary-overview');
      const header = element('tr');
      const columns = [
        ['File P','observed_file_precision'],['File Recall','file_recall'],
        ['File F1','file_f1'],['Function P','function_precision'],
        ['Function Recall','function_recall'],['Function F1','function_f1'],
        ['Class P','class_precision'],['Class Recall','class_recall'],
        ['Class F1','class_f1'],['File MRR','file_mrr'],
        ['Func MRR','function_mrr'],['Cls MRR','class_mrr']
      ];
      ['策略','结果','有效 query',...columns.map(column => column[0]),
       '折算 Token（均值）','Tokens / Gold Hit'].forEach(
        title => header.append(element('th', '', title)));
      table.append(header);
      function addRow(route, mode, values, count, recorded) {
        const row = element('tr');
        row.append(element('td', '', route),
          element('td', '', mode + (recorded ? '' : '（未记录）')),
          element('td', '', typeof count === 'number' && Number.isFinite(count) ? count : '—'));
        columns.forEach(([, key]) => row.append(element('td', '', metric(metricValue(values,key) ??
          (key === 'observed_file_precision' ? values.file_precision : undefined)))));
        row.append(tokenUsageCell(mode==='final'?summaryTokenUsage(values):null,{perQueryLabel:' /题'}));
        row.append(mode==='final'?efficiencyCell(values):element('td','','—'));
        table.append(row);
      }
      entries.forEach(([route, raw]) => {
        const data = mapping(raw);
        addRow(route, 'final', data, data.completed, true);
        const primary = mapping(data.primary);
        const recorded = Object.keys(primary).length > 0;
        // Discover other routes dynamically; any future route can supply primary.
        if (route === 'codegen' || route === 'ultra-codegen' || recorded) {
          const metrics = mapping(primary.metrics || primary);
          addRow(route, 'primary', metrics, primary.queries ?? metrics.queries, recorded);
        }
      });
      wrap.append(table);
      parent.append(wrap);
      const costEntries=entries.map(([route,data])=>({name:route,report:'',route,
        family:paretoFamily(route),data,latency_scope:mapping(meta).latency_scope}));
      if(costEntries.length>=2 && costEntries.some(
        e=>mapping(mapping(e.data).token_usage).queries_with_usage>0)){
        parent.append(paretoChart(costEntries));
      }
    }

    function renderSummary(summary, target, meta=summaryMeta) {
      const section = target || document.getElementById('summary');
      section.style.display = 'block';
      section.replaceChildren(element('h2', '', '评测完成'));
      const routeSummary = mapping(summary.routes || summary);
      renderSummaryOverview(section, routeSummary, meta);
      Object.entries(routeSummary).forEach(([route, values]) => {
        const data = mapping(values);
        const augmented = mapping(data.query_plus_trace_answer);
        const traceCoverage = mapping(data.trace_answer_coverage);
        section.append(element('div', '', route + ': ' + String(data.completed || 0) + '/' +
          String(data.queries || 0) + ' completed · observed file P/R/F1 ' +
          metric(data.observed_file_precision) + '/' + metric(data.file_recall) + '/' +
          metric(data.file_f1) +
          ' · File/Func/Cls MRR ' + ['file_mrr','function_mrr','class_mrr']
            .map(key => metric(metricValue(data,key))).join('/')));
        section.append(element('div', 'route-meta', 'query + trace answer P/R/F1 ' +
          metric(augmented.observed_file_precision) + '/' + metric(augmented.file_recall) + '/' +
          metric(augmented.file_f1) +
          ' · File/Func/Cls MRR ' + ['file_mrr','function_mrr','class_mrr']
            .map(key => metric(metricValue(augmented,key))).join('/') +
          ' · trace coverage (' + String(traceCoverage.traces || 0) + ' traces) file/function recall ' +
          metric(traceCoverage.file_recall) + '/' + metric(traceCoverage.function_recall) +
          ' · class recall ' + metric(traceCoverage.class_recall)));
        renderAtK(section, data, route + ' query answer');
        renderAtK(section, augmented, route + ' query + trace answer');
        const stats = mapping(data.retrieval_stats);
        if (Object.keys(stats).length) section.append(element('div', 'route-meta',
          '有效统计 ' + stats.queries + ' queries · 平均返回 ' + metric(stats.mean_returned_count) +
          ' · 原始 ' + metric(stats.mean_primary_returned_count) + ' + lexical ' + metric(stats.mean_backfill_count) +
          ' · 不同文件 ' + metric(stats.mean_unique_file_count) + ' · 预算使用率 ' + metric(stats.mean_fill_ratio) +
          ' · 未填满 ' + stats.underfilled_queries + ' queries'));
        renderPrimary(section, mapping(data.primary));
      });
      sequence(summary.trace_coverage).forEach(trace => {
        const title = 'Trace ' + String(trace.trajectory_id || '') + ' · ' +
          String(trace.repo || '') + ' · ' + String(trace.query_count || 0) + ' queries';
        section.append(element('div', 'block-title', title));
        Object.entries(mapping(trace.routes)).forEach(([route, rawValues]) => {
          const values = mapping(rawValues);
          section.append(element('div', '', route + ': ' + String(values.completed_queries || 0) +
            ' completed · file/function recall ' + metric(values.file_recall) + '/' +
            metric(values.function_recall) + ' · class recall ' + metric(values.class_recall)));
          appendRows(section, goldDiff({
            gold_files: sequence(trace.trace_answer).map(item => item.file),
            gold_functions: sequence(trace.trace_answer).flatMap(item =>
              sequence(item.functions).map(name => ({file:item.file, function:name}))),
            gold_classes: sequence(trace.trace_answer).flatMap(item =>
              sequence(item.classes).map(name => ({file:item.file, class:name}))),
            matched_files: values.matched_files,
            matched_functions: values.matched_functions,
            matched_classes: values.matched_classes,
          }), '没有 trace answer');
        });
      });
    }

    function applySnapshot(snapshot) {
      // Retain the current report's scope for a later SSE summary event; replace
      // it on every snapshot so loading another report cannot reuse stale scope.
      summaryMeta = mapping(snapshot.meta);
      routeOrder = sequence(summaryMeta.routes).map(String);
      sequence(snapshot.records).forEach(renderRecord);
      if (snapshot.summary) renderSummary(snapshot.summary);
    }

    if (__CONNECT__) {
    const connection = document.getElementById('connection');
    const stream = new EventSource('/events');
    stream.addEventListener('open', () => { connection.textContent = '实时连接'; });
    stream.addEventListener('snapshot', event => applySnapshot(JSON.parse(event.data)));
    stream.addEventListener('query', event => renderRecord(JSON.parse(event.data)));
    stream.addEventListener('summary', event => renderSummary(JSON.parse(event.data)));
    stream.addEventListener('close', () => { connection.textContent = '评测进程已结束'; stream.close(); });
    stream.addEventListener('error', () => { connection.textContent = '等待连接'; });
    }
  </script>
</body>
</html>"""
    return (
        page.replace("__RUNTIME_SCRIPT__", runtime_script())
        .replace("__UNDERSTANDING_SCRIPT__", understanding_script())
        .replace("__CONNECT__", str(connect).lower())
    )


class _ViewerServer(ThreadingHTTPServer):
    """A loopback server whose client threads never hold process exit open."""

    daemon_threads = True


def _handler_for(
    store: LiveResultStore,
    *,
    page: str | None = None,
) -> type[BaseHTTPRequestHandler]:
    page = (viewer_page() if page is None else page).encode("utf-8")

    class ViewerHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "CodeSenseLiveViewer/1"

        def do_GET(self) -> None:  # noqa: N802 -- stdlib handler API
            path = self.path.partition("?")[0]
            if path == "/":
                self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", page)
            elif path == "/api/snapshot":
                self._send_json(store.snapshot())
            elif path == "/events":
                self._stream_events()
            else:
                self.send_error(HTTPStatus.NOT_FOUND)

        def _send_json(self, value: Mapping[str, object]) -> None:
            payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
            self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", payload)

        def _send_bytes(self, status: HTTPStatus, content_type: str, payload: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(payload)

        def _stream_events(self) -> None:
            subscriber, snapshot = store.subscribe()
            try:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                self._write_event("snapshot", snapshot)
                while True:
                    try:
                        kind, payload = subscriber.get(timeout=15)
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        continue
                    self._write_event(kind, payload)
                    if kind == "close":
                        return
            except (BrokenPipeError, ConnectionResetError, OSError):
                return
            finally:
                # SSE owns this HTTP/1.1 connection until disconnect/close.
                # Prevent BaseHTTPRequestHandler from parsing another request
                # from a socket the browser has already closed.
                self.close_connection = True
                store.unsubscribe(subscriber)

        def _write_event(self, kind: str, payload: Mapping[str, object]) -> None:
            encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            self.wfile.write(f"event: {kind}\ndata: {encoded}\n\n".encode())
            self.wfile.flush()

        def log_message(self, _format: str, *_args: object) -> None:
            """Keep benchmark output focused on progress and the viewer URL."""

    return ViewerHandler


class LiveEvaluationViewer:
    """Own a loopback HTTP/SSE server and its in-memory result store."""

    HOST: ClassVar[str] = "127.0.0.1"

    def __init__(
        self,
        store: LiveResultStore,
        server: _ViewerServer,
        thread: threading.Thread,
    ) -> None:
        self._store = store
        self._server = server
        self._thread = thread
        self._close_lock = threading.Lock()
        self._closed = False

    @classmethod
    def start(
        cls,
        *,
        port: int = 8765,
        meta: Mapping[str, object] | None = None,
        page: str | None = None,
    ) -> LiveEvaluationViewer:
        """Bind loopback, start the daemon accept thread, and return its owner."""
        store = LiveResultStore(meta)
        server = _ViewerServer((cls.HOST, port), _handler_for(store, page=page))
        thread = threading.Thread(
            target=server.serve_forever,
            name="codesense-live-evaluation-viewer",
            daemon=True,
        )
        try:
            thread.start()
        except Exception:
            server.server_close()
            raise
        return cls(store, server, thread)

    @property
    def url(self) -> str:
        """Loopback URL to print for manual opening."""
        return f"http://{self.HOST}:{self._server.server_address[1]}"

    def publish(self, record: Mapping[str, object]) -> None:
        """Publish one query result without waiting for a browser."""
        self._store.publish(record)

    def finish(self, summary: Mapping[str, object]) -> None:
        """Publish the final aggregate while leaving connected pages intact."""
        self._store.finish(summary)

    def close(self) -> None:
        """Stop owned threads and sockets; safe to call more than once."""
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        self._store.close()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)
