"""Read-only comparison of saved retrieval reports, aligned by query_id."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from .live import LiveEvaluationViewer
from .reports import read_evaluation_report
from .runtime import runtime_script
from .understanding import understanding_script


def _mapping(value: object) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _gold_signature(evaluation: Mapping, field: str) -> tuple[str, ...]:
    """Ignore ordering/provenance while retaining score-relevant existence flags."""
    locations = evaluation.get(field)
    if not isinstance(locations, list):
        return ()
    keys = ("file", "functions", "classes", "file_exist", "function_exist")
    signatures = set()
    for location in locations:
        if not isinstance(location, Mapping):
            continue
        value = {key: location[key] for key in keys if key in location}
        value["file"] = str(value.get("file") or "").replace("\\", "/").removeprefix("./")
        for key in ("functions", "classes"):
            if isinstance(value.get(key), list):
                value[key] = sorted(set(str(name) for name in value[key]))
        signatures.add(json.dumps(value, sort_keys=True, ensure_ascii=False))
    return tuple(sorted(signatures))


def _comparison_warnings(present: list[tuple[dict, Mapping]]) -> list[str]:
    """Do not declare winners across incompatible or unverifiable conditions."""
    warnings = []
    for field in ("repo", "base_commit"):
        values = [record.get(field) for _, record in present]
        if any(not value for value in values):
            warnings.append(f"缺少 {field}，无法核验")
        elif len(set(values)) > 1:
            warnings.append(f"{field} 不一致")
    queries = [str(_mapping(record.get("evaluation")).get("query") or "") for _, record in present]
    if any(not query for query in queries) or len(set(queries)) > 1:
        warnings.append("query 文本缺失或不一致")
    for field in ("answer", "trace_answer"):
        if any(
            not isinstance(_mapping(record.get("evaluation")).get(field), list)
            for _, record in present
        ):
            warnings.append(f"缺少 {field} gold，无法核验")
        signatures = {
            _gold_signature(_mapping(record.get("evaluation")), field) for _, record in present
        }
        if len(signatures) > 1:
            warnings.append(f"{field} gold 不一致")
    for field in ("search_limit", "include_test_files"):
        values = [report["meta"].get(field) for report, _ in present]
        if any(value is None for value in values):
            warnings.append(f"缺少 {field}，无法核验")
        elif len(set(values)) > 1:
            warnings.append(f"{field} 不一致")
    policies = {
        value
        for report, _ in present
        if isinstance((value := report["meta"].get("source_scope_policy")), str) and value.strip()
    }
    if len(policies) > 1:
        warnings.append("source_scope_policy 不一致")
    return warnings


def read_comparison_reports(reports: Mapping[str, Path]) -> dict[str, object]:
    """Load each file once and align the union in first-seen ID order (O(cases))."""
    return compare_snapshots(
        {name: read_evaluation_report(Path(path)) for name, path in reports.items()},
        sources={name: str(Path(path).expanduser().resolve()) for name, path in reports.items()},
    )


def compare_snapshots(
    reports: Mapping[str, dict],
    *,
    sources: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """Align immutable loaded snapshots, so the catalog need not read twice."""
    if not reports:
        raise ValueError("REPORTS must contain at least one report")
    loaded = []
    query_ids: dict[str, None] = {}
    for name, snapshot in reports.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError("report names must be nonempty strings")
        by_id = {}
        routes = dict.fromkeys(snapshot["meta"].get("routes", []))
        for record in snapshot["records"]:
            query_id = record.get("query_id")
            if not isinstance(query_id, str) or not query_id.strip() or query_id in by_id:
                raise ValueError(f"{name}: missing or duplicate query_id: {query_id!r}")
            by_id[query_id] = record
            query_ids.setdefault(query_id, None)
            routes.update(dict.fromkeys(_mapping(_mapping(record.get("evaluation")).get("routes"))))
        loaded.append(
            {
                "name": name,
                "path": (sources or {}).get(name, name),
                "meta": snapshot["meta"],
                "summary": snapshot.get("summary"),
                "by_id": by_id,
                "routes": list(routes) or ["(no route)"],
            }
        )

    records = []
    for query_id in query_ids:
        present = [
            (report, report["by_id"][query_id]) for report in loaded if query_id in report["by_id"]
        ]
        first = present[0][1]
        warnings = _comparison_warnings(present)
        rows = []
        for report in loaded:
            record = report["by_id"].get(query_id)
            evaluation = _mapping(record.get("evaluation")) if record else {}
            for route in report["routes"]:
                result = _mapping(_mapping(evaluation.get("routes")).get(route))
                status = (
                    "skipped"
                    if evaluation.get("skipped")
                    else "error"
                    if "error" in result
                    else "completed"
                    if isinstance(result.get("metrics"), Mapping)
                    else "missing"
                )
                rows.append(
                    {
                        "name": f"{report['name']} / {route}",
                        "report": report["name"],
                        "route": route,
                        "repo": record.get("repo") if record else None,
                        "base_commit": record.get("base_commit") if record else None,
                        "status": status,
                        "result": result,
                        # Avoid copying all route results into each row (quadratic payload).
                        "evaluation": {
                            key: evaluation[key]
                            for key in ("query", "answer", "trace_answer", "candidate_answers")
                            if key in evaluation
                        },
                        "skip_reason": evaluation.get("skip_reason"),
                        "latency_scope": result.get("latency_scope")
                        or report["meta"].get("latency_scope"),
                    }
                )
        warnings.extend(_metric_gold_warnings(rows))
        records.append(
            {
                "key": query_id,
                "query_id": query_id,
                "repo": first.get("repo"),
                "query": _mapping(first.get("evaluation")).get("query"),
                "warnings": warnings,
                "comparable": not warnings
                and sum(row["status"] == "completed" for row in rows) >= 2,
                "results": rows,
            }
        )
    return {
        "meta": {
            "reports": [
                {key: report[key] for key in ("name", "path", "meta", "summary")}
                for report in loaded
            ]
        },
        "records": records,
    }


def _metric_gold_warnings(rows: list[dict]) -> list[str]:
    """Raw answers can agree while effective gold differs after cleaning/scoring."""
    warnings = []
    for group in ("query", "query_plus_trace_answer"):
        signatures = set()
        for row in rows:
            metrics = _mapping(row["result"].get("metrics"))
            if group != "query":
                metrics = _mapping(metrics.get(group))
            if row["status"] != "completed":
                continue
            keys = ("gold_files", "gold_functions", "gold_classes")
            if any(not isinstance(metrics.get(key), list) for key in keys):
                warnings.append(f"{row['name']} 缺少 {group} 有效 gold，无法核验")
                continue
            signatures.add(
                tuple(
                    tuple(
                        sorted({json.dumps(item, sort_keys=True) for item in metrics.get(key, [])})
                    )
                    for key in keys
                )
            )
        if len(signatures) > 1:
            warnings.append(f"{group} 指标的有效 gold 不一致")
    return warnings


def comparison_page(*, connect: bool = True) -> str:
    """Return the static page; report strings enter the DOM only as text."""
    return (
        _PAGE.replace("__RUNTIME_SCRIPT__", runtime_script())
        .replace("__UNDERSTANDING_SCRIPT__", understanding_script())
        .replace("__CONNECT__", str(connect).lower())
    )


def start_comparison_viewer(
    reports: Mapping[str, Path],
    *,
    port: int = 8768,
) -> LiveEvaluationViewer:
    """Prepare everything before binding; close the server on publication failure."""
    snapshot = read_comparison_reports(reports)
    viewer = LiveEvaluationViewer.start(port=port, meta=snapshot["meta"], page=comparison_page())
    try:
        for record in snapshot["records"]:
            viewer.publish(record)
    except Exception:
        viewer.close()
        raise
    return viewer


_PAGE = r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Evaluation Comparison</title>
<style>
*{box-sizing:border-box} body{margin:0;background:#f5f7fa;color:#172b4d;
font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
header{background:#101828;color:white;padding:18px 24px} h1{font-size:22px;margin:0}
main{max-width:1700px;margin:auto;padding:20px} h2{font-size:18px;margin:6px 0 12px}
article,#reports{background:white;border:1px solid #dce2eb;border-radius:10px;
padding:18px;margin-bottom:18px}
.muted{font-size:12px;color:#667085;overflow-wrap:anywhere}.scroll{overflow-x:auto;margin:10px 0}
table{border-collapse:collapse;font-size:12px;white-space:nowrap;width:100%}
th,td{border-bottom:1px solid #e5e9ef;text-align:right;padding:9px 10px}
th{background:#f8fafc}th:first-child,td:first-child{text-align:left;position:sticky;left:0;background:#fff}
thead th:first-child{background:#f8fafc}.best{background:#ecfdf3;color:#067647;font-weight:700}
.warning{background:#fffaeb;color:#93370d;padding:10px;border-radius:6px;margin:8px 0}
details{margin:12px 0}summary{cursor:pointer;font-weight:600}
.detail{border-left:3px solid #dce2eb;padding-left:12px}
.hit,.gold{padding:7px 10px;margin:5px 0;overflow-wrap:anywhere;border-radius:5px}
.matched{background:#ecfdf3;color:#067647}.missed{background:#fef3f2;color:#b42318}
.trace_answer_hit{background:#f4f3ff;color:#6941c6}.candidate_hit{background:#fffaeb;color:#b54708}
.neutral{background:#f2f4f7;color:#475467}pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:12px}
@media(max-width:700px){main{padding:10px}article{padding:12px}}
</style></head><body><header><h1>Evaluation Comparison · 对比指标</h1>
<div id="connection">只读离线报告</div></header><main>
<section id="reports"></section><div id="progress"></div><section id="records"></section>
</main><script>
__RUNTIME_SCRIPT__
__UNDERSTANDING_SCRIPT__
function obj(value){return value && typeof value==='object' && !Array.isArray(value)?value:{};}
function list(value){return Array.isArray(value)?value:[];}
function el(tag,cls,text){const node=document.createElement(tag);if(cls)node.className=cls;
  if(text!==undefined)node.textContent=String(text);return node;}
function number(value){return typeof value==='number' && Number.isFinite(value)?value:null;}
function format(value){return number(value)===null?'—':
 Number.isInteger(value)?String(value):value.toFixed(3);}
const statusNames={completed:'完成',missing:'未评测',skipped:'跳过',error:'失败'};
const columns=[['File P','observed_file_precision',1],['File Recall','file_recall',1],
 ['File F1','file_f1',1],['Function P','function_precision',1],
 ['Function Recall','function_recall',1],
 ['Function F1','function_f1',1],['Class P','class_precision',1],['Class Recall','class_recall',1],
 ['Class F1','class_f1',1],['File MRR','file_mrr',1],['Func MRR','function_mrr',1],
 ['Cls MRR','class_mrr',1],['First file rank','first_gold_rank',-1],
 ['耗时(s)','elapsed',-1],['返回数','count',0]];
const rankedColumns=columns.filter(c=>
 ['file_recall','function_recall','class_recall','file_mrr','function_mrr','class_mrr'].includes(c[1]));
function metric(row,key,group,k){
 if(row.status!=='completed')return null;
 const result=obj(row.result);
 if(key==='elapsed')return number(result.search_elapsed)??number(result.elapsed);
 if(key==='count')return number(obj(result.retrieval_stats).returned_count)
   ??(Array.isArray(result.hits)?result.hits.length:null);
 let metrics=obj(result.metrics);
 if(group==='augmented')metrics=obj(metrics.query_plus_trace_answer);
 if(k!==undefined)metrics=obj(obj(metrics.at_k)[k]);
 return number(metrics[key]??(key==='observed_file_precision'?metrics.file_precision:
   key==='file_mrr'?metrics.mrr:null));
}
function table(rows,group,comparable,k){
 const wrap=el('div','scroll'),t=el('table'),head=el('thead'),tr=el('tr');
 const cols=k===undefined?columns:rankedColumns;
 tr.append(el('th','','Baseline / route'),el('th','','状态'));
 cols.forEach(c=>tr.append(el('th','',c[0])));head.append(tr);t.append(head);
 const body=el('tbody');
 const best=cols.map(c=>{
   const values=rows.map(r=>metric(r,c[1],group,k)).filter(v=>v!==null);
   const scopes=rows.filter(r=>r.status==='completed').map(r=>r.latency_scope);
   const sameTiming=scopes.every(s=>typeof s==='string' && s.trim()) && new Set(scopes).size===1;
   if(!comparable || !c[2] || values.length<2 || Math.min(...values)===Math.max(...values) ||
      (c[1]==='elapsed' && !sameTiming))return null;
   return c[2]>0?Math.max(...values):Math.min(...values);
 });
 rows.forEach(row=>{
   const tr=el('tr');const actual=obj(row.result).actual_route;
   const status=(statusNames[row.status]||row.status)+
     (actual && actual!==row.route?' → '+actual:'');
   tr.append(el('td','',row.name),el('td','',status));
   cols.forEach((c,i)=>{const value=metric(row,c[1],group,k);
     tr.append(el('td',best[i]!==null && value===best[i]?'best':'',format(value)));});
   body.append(tr);
 });t.append(body);wrap.append(t);return wrap;
}
function hits(parent,values){
 if(!list(values).length)parent.append(el('p','muted','没有搜索结果'));
 list(values).forEach(hit=>{
   const color=hit.label==='gold_hit'?'matched':
     ['trace_answer_hit','candidate_hit'].includes(hit.label)?hit.label:'neutral';
   const line='#'+String(hit.rank??'—')+' '+String(hit.kind||'')+' '+String(hit.name||'')+
     ' — '+String(hit.file||'')+':'+String(hit.line||0)+' · '+format(hit.score)+
     (hit.source?' · '+hit.source:'');
   const div=el('div','hit '+color,line);
   if(hit.why)div.append(el('div','muted',hit.why));parent.append(div);
 });
}
function goldDiff(parent,raw){
 const metrics=obj(raw);
 [['gold_files','matched_files',null],['gold_functions','matched_functions','function'],
  ['gold_classes','matched_classes','class']].forEach(([gold,matched,symbol])=>{
   const key=item=>symbol?JSON.stringify([item.file,item[symbol]]):String(item);
   const known=Array.isArray(metrics[matched]);const found=new Set(list(metrics[matched]).map(key));
   list(metrics[gold]).forEach(item=>{
     const text=symbol?String(item.file)+' :: '+String(item[symbol]):String(item);
     const yes=found.has(key(item));
     parent.append(el('div','gold '+(!known?'neutral':yes?'matched':'missed'),
       (!known?'未记录命中状态 ':yes?'命中 ':'未命中 ')+text));
   });
 });
}
function details(row){
 const outer=el('details','detail');
 outer.append(el('summary','',row.name+' · '+statusNames[row.status]));
 const result=obj(row.result),metrics=obj(result.metrics),evaluation=obj(row.evaluation);
 outer.append(el('p','muted','代码版本: '+String(row.repo||'未记录')+' @ '+
   String(row.base_commit||'未记录')));
 if(evaluation.query)outer.append(el('p','muted','Query: '+evaluation.query));
 outer.append(el('p','muted','计时范围: '+String(row.latency_scope||'未记录')));
 if(row.skip_reason||result.error)outer.append(el('p','warning',row.skip_reason||result.error));
 outer.append(el('h4','','Query answer diff'));goldDiff(outer,metrics);
 if(!Array.isArray(metrics.gold_files))outer.append(el('pre','',JSON.stringify(evaluation.answer||[],null,2)));
 const trace=obj(metrics.trace_answer);
 outer.append(el('h4','','Trace answer diff'));
 goldDiff(outer,{gold_files:trace.files,matched_files:trace.matched_files,
   gold_functions:trace.functions,matched_functions:trace.matched_functions,
   gold_classes:trace.classes,matched_classes:trace.matched_classes});
 outer.append(el('h4','','搜索结果'));hits(outer,result.hits);
 if(result.primary){
   const primary=el('details');primary.append(el('summary','','补齐前 primary'));
   primary.append(table([{...row,result:result.primary}],'query',false));
   primary.append(table([{...row,result:result.primary}],'augmented',false));
   hits(primary,obj(result.primary).hits);outer.append(primary);
 }
 if(result.supplementation||result.retrieval_stats){
   outer.append(el('pre','',JSON.stringify({retrieval_mode:result.retrieval_mode,
     supplementation:result.supplementation,retrieval_stats:result.retrieval_stats},null,2)));
 }
 if(result.script){const script=el('details');script.append(el('summary','','Script'));
   script.append(el('pre','',result.script));outer.append(script);}
 if(list(result.notes).length)outer.append(el('pre','',result.notes.join('\n')));
 runtimeDetails(outer,result);
 appendUnderstanding(outer,result.understanding);
 return outer;
}
function renderRecord(record){
 const card=el('article');
 card.append(el('div','muted',String(record.repo||'')+' · '+record.query_id));
 card.append(el('h2','',record.query||'(empty query)'));
 list(record.warnings).forEach(w=>card.append(el('div','warning',w+'；仅展示原值，不标记优劣')));
 const rows=list(record.results);
 card.append(runtimeTable(rows));
 card.append(el('h3','','Query answer'),table(rows,'query',record.comparable));
 const augmented=el('details');augmented.append(el('summary','','query + trace answer 指标'));
 augmented.append(table(rows,'augmented',record.comparable));card.append(augmented);
 const ranked=el('details');ranked.append(el('summary','','多 K 指标 · K 按代码元素计数'));
 ['query','augmented'].forEach(group=>{
   const keys=new Set();rows.forEach(row=>{let m=obj(obj(row.result).metrics);
     if(group==='augmented')m=obj(m.query_plus_trace_answer);
     Object.keys(obj(m.at_k)).filter(k=>/^[1-9][0-9]*$/.test(k)).forEach(k=>keys.add(k));});
   [...keys].sort((a,b)=>Number(a)-Number(b)).forEach(k=>{
     ranked.append(el('h4','',(group==='query'?'Query':'Query + trace')+' @'+k));
     ranked.append(table(rows,group,record.comparable,k));
   });
 });card.append(ranked);rows.forEach(row=>card.append(details(row)));return card;
}
function renderOverallComparison(parent,reports,{comparableWarning=''}={}){
 // Read saved macro averages, preserving each report's denominator. Different
 // query sets are not paired experiments, so these tables never mark winners.
 const rows=[];
 reports.forEach(report=>{
   const routes=obj(obj(report.summary).routes);
   const names=new Set([...list(obj(report.meta).routes),...Object.keys(routes)]);
   names.forEach(route=>rows.push({name:report.name+' / '+route,report:report.name,route,
     family:paretoFamily(route),latency_scope:obj(report.meta).latency_scope,
     data:obj(routes[route]),recorded:Object.keys(obj(routes[route])).length>0}));
 });
 if(!rows.length)return;
 parent.append(el('h2','','所有 query · 总体结果对比'));
 parent.append(el('p','muted','优先使用各报告已保存的整体指标（宏平均），'+
   '缺失 MRR 按保存结果离线补算。'+
   '有效 query 数、覆盖范围可能不同；未记录显示 —，不标记优劣。'+
   'Func/Cls MRR 均值仅包含有对应 gold 的 query。'+
   'final 为最终结果，primary 为 lexical 补齐前的结果。'));
 function summaryTable(mode){
   const wrap=el('div','scroll'),t=el('table','summary-comparison'),head=el('tr');
   const cols=columns.filter(c=>c[2]===1);
   ['Baseline / route','结果','总 query','有效 query','失败',...cols.map(c=>c[0])]
     .forEach(label=>head.append(el('th','',label)));
   if(mode==='final')head.append(el('th','','折算 Token（均值）'),el('th','','LLM 轮次'),
     el('th','','Tokens / Gold Hit'),el('th','','File Recall / 10K 唯一输入'));
   t.append(head);
   rows.forEach(row=>{
     const raw=mode==='primary'?obj(row.data.primary):mode==='augmented'?
       obj(row.data.query_plus_trace_answer):row.data;
     const values=obj(raw.metrics||raw),recorded=Object.keys(raw).length>0;
     const tr=el('tr');
     tr.append(el('td','',row.name),el('td','',(mode==='augmented'?'query + trace':mode)+
       (recorded?'':'（未记录）')),
       el('td','',format(mode==='primary'?null:row.data.queries)),
       el('td','',format(mode==='primary'?(raw.queries??values.queries):row.data.completed)),
       el('td','',format(mode==='primary'?null:row.data.errors)));
     cols.forEach(([,key])=>tr.append(el('td','',format(values[key]??
       (key==='observed_file_precision'?values.file_precision:key==='file_mrr'?values.mrr:null)))));
     if(mode==='final'){
       const usage=summaryTokenUsage(row.data);
       tr.append(tokenUsageCell(usage,{perQueryLabel:' /题'}),
         el('td','',tokenFormat(usage?.llm_calls,2)),efficiencyCell(row.data),
         recallEfficiencyCell(row.data));
     }
     t.append(tr);
   });wrap.append(t);return wrap;
 }
 parent.append(summaryTable('final'));
 parent.append(paretoChart(rows,{comparableWarning}));
 const primary=el('details');primary.append(el('summary','','补齐前 primary · 总体对比'));
 primary.append(summaryTable('primary'));parent.append(primary);
 const augmented=el('details');augmented.append(el('summary','','Query + trace answer · 总体对比'));
 augmented.append(summaryTable('augmented'));parent.append(augmented);
 const ranked=el('details');ranked.append(el('summary','','多 K · 总体对比'));
 ['query','augmented'].forEach(group=>{
   const metricRows=rows.map(row=>({name:row.name,status:row.recorded?'completed':'missing',
     result:{metrics:row.data}}));
   const keys=new Set();rows.forEach(row=>{
     const metrics=group==='query'?row.data:obj(row.data.query_plus_trace_answer);
     Object.keys(obj(metrics.at_k)).filter(k=>/^[1-9][0-9]*$/.test(k)).forEach(k=>keys.add(k));
   });
   [...keys].sort((a,b)=>Number(a)-Number(b)).forEach(k=>{
     ranked.append(el('h4','',(group==='query'?'Query':'Query + trace')+' @'+k),
       table(metricRows,group,false,k));
   });
 });parent.append(ranked);
}
function renderSnapshot(snapshot){
 const reports=document.getElementById('reports');reports.replaceChildren();
 reports.append(el('p','','优先读取已保存指标，缺失 MRR 可离线补算；'+
   '— 表示数据不足/无对应 gold，不是零分。'+
   '绿色为可比条件下的最佳值。'));
 reports.append(el('p','muted','耗时保留各报告计量范围，不同范围不高亮快慢；'+
   '缺失 query 不当零分；离线补算不重新运行搜索或修改报告文件。'));
 list(obj(snapshot.meta).reports).forEach(report=>{
   const meta=obj(report.meta);reports.append(el('p','muted',report.name+' · '+report.path+
     ' · Top '+String(meta.search_limit??'未知')+
     ' · cutoffs '+JSON.stringify(meta.metric_cutoffs||[])));
 });
 const incompatible=list(snapshot.records).some(record=>list(record.warnings).length ||
   list(record.results).some(row=>row.status!=='completed'));
 renderOverallComparison(reports,list(obj(snapshot.meta).reports),{
   comparableWarning:incompatible?'query、gold、版本或预算不一致/缺失，请核对逐 query 警告':''});
 const container=document.getElementById('records');container.replaceChildren();
 list(snapshot.records).forEach(record=>container.append(renderRecord(record)));
 document.getElementById('progress').textContent=
   '共 '+list(snapshot.records).length+' 条 query（各报告并集）';
}
if (__CONNECT__) {
let state={meta:{},records:[]};
const stream=new EventSource('/events');
stream.addEventListener('snapshot',event=>{state=JSON.parse(event.data);renderSnapshot(state);});
stream.addEventListener('query',event=>{const record=JSON.parse(event.data);
 const index=state.records.findIndex(r=>r.key===record.key);
 if(index<0)state.records.push(record);else state.records[index]=record;renderSnapshot(state);});
stream.addEventListener('error',()=>{document.getElementById('connection').textContent='等待连接';});
stream.addEventListener('open',()=>{document.getElementById('connection').textContent='离线报告已连接';});
stream.addEventListener('close',()=>{stream.close();});
}
</script></body></html>"""
