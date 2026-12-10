"""Compare saved overall metrics before the per-query cards."""

import json

import pytest

from evaluation.viewer.comparison import comparison_page
from evaluation.viewer.page import unified_page
from tests.unit.evaluation.test_unified_viewer_page import run_js


@pytest.mark.parametrize("unified", [False, True])
def test_comparison_starts_with_cross_report_totals_and_keeps_missing_values(unified):
    snapshot = {
        "meta": {
            "reports": [
                {
                    "name": "A<script>",
                    "summary": {
                        "routes": {
                            "ultra-codegen": {
                                "queries": 3,
                                "completed": 2,
                                "errors": 1,
                                "file_recall": 0.75,
                                "function_f1": 0,
                                "at_k": {"5": {"file_recall": 0.25}},
                                "primary": {"queries": 1, "file_recall": 0.5},
                                "query_plus_trace_answer": {"file_recall": 0.9},
                            }
                        }
                    },
                },
                {"name": "B", "meta": {"routes": ["search"]}, "summary": {}},
            ]
        },
        "records": [],
    }
    page = unified_page() if unified else comparison_page(connect=False)
    call = "compareUI.renderSnapshot" if unified else "renderSnapshot"
    tail = ("await unifiedApp.ready;" if unified else "") + call + "(SNAPSHOT);"
    tail += r"""
function nodes(node){return [node,...node.children.flatMap(nodes)];}
const tables=nodes(roots.reports).filter(n=>n.tag==='table' &&
 n.className==='summary-comparison');
console.log(JSON.stringify({tables:tables.map(t=>nodes(t).filter(n=>n.tag==='tr')
 .map(r=>r.children.map(c=>c.textContent))),text:JSON.stringify(roots.reports)}));
"""
    output = run_js(
        page.split("<script>", 1)[1].split("</script>", 1)[0],
        tail.replace("SNAPSHOT", json.dumps(snapshot)),
    )
    final, primary, augmented = output["tables"]
    assert final[1][:5] == ["A<script> / ultra-codegen", "final", "3", "2", "1"]
    assert final[1][6] == "0.750" and final[1][10] == "0"
    assert final[2][:2] == ["B / search", "final（未记录）"]
    assert all(value == "—" for value in final[2][2:])
    assert primary[1][1] == "primary" and primary[1][3] == "1"
    assert primary[1][6] == "0.500" and augmented[1][6] == "0.900"
    assert "Query @5" in output["text"]
    assert '"tag":"script"' not in output["text"]
    assert '"className":"best"' not in output["text"]
