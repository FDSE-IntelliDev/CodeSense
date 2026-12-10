"""Multiple saved reports align by query identity, never by result position."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from urllib.request import urlopen

import pytest


def _case(query_id, *, score=1.0, status="completed", commit="abc", query="find run"):
    gold = {"gold_files": ["A.java"], "gold_functions": [], "gold_classes": []}
    evaluation = {
        "query": query,
        "answer": [{"file": "A.java"}],
        "trace_answer": [],
        "routes": {
            "search": {
                "metrics": {
                    **gold,
                    "file_recall": score,
                    "query_plus_trace_answer": {**gold, "file_recall": score},
                },
                "hits": [],
                "elapsed": 0.1,
            }
        },
    }
    if status == "skipped":
        evaluation.update(skipped=True, skip_reason="no gold", routes={})
    elif status == "error":
        evaluation["routes"] = {"search": {"error": "failed", "hits": []}}
    return {
        "query_id": query_id,
        "repo": "demo/repo",
        "base_commit": commit,
        "evaluation": evaluation,
    }


def _report(path: Path, cases, **config) -> Path:
    path.write_text(
        json.dumps(
            {
                "cases": cases,
                "config": {
                    "routes": ["search"],
                    "search_limit": 20,
                    "include_test_files": False,
                    **config,
                },
            }
        )
    )
    return path


def test_aligns_union_by_id_and_preserves_each_report_route(tmp_path) -> None:
    from evaluation.viewer.comparison import read_comparison_reports

    a = _report(tmp_path / "a.json", [_case("q2", score=0.2), _case("q1", score=0.1)])
    b = _report(tmp_path / "b.json", [_case("q1", score=0.9), _case("q3")])
    snapshot = read_comparison_reports({"CodeSense": a, "Baseline": b})
    assert [r["query_id"] for r in snapshot["records"]] == ["q2", "q1", "q3"]
    q2, q1, q3 = snapshot["records"]
    assert [r["status"] for r in q2["results"]] == ["completed", "missing"]
    assert [r["status"] for r in q3["results"]] == ["missing", "completed"]
    assert [r["result"]["metrics"]["file_recall"] for r in q1["results"]] == [0.1, 0.9]
    assert [r["name"] for r in q1["results"]] == ["CodeSense / search", "Baseline / search"]
    assert q1["comparable"] is True


@pytest.mark.parametrize("ids", [["q", "q"], [None], [""]])
def test_rejects_ambiguous_query_identity(tmp_path, ids) -> None:
    from evaluation.viewer.comparison import read_comparison_reports

    report = _report(tmp_path / "bad.json", [_case(q) for q in ids])
    with pytest.raises(ValueError, match="query_id"):
        read_comparison_reports({"bad": report})


@pytest.mark.parametrize("difference", ["commit", "query", "gold", "budget", "test_files"])
def test_inconsistent_cases_are_visible_but_not_comparable(tmp_path, difference) -> None:
    from evaluation.viewer.comparison import read_comparison_reports

    second = _case("q")
    config = {}
    if difference == "commit":
        second["base_commit"] = "different"
    elif difference == "query":
        second["evaluation"]["query"] = "different"
    elif difference == "gold":
        second["evaluation"]["answer"] = [{"file": "B.java"}]
    else:
        config = {"search_limit": 10} if difference == "budget" else {"include_test_files": True}
    a = _report(tmp_path / "a.json", [_case("q")])
    b = _report(tmp_path / "b.json", [second], **config)
    record = read_comparison_reports({"A": a, "B": b})["records"][0]
    assert record["comparable"] is False and record["warnings"]
    assert len(record["results"]) == 2


def test_error_skipped_and_success_zero_keep_distinct_states(tmp_path) -> None:
    from evaluation.viewer.comparison import read_comparison_reports

    reports = {
        name: _report(tmp_path / f"{name}.json", [_case("q", status=status, score=0)])
        for name, status in [("zero", "completed"), ("skip", "skipped"), ("error", "error")]
    }
    rows = read_comparison_reports(reports)["records"][0]["results"]
    assert [row["status"] for row in rows] == ["completed", "skipped", "error"]
    assert rows[0]["result"]["metrics"]["file_recall"] == 0
    assert "metrics" not in rows[2]["result"]


def test_different_effective_metric_gold_disables_highlighting(tmp_path) -> None:
    from evaluation.viewer.comparison import read_comparison_reports

    first, second = _case("q"), _case("q")
    first["evaluation"]["routes"]["search"]["metrics"]["gold_files"] = ["A.java"]
    second["evaluation"]["routes"]["search"]["metrics"]["gold_files"] = ["B.java"]
    reports = {
        "A": _report(tmp_path / "a.json", [first]),
        "B": _report(tmp_path / "b.json", [second]),
    }
    record = read_comparison_reports(reports)["records"][0]
    assert not record["comparable"]
    assert any("gold" in warning for warning in record["warnings"])


@pytest.mark.parametrize("missing", ["answer", "trace_answer", "effective_gold"])
def test_missing_gold_is_unknown_not_evidence_of_equal_gold(tmp_path, missing) -> None:
    from evaluation.viewer.comparison import read_comparison_reports

    cases = [_case("q"), _case("q")]
    for case in cases:
        if missing == "effective_gold":
            del case["evaluation"]["routes"]["search"]["metrics"]["gold_files"]
        else:
            del case["evaluation"][missing]
    paths = {str(i): _report(tmp_path / f"{i}.json", [case]) for i, case in enumerate(cases)}
    record = read_comparison_reports(paths)["records"][0]
    assert not record["comparable"] and record["warnings"]


def test_reader_preserves_comparison_identity_and_config(tmp_path) -> None:
    from evaluation.viewer.reports import read_evaluation_report

    report = _report(tmp_path / "a.json", [_case("q")], latency_scope="cli_command")
    snapshot = read_evaluation_report(report)
    assert snapshot["records"][0]["base_commit"] == "abc"
    assert snapshot["meta"]["include_test_files"] is False
    assert snapshot["meta"]["latency_scope"] == "cli_command"


def test_comparison_server_serves_custom_page_and_aligned_snapshot(tmp_path) -> None:
    from evaluation.viewer.comparison import start_comparison_viewer

    path = _report(tmp_path / "a.json", [_case("q")])
    viewer = start_comparison_viewer({"A": path}, port=0)
    try:
        with urlopen(viewer.url, timeout=2) as response:  # noqa: S310 -- loopback
            page = response.read().decode()
        with urlopen(viewer.url + "/api/snapshot", timeout=2) as response:  # noqa: S310
            snapshot = json.load(response)
        assert "对比指标" in page
        assert snapshot["records"][0]["query_id"] == "q"
        assert snapshot["meta"]["reports"][0]["name"] == "A"
    finally:
        viewer.close()


@pytest.mark.parametrize(
    "mismatch,missing_counts,unknown_timing",
    [
        (False, False, False),
        (True, False, False),
        (False, True, False),
        (False, False, True),
    ],
)
def test_comparison_page_executes_tables_details_and_safe_highlighting(
    tmp_path,
    mismatch,
    missing_counts,
    unknown_timing,
) -> None:
    from evaluation.viewer.comparison import comparison_page, read_comparison_reports

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node required for the dependency-free DOM fixture")
    a = _case("q", score=0, query="find <img src=x onerror=alert(1)>")
    b = _case("q", query=a["evaluation"]["query"], commit="wrong" if mismatch else "abc")
    for case in (a, b):
        case["evaluation"]["routes"]["search"].update(
            primary={"metrics": {"file_recall": 0}, "hits": []},
            script="answer = top(candidates, 20)",
            latency_scope=None if unknown_timing else "test_scope",
        )
        case["evaluation"]["routes"]["search"]["metrics"].update(
            at_k={
                "20": {"file_recall": 0.5, "function_recall": None, "class_recall": None, "mrr": 1}
            },
            gold_files=["A.java"],
            matched_files=[],
        )
        if missing_counts:
            case["evaluation"]["routes"]["search"]["hits"] = None
    if unknown_timing:
        a["evaluation"]["routes"]["search"]["elapsed"] = 0.2
    paths = {"A": _report(tmp_path / "a.json", [a]), "B": _report(tmp_path / "b.json", [b])}
    snapshot = read_comparison_reports(paths)
    script = comparison_page().split("<script>", 1)[1].split("</script>", 1)[0]
    harness = """
