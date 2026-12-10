"""Execute shared telemetry and viewer interactions, including stale responses."""

import json
import shutil
import subprocess

import pytest


def run_js(script, tail):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node required for executable DOM tests")
    harness = r"""
const vm=require('node:vm'),fs=require('node:fs');
class Node {
 constructor(tag){this.tag=tag;this.children=[];this.style={};this.textContent='';
   this.value='';this.checked=false;this.disabled=false;this.listeners={};}
 append(...nodes){this.children.push(...nodes)}
 replaceChildren(...nodes){this.children=nodes}
 get childNodes(){return this.children}
 addEventListener(name,fn){this.listeners[name]=fn}
 setAttribute(name,value){(this.attributes ||= {})[name]=String(value)}
 getAttribute(name){return (this.attributes||{})[name]??null}
}
const roots={};global.document={createElement:tag=>new Node(tag),
 createElementNS:(ns,tag)=>new Node(tag),
 getElementById:id=>roots[id] ||= new Node(id)};
global.EventSource=class{constructor(){throw Error('offline component opened SSE')}};
const input=JSON.parse(fs.readFileSync(0,'utf8'));vm.runInThisContext(input.script);
eval('(async()=>{'+input.tail+'})()').catch(error=>{console.error(error);process.exitCode=1});
"""
    result = subprocess.run(
        [node, "-e", harness],
        input=json.dumps({"script": script, "tail": tail}),
        text=True,
        capture_output=True,
        check=True,
    )
    return json.loads(result.stdout)


@pytest.mark.parametrize("compare", [False, True])
def test_offline_components_share_runtime_table_and_never_estimate_totals(compare):
    from evaluation.viewer.comparison import comparison_page
    from evaluation.viewer.live import viewer_page

    page = comparison_page(connect=False) if compare else viewer_page(connect=False)
    script = page.split("<script>", 1)[1].split("</script>", 1)[0]
    result = run_js(
        script,
        r"""
const result={runtime:{model_requested:'claude-model',usage:{input_tokens:5,output_tokens:3},
 duration_api_ms:12,num_turns:2,cli_cost_usd_estimate:0.25},error:'failed'};
const parent=document.createElement('div');
appendRuntime(parent,result,'Claude');
console.log(JSON.stringify({parent,total:runtimeValue(result.runtime,'total_tokens')}));
""",
    )
    assert result["total"] is None
    text = json.dumps(result["parent"], ensure_ascii=False)
    assert all(
        value in text
        for value in ("Input Tokens", "Output Tokens", "Total Tokens", "claude-model", "0.25")
    )
    assert '"textContent": "—"' in text


def test_unified_page_switches_modes_preserves_last_success_and_ignores_stale_loads():
    from evaluation.viewer.page import unified_page

    script = unified_page().split("<script>", 1)[1].split("</script>", 1)[0]
    result = run_js(
        script,
        r"""
await unifiedApp.ready;
unifiedApp.setCatalog({reports:[{id:'a',source:'A',path:'a.json'},
 {id:'b',source:'B',path:'b.json'}]});
unifiedApp.choose('a',true);unifiedApp.setMode('compare');
const one=roots.load.disabled;unifiedApp.choose('b',true);const two=roots.load.disabled;
let pending=[];global.fetch=()=>new Promise(resolve=>pending.push(resolve));
const old=unifiedApp.load();unifiedApp.setMode('single');unifiedApp.choose('b',true);
const newer=unifiedApp.load();
const payload=name=>({mode:'single',selected:[{source:name,path:name+'.json'}],
 snapshot:{meta:{routes:[]},records:[],summary:{routes:{}}}});
pending[1]({ok:true,json:async()=>payload('NEW')});await newer;
pending[0]({ok:true,json:async()=>payload('OLD')});await old;
const loaded=roots.loaded.textContent;
global.fetch=async()=>({ok:false,json:async()=>({error:'report being written'})});
await unifiedApp.load();
console.log(JSON.stringify({one,two,loaded,after:roots.loaded.textContent,
 error:roots.notice.textContent}));
""",
    )
    assert result["one"] is True and result["two"] is False
    assert "NEW" in result["loaded"] and "OLD" not in result["loaded"]
    assert result["after"] == result["loaded"]
    assert "being written" in result["error"]


