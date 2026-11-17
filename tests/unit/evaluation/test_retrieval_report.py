"""Shared reports distinguish empty successes from failed commands."""


def test_empty_success_and_failure_are_counted_separately() -> None:
    from evaluation.retrieval_metrics import score_query
    from evaluation.retrieval_report import summarize

    metrics, _ = score_query([], [{"file": "A.java"}], [], include_test_files=False)
    cases = [
        {
            "evaluation": {
                "routes": {
                    "cg": {
                        "metrics": metrics,
                        "hits": [],
                        "route_fidelity": True,
                        "elapsed": 1.0,
                        "search_elapsed": 1.0,
                    }
                }
            }
        },
        {"evaluation": {"routes": {"cg": {"error": "timeout", "hits": []}}}},
    ]
    summary = summarize(cases, ["cg"])["cg"]
    assert summary["queries"] == 2
    assert summary["completed"] == 1
    assert summary["errors"] == 1
    assert summary["latency"]["search_elapsed"]["median"] == 1.0


def test_cli_elapsed_is_used_without_changing_legacy_elapsed() -> None:
    from evaluation.retrieval_report import summarize

    cases = [
        {
            "evaluation": {
                "routes": {
                    "cg": {
                        "metrics": {},
                        "route_fidelity": True,
                        "elapsed": 99,
                        "search_elapsed": value,
                    }
                }
            }
        }
        for value in (1.0, 3.0)
    ]
    assert summarize(cases, ["cg"])["cg"]["latency"]["search_elapsed"] == {
        "mean": 2.0,
        "median": 2.0,
        "p95": 3.0,
    }
    legacy = [
        {
            "evaluation": {
                "routes": {"old": {"metrics": {}, "route_fidelity": False, "elapsed": 4.0}}
            }
        }
    ]
    summary = summarize(legacy, ["old"])["old"]
    assert summary["degraded"] == 1
    assert summary["completed"] == 1
    assert summary["latency"]["search_elapsed"]["mean"] == 4.0


def test_new_summaries_skip_legacy_and_preserve_primary_counts() -> None:
    from evaluation.retrieval_report import summarize

    cases = []
    for recall, fn in [(1.0, 1.0), (0.0, None)]:
        metric = {
            "file_recall": recall,
            "at_k": {
                "5": {
                    "file_recall": recall,
                    "function_recall": fn,
                    "class_recall": None,
                    "mrr": recall,
                }
            },
        }
        cases.append(
            {
                "evaluation": {
                    "routes": {
                        "codegen": {
                            "metrics": metric,
                            "route_fidelity": True,
                            "primary": {"metrics": metric},
                            "retrieval_stats": {
                                "returned_count": 4,
                                "primary_returned_count": 2,
                                "backfill_count": 2,
                                "unique_file_count": 2,
                                "fill_ratio": 0.8,
                                "underfilled": True,
                            },
                        }
                    }
                }
            }
        )
    cases.append({"evaluation": {"routes": {"codegen": {"metrics": {}, "route_fidelity": False}}}})
    result = summarize(cases, ["codegen"])["codegen"]
    assert result["at_k"]["5"] == {
        "queries": 2,
        "function_queries": 1,
        "class_queries": 0,
        "file_recall": 0.5,
        "function_recall": 1,
        "class_recall": None,
        "mrr": 0.5,
    }
    assert result["retrieval_stats"]["queries"] == 2
    assert result["retrieval_stats"]["mean_primary_returned_count"] == 2
    assert result["retrieval_stats"]["backfilled_queries"] == 2
    assert result["primary"]["queries"] == 2
    assert result["primary"]["at_k"]["5"]["file_recall"] == 0.5