const vm = require('node:vm');
const fs = require('node:fs');
const input = JSON.parse(fs.readFileSync(0,'utf8'));
class Node {
 constructor(tag) { this.tag=tag; this.children=[]; this.style={}; this.textContent=''; }
 append(...nodes) { this.children.push(...nodes); }
 replaceChildren(...nodes) { this.children=nodes; }
 setAttribute(name,value) { (this.attributes ||= {})[name]=String(value); }
 addEventListener(name,fn) { (this.listeners ||= {})[name]=fn; }
}
const roots={};
global.document={createElement:tag=>new Node(tag),createElementNS:(ns,tag)=>new Node(tag),
 getElementById:id=>roots[id] ||= new Node(id)};
global.EventSource=class {addEventListener() {} close() {}};
vm.runInThisContext(input.script);
renderSnapshot(input.snapshot);
console.log(JSON.stringify(roots));
"""
    completed = subprocess.run(
        [node, "-e", harness],
        input=json.dumps({"script": script, "snapshot": snapshot}),
        text=True,
        capture_output=True,
        check=True,
    )
    rendered = completed.stdout
    assert "A / search" in rendered and "B / search" in rendered
    assert "File Recall" in rendered and "Function F1" in rendered
    assert "MRR" in rendered and "query + trace" in rendered
    assert "补齐前 primary" in rendered and "answer = top(candidates, 20)" in rendered
    assert "未命中 A.java" in rendered
    assert "<img src=x onerror=alert(1)>" in rendered
    assert '"tag":"img"' not in rendered
    assert '"textContent":"—"' in rendered
    assert ('"className":"best"' in rendered) is (not mismatch)

    def nodes(value, tag):
        if not isinstance(value, dict):
            return []
        return ([value] if value.get("tag") == tag else []) + [
            item for child in value.get("children", []) for item in nodes(child, tag)
        ]

    first_table = nodes(json.loads(rendered)["records"], "table")[0]
    body_rows = nodes(first_table, "tbody")[0]["children"]
    if missing_counts:
        assert [row["children"][-1]["textContent"] for row in body_rows] == ["—", "—"]
    if unknown_timing:
        assert all(row["children"][-2].get("className") != "best" for row in body_rows)