def test_unified_page_renders_real_single_and_compare_snapshots_without_losing_details(tmp_path):
    from evaluation.viewer.comparison import read_comparison_reports
    from evaluation.viewer.page import unified_page
    from evaluation.viewer.reports import read_evaluation_report
    from tests.unit.evaluation.test_evaluation_compare_viewer import _case, _report

    case = _case("q")
    route = case["evaluation"]["routes"]["search"]
    route.update(script="answer = top(candidates, 20)", runtime={"usage": {"input_tokens": 987}})
    a = _report(tmp_path / "a.json", [case])
    b = _report(tmp_path / "b.json", [_case("q", status="error")])
    single = read_evaluation_report(a)
    single["summary"]["trace_coverage"] = [{"trajectory_id": "trace-example"}]
    comparison = read_comparison_reports({"Claude": a, "Other": b})
    comparison["meta"]["reports"][0]["summary"] = single["summary"]
    tail = r"""
await unifiedApp.ready;
unifiedApp.setCatalog({reports:[{id:'a',source:'A',path:'a.json'},
 {id:'b',source:'B',path:'b.json'}]});
unifiedApp.choose('a',true);
global.fetch=async()=>({ok:true,json:async()=>({mode:'single',snapshot:SINGLE,
 selected:[{source:'A',path:'a.json'}]})});
await unifiedApp.load();
const single=JSON.stringify(roots.records),summary=JSON.stringify(roots.summary);
unifiedApp.setMode('compare');unifiedApp.choose('b',true);
global.fetch=async()=>({ok:true,json:async()=>({mode:'compare',snapshot:COMPARE,
 selected:[{source:'A',path:'a.json'},{source:'B',path:'b.json'}]})});
await unifiedApp.load();
console.log(JSON.stringify({single,summary,compare:JSON.stringify(roots.records),
 compareSummary:JSON.stringify(roots.summary),notice:roots.notice.textContent}));
""".replace("SINGLE", json.dumps(single)).replace("COMPARE", json.dumps(comparison))
    result = run_js(unified_page().split("<script>", 1)[1].split("</script>", 1)[0], tail)
    assert result["notice"] == ""
    assert all(value in result["single"] for value in ("987", "answer = top", "A.java"))
    assert "trace-example" in result["summary"] and "trace-example" in result["compareSummary"]
    assert all(
        value in result["compare"] for value in ("Input Tokens", "987", "失败", "answer = top")
    )


def test_runtime_keeps_recorded_zero_and_does_not_infer_total_or_cli_cost():
    from evaluation.viewer.live import viewer_page

    script = viewer_page(connect=False).split("<script>", 1)[1].split("</script>", 1)[0]
    result = run_js(
        script,
        """
const runtime={usage:{input_tokens:0,output_tokens:5},duration_ms:0};
console.log(JSON.stringify(['input_tokens','output_tokens','total_tokens','duration_ms',
 'cli_cost_usd_estimate'].map(key=>runtimeValue(runtime,key))));
""",
    )
    assert result == [0, 5, None, 0, None]


