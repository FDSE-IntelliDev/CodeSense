"""Exercise real cost/quality math and client-side SVG controls offline."""

import json

import pytest

from evaluation.viewer.comparison import comparison_page
from evaluation.viewer.live import viewer_page
from tests.unit.evaluation.test_unified_viewer_page import run_js


def data(cost, recall=0.5, *, hits=2, calls=1, coverage=2):
    return {
        "completed": 2,
        "queries": 2,
        "file_recall": recall,
        "file_f1": recall,
        "file_mrr": recall,
        "function_mrr": recall,
        "at_k": {"20": {"file_recall": recall, "function_recall": recall, "class_recall": recall}},
        "latency": {"wall_elapsed": {"mean": cost / 10}},
        "token_usage": {
            "schema_version": "token-usage:1",
            "queries_with_usage": coverage,
            "completed_queries": 2,
            "queries_with_call_count": coverage,
            "quality_evidence": {
                key: {"queries": 2, "mean": recall}
                for key in (
                    "file_recall",
                    "file20",
                    "fn20",
                    "cls20",
                    "file_mrr",
                    "function_mrr",
                    "file_f1",
                )
            },
            "latency_evidence": {"wall_elapsed": {"queries": 2, "scopes": ["online"]}},
            "matched_gold_counts": {"files": hits, "functions": 1, "classes": 0},
            "completed": {
                key: {"mean": value, "sum": value * coverage}
                for key, value in {
                    "uncached_input_tokens": cost,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "unique_input_tokens": cost,
                    "output_tokens": 0,
                    "total_tokens": cost,
                    "llm_calls": calls,
                }.items()
            },
        },
    }


def script(compare=False):
    page = comparison_page(connect=False) if compare else viewer_page(connect=False)
    return page.split("<script>", 1)[1].split("</script>", 1)[0]


def test_efficiency_uses_sums_zero_unknown_and_matching_cohorts():
    result = run_js(
        script(),
        "const d="
        + json.dumps(data(100))
        + r""";
const known=costEfficiency(d),zero=costEfficiency({...d,token_usage:{...d.token_usage,
 completed:Object.fromEntries(Object.keys(d.token_usage.completed).map(k=>[k,{mean:0,sum:0}]))}});
const missing=costEfficiency({});const noHits=costEfficiency({...d,token_usage:{...d.token_usage,
 matched_gold_counts:{files:0,functions:0}}});
const partial=costEfficiency({...d,token_usage:{...d.token_usage,queries_with_usage:1}});
console.log(JSON.stringify({known,zero,missing,noHits,partial}));
""",
    )
    assert result["known"]["tokens_per_gold_file_hit"] == 100
    assert result["known"]["tokens_per_gold_fn_hit"] == 200
    assert result["known"]["recall_per_10k_unique_input"] == 5000
    assert result["zero"]["tokens_per_gold_file_hit"] == 0
    assert result["zero"]["recall_per_10k_unique_input"] is None
    assert result["zero"]["zero_llm"] is True
    assert result["missing"]["tokens_per_gold_file_hit"] is None
    assert result["noHits"]["tokens_per_gold_file_hit"] is None
    assert result["partial"]["recall_per_10k_unique_input"] is None


def test_missing_recall_and_partial_zero_are_unknown_and_schema_guarded():
    result = run_js(
        script(),
        "const d="
        + json.dumps(data(100))
        + r""";
const recall=costEfficiency({...d,token_usage:{...d.token_usage,
 quality_evidence:{file_recall:{queries:1,mean:1}}}});
const unknown=costEfficiency({...d,token_usage:{...d.token_usage,schema_version:'future'}});
const zero=costEfficiency({...d,token_usage:{...d.token_usage,queries_with_usage:1,
 completed:Object.fromEntries(Object.keys(d.token_usage.completed).map(k=>[k,{mean:0,sum:0}]))}});
console.log(JSON.stringify({recall,unknown,zero}));
""",
    )
    assert result["recall"]["recall_per_10k_unique_input"] is None
    assert result["unknown"]["tokens_per_gold_file_hit"] is None
    assert not result["zero"]["zero_llm"]


def test_chart_selected_dimension_coverage_and_latency_source_are_explicit():
    a, b = data(0.01), data(0.03)
    a["token_usage"]["queries_with_call_count"] = 1
    a["token_usage"]["quality_evidence"]["fn20"]["queries"] = 1
    b["token_usage"]["latency_evidence"]["wall_elapsed"]["scopes"] = ["other"]
    b["latency"] = {"search_elapsed": {"mean": 0.003}}
    b["token_usage"]["latency_evidence"]["search_elapsed"] = {"queries": 2, "scopes": ["other"]}
    result = run_js(
        script(),
        "const entries="
        + json.dumps([{"name": "a", "data": a}, {"name": "b", "data": b}])
        + r""";
const chart=paretoChart(entries);
function nodes(n){return [n,...n.children.flatMap(nodes)];}
const controls=nodes(chart).filter(n=>n.tag==='select');
controls[1].value='calls';controls[0].value='fn20';controls[1].listeners.change();
const callText=JSON.stringify(chart);
controls[1].value='latency';controls[2].value='linear';controls[1].listeners.change();
nodes(chart).find(n=>n.tag==='circle').listeners.mouseenter();
console.log(JSON.stringify({callText,latencyText:JSON.stringify(chart)}));
""",
    )
    assert "轮次覆盖" in result["callText"] and "质量覆盖" in result["callText"]
    assert "wall_elapsed" in result["latencyText"] and "search_elapsed" in result["latencyText"]
    assert "范围" in result["latencyText"] and "0.001" in result["latencyText"]


