"""Saved hits allow missing MRR to be filled without rerunning retrieval."""

import copy
import json

import pytest

from evaluation.viewer.reports import normalise_evaluation_report, read_evaluation_report


def _report():
    gold = {
        "gold_files": ["A.java"],
        "gold_functions": [{"file": "A.java", "function": "run"}],
        "gold_classes": [{"file": "A.java", "class": "A"}],
    }
    hits = [
        {"file": "X.java", "name": "run", "kind": "method"},
        {"file": "A.java", "name": "other", "kind": "method"},
        {"file": "A.java", "name": "run", "kind": "method"},
        {"file": "A.java", "name": "A", "kind": "class"},
    ]
    metrics = {
        **gold,
        "mrr": 0.5,
        "file_recall": 0.9,
        "at_k": {"2": {"mrr": 0.5}},
        "query_plus_trace_answer": gold,
    }
    return {
        "config": {"routes": ["codegen"], "metric_cutoffs": [2, 4]},
        "summary": {"codegen": {"file_recall": 0.9, "mrr": 0.5}},
        "cases": [
            {
                "query_id": "q",
                "evaluation": {
                    "answer": [{"file": "wrong.java"}],
                    "routes": {
                        "codegen": {
                            "metrics": metrics,
                            "hits": hits,
                            "primary": {"metrics": metrics, "hits": hits[:3]},
                        }
                    },
                },
            }
        ],
    }


def test_saved_effective_gold_drives_final_primary_prefix_and_summary_without_file_writes(tmp_path):
    path = tmp_path / "report.json"
    path.write_text(json.dumps(_report()))
    before = path.read_bytes()
    snapshot = read_evaluation_report(path)
    result = snapshot["records"][0]["evaluation"]["routes"]["codegen"]
    for metrics in [result["metrics"], result["metrics"]["query_plus_trace_answer"]]:
        assert metrics["file_mrr"] == 0.5
        assert metrics["function_mrr"] == 1 / 3
        assert metrics["class_mrr"] == 0.25
    assert result["metrics"]["at_k"]["2"]["function_mrr"] == 0
    assert result["metrics"]["at_k"]["4"]["class_mrr"] == 0.25
    assert result["primary"]["metrics"]["class_mrr"] == 0
    summary = snapshot["summary"]["routes"]["codegen"]
    assert summary["function_mrr"] == 1 / 3 and summary["class_mrr"] == 0.25
    assert summary["primary"]["class_mrr"] == 0
    assert summary["query_plus_trace_answer"]["class_mrr"] == 0.25
    assert summary["at_k"]["2"]["function_mrr"] == 0
    assert summary["at_k"]["2"]["function_queries"] == 1
    assert summary["file_recall"] == 0.9 and result["metrics"]["file_recall"] == 0.9
    assert path.read_bytes() == before


def test_existing_values_including_null_are_preserved_and_input_is_not_mutated():
    raw = _report()
    raw["cases"][0]["evaluation"]["routes"]["codegen"]["metrics"].update(
        function_mrr=0.8, class_mrr=None
    )
    raw["summary"]["codegen"].update(function_mrr=0.7, class_mrr=None)
    before = copy.deepcopy(raw)
    snapshot = normalise_evaluation_report(raw)
    metrics = snapshot["records"][0]["evaluation"]["routes"]["codegen"]["metrics"]
    assert metrics["function_mrr"] == 0.8 and metrics["class_mrr"] is None
    assert snapshot["summary"]["routes"]["codegen"]["function_mrr"] == 0.7
    assert snapshot["summary"]["routes"]["codegen"]["class_mrr"] is None
    assert raw == before


@pytest.mark.parametrize("has_hits", [False, True])
def test_missing_inputs_are_not_zeroed_but_explicit_empty_hits_are_scored(has_hits):
    result = {"metrics": {"mrr": 0.5}}
    if has_hits:
        result["hits"] = []
    raw = {
        "cases": [
            {
                "evaluation": {
                    "answer": [{"file": "A.py", "functions": ["A.run"]}],
                    "routes": {"search": result, "failed": {"error": "timeout"}},
                }
            }
        ]
    }
    snapshot = normalise_evaluation_report(raw)
    routes = snapshot["records"][0]["evaluation"]["routes"]
    assert routes["search"]["metrics"]["file_mrr"] == 0.5
    if has_hits:
        assert routes["search"]["metrics"]["function_mrr"] == 0
        assert routes["search"]["metrics"]["class_mrr"] is None
    else:
        assert "function_mrr" not in routes["search"]["metrics"]
    assert routes["failed"] == {"error": "timeout"}


def test_unknown_gold_is_not_invented_and_raw_existence_flags_are_respected():
    raw = {
        "cases": [
            {
                "evaluation": {
                    "answer": [
                        {"file": "gone.py", "functions": ["run"], "file_exist": False},
                        {"file": "A.py", "functions": ["run"], "function_exist": {"run": False}},
                    ],
                    "routes": {
                        "search": {"hits": [], "metrics": {}},
                        "unknown": {"hits": [], "metrics": {"gold_files": ["A.py"]}},
                    },
                }
            }
        ]
    }
    unknown = {
        "cases": [
            {
                "evaluation": {
                    "routes": {"search": {"hits": [], "metrics": {"gold_files": ["A.py"]}}}
                }
            }
        ]
    }
    metrics = normalise_evaluation_report(raw)["records"][0]["evaluation"]["routes"]["search"][
        "metrics"
    ]
    assert metrics["function_mrr"] is None
    metrics = normalise_evaluation_report(unknown)["records"][0]["evaluation"]["routes"]["search"][
        "metrics"
    ]
    assert "function_mrr" not in metrics and "class_mrr" not in metrics