@pytest.mark.parametrize("compare", [False, True])
@pytest.mark.parametrize("failed", [False, True])
def test_four_routes_render_understanding_as_safe_optional_details(compare, failed):
    from evaluation.viewer.comparison import compare_snapshots, comparison_page
    from evaluation.viewer.live import viewer_page
    from evaluation.viewer.reports import normalise_evaluation_report
    from tests.unit.evaluation.test_evaluation_compare_viewer import _case

    case = _case("q")
    base = case["evaluation"]["routes"].pop("search")
    routes = ["lexical", "planned", "codegen", "ultra-codegen"]
    case["evaluation"]["routes"] = {name: dict(base) for name in routes}
    case["evaluation"]["routes"]["ultra-codegen"]["understanding"] = {
        "status": "failed" if failed else "completed",
        "elapsed": 5.0,
        "result": None if failed else {"units": [], "criterion": "<script>unsafe</script>"},
        "error": "<script>unavailable</script>" if failed else None,
    }
    snapshot = normalise_evaluation_report({"cases": [case], "config": {"routes": routes}})
    if compare:
        snapshot = compare_snapshots({"CodeSense": snapshot, "Other": snapshot})
    page = comparison_page(connect=False) if compare else viewer_page(connect=False)
    script = page.split("<script>", 1)[1].split("</script>", 1)[0]
    tail = ("renderSnapshot" if compare else "applySnapshot") + "(" + json.dumps(snapshot) + ");"
    tail += "console.log(JSON.stringify(roots.records));"
    rendered = run_js(script, tail)
    text = json.dumps(rendered, ensure_ascii=False)
    assert all(route in text for route in routes)
    assert "Query understanding" in text and ("failed" if failed else "completed") in text
    assert ("unavailable" if failed else "unsafe") in text and '"tag": "script"' not in text


def test_incremental_ultra_result_is_visible_with_older_route_metadata():
    from evaluation.viewer.live import viewer_page

    script = viewer_page(connect=False).split("<script>", 1)[1].split("</script>", 1)[0]
    rendered = run_js(
        script,
        r"""
applySnapshot({meta:{routes:['lexical','planned','codegen']},records:[]});
renderRecord({key:'later',evaluation:{query:'find files',routes:{'ultra-codegen':{
 actual_route:'codegen',route_fidelity:false,metrics:{file_recall:0.5},
 script:'answer = top(candidates, 20)',
 understanding:{status:'failed',elapsed:1,error:'schema failed',result:null},
 hits:[{file:'A.java',name:'A',kind:'class'}]
}}}});
const panels=roots.records.children[0].children.find(node=>node.className==='routes').children;
console.log(JSON.stringify({names:panels.map(panel=>panel.children[0].textContent),
 ultra:panels.find(panel=>panel.children[0].textContent==='ultra-codegen')}));
""",
    )
    assert rendered["names"] == ["lexical", "planned", "codegen", "ultra-codegen"]
    text = json.dumps(rendered["ultra"], ensure_ascii=False)
    assert all(
        value in text for value in ("actual: codegen", "Query understanding", "schema failed")
    )
    assert "answer = top(candidates, 20)" in text and "A.java" in text


@pytest.mark.parametrize("mode", ["single", "compare"])
def test_render_error_restores_previous_dom_and_loaded_report_label(mode):
    from evaluation.viewer.page import unified_page

    tail = r"""
await unifiedApp.ready;
unifiedApp.setCatalog({reports:[{id:'a',source:'A',path:'a.json'},
 {id:'b',source:'B',path:'b.json'}]});
unifiedApp.choose('a',true);
if(MODE==='compare'){unifiedApp.setMode('compare');unifiedApp.choose('b',true);}
['records','summary','reports'].forEach(id=>{
 const old=document.createElement('div');old.textContent='previous '+id;
 document.getElementById(id).append(old);
});document.getElementById('loaded').textContent='previous report';
document.getElementById('progress').textContent='previous progress';
const before=JSON.stringify([roots.records,roots.summary,roots.reports]);
const single={meta:{routes:[]},records:[{key:'bad',evaluation:{answer:[null]}}]};
// Missing query result is intentionally corrupt, forcing comparison rendering to fail too.
const compare={meta:{reports:[]},records:[{results:[null]}]};
global.fetch=async()=>({ok:true,json:async()=>({mode:MODE,snapshot:MODE==='single'?single:compare,
 selected:[{source:'B',path:'bad.json'}]})});
await unifiedApp.load();
console.log(JSON.stringify({before,after:JSON.stringify([roots.records,roots.summary,roots.reports]),
 loaded:roots.loaded.textContent,progress:roots.progress.textContent,notice:roots.notice.textContent}));
""".replace("MODE", json.dumps(mode))
    result = run_js(unified_page().split("<script>", 1)[1].split("</script>", 1)[0], tail)
    assert result["before"] == result["after"]
    assert result["loaded"] == "previous report" and result["progress"] == "previous progress"
    assert result["notice"]