def test_null_historical_route_summary_does_not_break_multi_route_chart():
    summary = {"routes": {"old": None, "r": data(100)}}
    result = run_js(
        script(),
        "renderSummary("
        + json.dumps(summary)
        + ");\n"
        + "console.log(JSON.stringify({ok:!!roots.summary}));",
    )
    assert result["ok"]


def test_numeric_badges_stay_in_bounds_and_legend_explains_points_and_pareto():
    entries = [
        {
            "name": "CodeSense / taskflow/codesense-evaluation-no_rerank.json / lexical",
            "report": "CodeSense / taskflow/codesense-evaluation-no_rerank.json",
            "route": "lexical",
            "data": data(0, 0.89),
        },
        {
            "name": "CodeSense / taskflow/codesense-evaluation-rerank.json / lexical",
            "report": "CodeSense / taskflow/codesense-evaluation-rerank.json",
            "route": "lexical",
            "data": data(8000, 0.87),
        },
        {
            "name": "Claude / claude-evaluation-1206.json / claude-search",
            "report": "Claude / claude-evaluation-1206.json",
            "route": "claude-search",
            "data": data(100000, 0.91),
        },
    ]
    result = run_js(
        script(),
        "const entries="
        + json.dumps(entries)
        + r""";
const chart=paretoChart(entries);
function nodes(n){return [n,...n.children.flatMap(nodes)];}
const badges=nodes(chart).filter(n=>n.tag==='text' && n.attributes.class==='pareto-badge')
 .map(n=>({text:n.textContent,x:+n.attributes.x,y:+n.attributes.y}));
const controls=nodes(chart).filter(n=>n.tag==='select');
const routeLines=nodes(chart)
 .filter(n=>n.tag==='polyline' && n.attributes.class!=='pareto-frontier').length;
controls[3].value='report';controls[3].listeners.change();
const reportText=JSON.stringify(chart);
controls[4].value='full';controls[4].listeners.change();
console.log(JSON.stringify({badges,routeLines,text:JSON.stringify(chart),reportText}));
""",
    )
    assert [b["text"] for b in result["badges"]] == ["1", "2", "3"]
    assert all(75 <= b["x"] <= 875 and 42 <= b["y"] <= 317 for b in result["badges"])
    assert result["routeLines"] == 1
    assert "Pareto 非支配最优" in result["text"]
    assert "找不到其他方案既成本更低" in result["text"]
    assert "no_rerank / lexical" in result["text"]
    assert "颜色=实验：" in result["reportText"]


@pytest.mark.parametrize("live", [False, True])
def test_single_and_live_pareto_use_report_scope_and_clear_it_on_next_snapshot(live):
    a, b = data(10), data(20)
    for d in (a, b):
        d["token_usage"]["latency_evidence"]["wall_elapsed"]["scopes"] = [""]
    summary = {"routes": {"a": a, "b": b}}
    page_script = script()
    if live:
        page_script = (
            "global.EventSource=class{constructor(){global.stream=this;this.listeners={};}"
            "addEventListener(k,fn){this.listeners[k]=fn;}};\n"
            + viewer_page().split("<script>", 1)[1].split("</script>", 1)[0]
        )
    snapshot = {
        "meta": {"latency_scope": "online_search"},
        "records": [],
        "summary": None if live else summary,
    }
    call = (
        "stream.listeners.snapshot({data:JSON.stringify(snapshot)});"
        "stream.listeners.summary({data:JSON.stringify(summary)});"
        if live
        else "applySnapshot({...snapshot,summary});"
    )
    result = run_js(
        page_script,
        "const snapshot="
        + json.dumps(snapshot)
        + ";const summary="
        + json.dumps(summary)
        + ";"
        + call
        + r"""
function nodes(n){return [n,...n.children.flatMap(nodes)];}
function latencyText(){const controls=nodes(roots.summary).filter(n=>n.tag==='select');
 controls[1].value='latency';controls[1].listeners.change();
 const dot=nodes(roots.summary).find(n=>n.tag==='circle');dot.listeners.mouseenter();
 return JSON.stringify(roots.summary);}
const known=latencyText();
applySnapshot({meta:{},records:[],summary});const missing=latencyText();
console.log(JSON.stringify({known,missing}));
""",
    )
    assert "online_search" in result["known"]
    assert "延迟计时范围缺失" not in result["known"]
    assert "延迟计时范围缺失" in result["missing"]


