"""Execute the shared overall summary table across viewer entry points."""

import json

import pytest

from evaluation.viewer.live import viewer_page
from evaluation.viewer.page import unified_page
from evaluation.viewer.reports import normalise_evaluation_report
from tests.unit.evaluation.test_unified_viewer_page import run_js


def _summary():
    return {
        "routes": {
            "lexical": {"queries": 4, "completed": 3, "file_recall": 0.1},
            "planned": {"queries": 4, "completed": 3, "file_recall": 0.2},
            "codegen": {
                "queries": 4,
                "completed": 3,
                "observed_file_precision": 0.8,
                "file_recall": 0.6,
                "file_f1": 0.7,
                "function_precision": 0.75,
                "function_recall": 0.5,
                "function_f1": 0.65,
                "class_precision": 0.6,
                "class_recall": 0.4,
                "class_f1": 0.55,
                "mrr": 0.9,
                "file_mrr": 0.9,
                "function_mrr": 0.5,
                "class_mrr": 0.4,
                "primary": {
                    "queries": 2,
                    "observed_file_precision": 0,
                    "file_recall": 0.3,
                    "file_f1": 0.2,
                    "function_precision": 0.5,
                    "function_recall": 0.25,
                    "function_f1": 0.35,
                    "class_precision": 0.4,
                    "class_recall": 0.2,
                    "class_f1": 0.3,
                    "mrr": 0.45,
                    "file_mrr": 0.45,
                    "function_mrr": 0.25,
                    "class_mrr": 0.2,
                },
            },
            "ultra-codegen": {
                "queries": 4,
                "completed": 4,
                "file_recall": 0.75,
                "primary": {"queries": 3, "file_recall": 0.35},
            },
        }
    }


_READ_TABLES = r"""
function allNodes(node){return [node,...node.children.flatMap(allNodes)];}
const tables=allNodes(roots.summary).filter(node=>node.tag==='table' &&
 node.className.includes('summary-overview'));
console.log(JSON.stringify(tables.map(table=>({
 headers:allNodes(table).filter(node=>node.tag==='th').map(node=>node.textContent),
 rows:allNodes(table).filter(node=>node.tag==='tr' && node.children.some(c=>c.tag==='td'))
   .map(row=>row.children.map(cell=>cell.textContent))
}))));
"""


@pytest.mark.parametrize("mode", ["live", "saved", "compare"])
def test_overall_table_separates_final_and_primary_with_recorded_query_counts(mode):
    summary = _summary()
    snapshot = normalise_evaluation_report(
        {
            "cases": [],
            "summary": summary["routes"],
            "config": {"routes": ["lexical", "planned", "codegen"]},
        }
    )
    page = viewer_page() if mode == "live" else unified_page()
    script = page.split("<script>", 1)[1].split("</script>", 1)[0]
    if mode == "live":
        script = (
            r"""
global.EventSource=class{constructor(){global.stream=this;this.listeners={};}
 addEventListener(name,fn){this.listeners[name]=fn;}};
"""
            + script
        )
        tail = "stream.listeners.summary({data:" + json.dumps(json.dumps(summary)) + "});"
    elif mode == "saved":
        tail = "await unifiedApp.ready;singleUI.apply(" + json.dumps(snapshot) + ");"
    else:
        payload = {
            "mode": "compare",
            "selected": [{"source": "A", "path": "a.json"}, {"source": "B", "path": "b.json"}],
            "snapshot": {
                "records": [],
                "meta": {
                    "reports": [
                        {"name": "A", "summary": summary},
                        {"name": "B", "summary": summary},
                    ]
                },
            },
        }
        tail = r"""
await unifiedApp.ready;unifiedApp.setCatalog({reports:[{id:'a',source:'A',path:'a.json'},
 {id:'b',source:'B',path:'b.json'}]});
unifiedApp.setMode('compare');unifiedApp.choose('a',true);unifiedApp.choose('b',true);
global.fetch=async()=>({ok:true,json:async()=>(PAYLOAD)});await unifiedApp.load();
""".replace("PAYLOAD", json.dumps(payload))
    tables = run_js(script, tail + _READ_TABLES)
    assert len(tables) == (2 if mode == "compare" else 1)
    for table in tables:
        rows = table["rows"]
        assert [row[:2] for row in rows] == [
            ["lexical", "final"],
            ["planned", "final"],
            ["codegen", "final"],
            ["codegen", "primary"],
            ["ultra-codegen", "final"],
            ["ultra-codegen", "primary"],
        ]
        final, primary = rows[2:4]
        assert final[2] == "3" and primary[2] == "2"
        keys = [
            "observed_file_precision",
            "file_recall",
            "file_f1",
            "function_precision",
            "function_recall",
            "function_f1",
            "class_precision",
            "class_recall",
            "class_f1",
            "file_mrr",
            "function_mrr",
            "class_mrr",
        ]
        assert final[3 : 3 + len(keys)] == [
            f"{summary['routes']['codegen'][key]:.3f}" for key in keys
        ]
        assert primary[3 : 3 + len(keys)] == [
            f"{summary['routes']['codegen']['primary'][key]:.3f}" for key in keys
        ]
        assert final[-1] == primary[-1] == "—"  # Old reports have no recorded token costs.
        assert rows[4][4] == "0.750" and rows[5][4] == "0.350"


def test_summary_primary_missing_is_not_copied_or_zeroed_and_unknown_routes_remain_visible():
    page = viewer_page(connect=False)
    script = page.split("<script>", 1)[1].split("</script>", 1)[0]
    summary = {
        "routes": {
            "codegen": {"completed": 2, "file_recall": 0.8},
            "ultra-codegen": {"completed": 0, "file_recall": None},
            "custom": {
                "completed": 1,
                "file_recall": 0.4,
                "primary": {"queries": 1, "file_recall": 0.0},
            },
        }
    }
    table = run_js(script, "renderSummary(" + json.dumps(summary) + ");" + _READ_TABLES)[0]
    rows = table["rows"]
    assert rows[1][0] == "codegen" and "未记录" in rows[1][1]
    assert all(value == "—" for value in rows[1][2:])
    assert "未记录" in rows[3][1] and rows[2][2] == "0"
    assert rows[4][:2] == ["custom", "final"]
    assert rows[5][:3] == ["custom", "primary", "1"] and rows[5][4] == "0.000"
