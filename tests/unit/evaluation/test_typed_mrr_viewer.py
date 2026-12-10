"""Typed MRR values remain distinct in single and comparison views."""

import json

import pytest

from evaluation.viewer.comparison import compare_snapshots, comparison_page
from evaluation.viewer.live import viewer_page
from evaluation.viewer.reports import normalise_evaluation_report
from tests.unit.evaluation.test_unified_viewer_page import run_js


@pytest.mark.parametrize("compare", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
def test_all_viewer_metric_tables_show_three_mrrs_without_copying_legacy_into_symbols(
    compare, legacy
):
    values = (
        {"mrr": 0.5}
        if legacy
        else {"mrr": 0.5, "file_mrr": 0.5, "function_mrr": 0.25, "class_mrr": 0.0}
    )
    metrics = {**values, "at_k": {"5": values}}
    metrics["query_plus_trace_answer"] = {**metrics}
    summary = {**metrics, "queries": 1, "completed": 1, "primary": metrics}
    result = {"metrics": metrics, "primary": {"metrics": metrics}, "hits": []}
    snapshot = normalise_evaluation_report(
        {
            "config": {"routes": ["codegen"]},
            "summary": {"codegen": summary},
            "cases": [
                {"query_id": "q", "evaluation": {"query": "find", "routes": {"codegen": result}}}
            ],
        }
    )
    if compare:
        snapshot = compare_snapshots({"A": snapshot, "B": snapshot})
    page = comparison_page(connect=False) if compare else viewer_page(connect=False)
    call = "renderSnapshot" if compare else "applySnapshot"
    tail = (
        call
        + "("
        + json.dumps(snapshot)
        + r""");
function nodes(n){return [n,...n.children.flatMap(nodes)];}
const all=Object.values(roots).flatMap(nodes);
const tables=all.filter(n=>n.tag==='table').map(t=>({
 headers:nodes(t).filter(n=>n.tag==='th').map(n=>n.textContent),
 rows:nodes(t).filter(n=>n.tag==='tr' && n.children.some(c=>c.tag==='td'))
   .map(r=>r.children.map(c=>c.textContent))}));
console.log(JSON.stringify(tables));
"""
    )
    tables = run_js(page.split("<script>", 1)[1].split("</script>", 1)[0], tail)
    assert tables
    for table in tables:
        for label, wanted in [
            ("File MRR", "0.500"),
            ("Func MRR", "—" if legacy else "0.250"),
            ("Cls MRR", "—" if legacy else "0"),
        ]:
            assert label in table["headers"]
            index = table["headers"].index(label)
            # A primary summary without its own sample count still retains metrics.
            for row in table["rows"]:
                actual = row[index]
                assert actual == wanted or (wanted == "0" and actual == "0.000")