def test_unified_compare_folds_inherit_their_own_report_scope():
    from evaluation.viewer.page import unified_page

    a, b = data(10), data(20)
    for d in (a, b):
        d["token_usage"]["latency_evidence"]["wall_elapsed"]["scopes"] = [""]
    summary = {"routes": {"a": a, "b": b}}
    snapshot = {
        "meta": {
            "reports": [
                {"name": "A", "meta": {"latency_scope": "scope-A"}, "summary": summary},
                {"name": "B", "meta": {"latency_scope": "scope-B"}, "summary": summary},
            ]
        },
        "records": [],
    }
    page_script = unified_page().split("<script>", 1)[1].split("</script>", 1)[0]
    result = run_js(
        page_script,
        "const snapshot="
        + json.dumps(snapshot)
        + r""";
await unifiedApp.ready;
unifiedApp.setCatalog({reports:[{id:'a',source:'A',path:'a.json'},
 {id:'b',source:'B',path:'b.json'}]});
unifiedApp.choose('a',true);unifiedApp.setMode('compare');unifiedApp.choose('b',true);
global.fetch=async()=>({ok:true,json:async()=>({mode:'compare',snapshot})});
await unifiedApp.load();
function nodes(n){return [n,...n.children.flatMap(nodes)];}
const charts=nodes(roots.summary).filter(n=>n.className==='pareto-chart');
const texts=charts.map(chart=>{
 const controls=nodes(chart).filter(n=>n.tag==='select');
 controls[1].value='latency';controls[1].listeners.change();
 nodes(chart).find(n=>n.tag==='circle').listeners.mouseenter();return JSON.stringify(chart);
});console.log(JSON.stringify(texts));
""",
    )
    assert len(result) == 2
    for i, scope in enumerate(("scope-A", "scope-B")):
        assert scope in result[i] and "延迟计时范围缺失" not in result[i]


@pytest.mark.parametrize("compare", [False, True])
def test_pareto_controls_render_zero_frontier_ties_hover_and_safe_text(compare):
    entries = [
        {"name": name, "family": "same", "data": data(cost, quality)}
        for name, cost, quality in [
            ("zero", 0, 0.2),
            ("<img onerror=x>", 10, 0.6),
            ("tie", 10, 0.6),
            ("dominated", 20, 0.5),
            ("best", 30, 0.9),
        ]
    ]
    entries.append({"name": "missing", "data": {}})
    result = run_js(
        script(compare),
        "const entries="
        + json.dumps(entries)
        + r""";
const chart=paretoChart(entries,{comparableWarning:'different queries'});
function nodes(n){return [n,...n.children.flatMap(nodes)];}
const all=nodes(chart),svg=all.find(n=>n.tag==='svg'),dots=all.filter(n=>n.tag==='circle');
const frontier=paretoFrontier(paretoPoints(entries,'tokens','file20')).map(p=>p.name);
dots[1].listeners.mouseenter();const hover=nodes(chart).filter(n=>n.className==='pareto-hover')
 .map(n=>n.textContent).join('');
const before=dots.map(n=>n.attributes.cx);
const controls=all.filter(n=>n.tag==='select');
controls[2].value='linear';controls[2].listeners.change();
const after=nodes(chart).filter(n=>n.tag==='circle').map(n=>n.attributes.cx);
controls[0].value='fn20';controls[0].listeners.change();
controls[1].value='calls';controls[1].listeners.change();
console.log(JSON.stringify({svg:!!svg,dots:dots.length,frontier,before,after,hover,
 text:JSON.stringify(chart),unsafe:nodes(chart).some(n=>n.tag==='img'),
 finite:nodes(chart).filter(n=>n.tag==='circle').every(n=>Number.isFinite(+n.attributes.cx))}));
""",
    )
    assert result["svg"] and result["dots"] == 5 and result["finite"]
    assert set(result["frontier"]) == {"zero", "<img onerror=x>", "tie", "best"}
    assert result["before"] != result["after"]
    assert "different queries" in result["text"] and "Tokens / Gold Hit" in result["hover"]
    assert "<img onerror=x>" in result["text"] and not result["unsafe"]


@pytest.mark.parametrize("compare", [False, True])
def test_overview_integrates_efficiency_and_chart_with_coverage_warnings(compare):
    summary = {"routes": {"lexical": data(0, 0.2, calls=0), "codegen": data(100, 0.6)}}
    if compare:
        snapshot = {
            "meta": {
                "reports": [{"name": "A", "summary": summary}, {"name": "B", "summary": summary}]
            },
            "records": [{"query_id": "q", "warnings": ["gold differs"], "results": []}],
        }
        call, root = "renderSnapshot(" + json.dumps(snapshot) + ");", "roots.reports"
    else:
        call, root = "renderSummary(" + json.dumps(summary) + ");", "roots.summary"
    result = run_js(
        script(compare),
        call
        + r"""
function nodes(n){return [n,...n.children.flatMap(nodes)];}
console.log(JSON.stringify({svgs:nodes(ROOT).filter(n=>n.tag==='svg').length,text:JSON.stringify(ROOT)}));
""".replace("ROOT", root),
    )
    assert result["svgs"] == 1
    assert "Tokens / Gold Hit" in result["text"]
    if compare:
        assert "Recall / 10K" in result["text"] and "趋势参考" in result["text"]
