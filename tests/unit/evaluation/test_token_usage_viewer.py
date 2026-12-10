"""Execute disclosure widgets in the real single and comparison page scripts."""

import json

import pytest

from evaluation.viewer.comparison import comparison_page
from evaluation.viewer.live import viewer_page
from tests.unit.evaluation.test_unified_viewer_page import run_js


@pytest.mark.parametrize("compare", [False, True])
def test_unknown_disclosure_has_no_per_query_suffix_and_retains_call_details(compare):
    page = comparison_page(connect=False) if compare else viewer_page(connect=False)
    result = run_js(
        page.split("<script>", 1)[1].split("</script>", 1)[0],
        r"""
const node=renderTokenDisclosure({usage_available:false,llm_calls:2},{perQueryLabel:' /题'});
console.log(JSON.stringify({summary:node.children[0].textContent,text:JSON.stringify(node)}));
""",
    )
    assert result["summary"] == "—"
    assert "2" in result["text"]


@pytest.mark.parametrize("compare", [False, True])
def test_runtime_disclosures_show_equivalent_counts_cache_breakdown_zero_and_unknown(compare):
    page = comparison_page(connect=False) if compare else viewer_page(connect=False)
    tail = r"""
const base={schema_version:'token-usage:1',protocol:'openai_chat',usage_available:true,
 uncached_input_tokens:50,cache_creation_input_tokens:20,cache_read_input_tokens:30,
 output_tokens:15,unique_input_tokens:70,total_tokens:115,llm_calls:1,reasoning_tokens:8};
base.stages=[{...base,stage:'<script>unsafe</script>',calls:1}];
const rows=[{name:'CS',result:{runtime:{token_usage:base}}},
 {name:'Claude',result:{runtime:{usage:{input_tokens:120,cache_creation_input_tokens:25750,
  cache_read_input_tokens:322722,output_tokens:4508},num_turns:20}}},
 {name:'Zero',result:{runtime:{token_usage:{...base,protocol:'none',llm_calls:0,
  uncached_input_tokens:0,cache_creation_input_tokens:0,cache_read_input_tokens:0,
  unique_input_tokens:0,output_tokens:0,total_tokens:0,stages:[]}}}},
 {name:'Unknown',result:{runtime:{model_requested:'unknown'}}}];
function nodes(n){return [n,...n.children.flatMap(nodes)];}
const rendered=runtimeTable(rows),all=nodes(rendered);
const disclosures=all.filter(n=>n.tag==='details' && n.className==='token-disclosure');
console.log(JSON.stringify({summaries:disclosures.map(n=>n.children[0].textContent),
 text:JSON.stringify(rendered),unsafe:all.some(n=>n.tag==='script'),
 unknown:effectiveTokens(resolveTokenUsage({}))}));
"""
    result = run_js(page.split("<script>", 1)[1].split("</script>", 1)[0], tail)
    assert result["summaries"] == ["93", "69,088", "0"]
    assert result["unknown"] is None and not result["unsafe"]
    assert all(
        label in result["text"]
        for label in (
            "Input",
            "Cached",
            "Output",
            "LLM",
            "25,870",
            "322,722",
            "353,100",
            "<script>unsafe</script>",
        )
    )


@pytest.mark.parametrize("compare", [False, True])
def test_overall_disclosures_use_saved_cohort_means_and_show_failed_execution_totals(compare):
    page = comparison_page(connect=False) if compare else viewer_page(connect=False)
    usage = {
        "schema_version": "token-usage:1",
        "queries_with_usage": 2,
        "completed_queries": 3,
        "all_executed_with_usage": 3,
        "all_executed_queries": 4,
        "completed": {
            key: {"mean": value}
            for key, value in {
                "uncached_input_tokens": 120,
                "cache_creation_input_tokens": 25750,
                "cache_read_input_tokens": 322722,
                "output_tokens": 4508,
                "unique_input_tokens": 25870,
                "total_tokens": 353100,
                "llm_calls": 20,
            }.items()
        },
        "all_executed_sum": {"total_tokens": 800000, "llm_calls": 45},
    }
    summary = {"routes": {"codegen": {"queries": 3, "completed": 2, "token_usage": usage}}}
    if compare:
        call = (
            "renderSnapshot("
            + json.dumps({"meta": {"reports": [{"name": "A", "summary": summary}]}, "records": []})
            + ");"
        )
        root = "roots.reports"
    else:
        call = "renderSummary(" + json.dumps(summary) + ");"
        root = "roots.summary"
    tail = (
        call
        + r"""
function nodes(n){return [n,...n.children.flatMap(nodes)];}
const all=nodes(ROOT);
const disclosures=all.filter(n=>n.tag==='details' && n.className==='token-disclosure');
console.log(JSON.stringify({summaries:disclosures.map(n=>n.children[0].textContent),text:JSON.stringify(ROOT)}));
""".replace("ROOT", root)
    )
    result = run_js(page.split("<script>", 1)[1].split("</script>", 1)[0], tail)
    assert result["summaries"] == ["69,088 /题"]
    assert "800,000" in result["text"] and "45" in result["text"]
    assert (
        "2/3" in result["text"]
    )  # Incomplete usage coverage is visible, not silently averaged as zero.
