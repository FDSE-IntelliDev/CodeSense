"""Shared reports distinguish empty successes from failed commands."""


def test_report_numeric_stats_ignore_booleans_and_nonfinite_values():
    from evaluation.retrieval_report import _mean, latency_stats

    values = [True, False, float("nan"), float("inf"), 1, 3]
    assert _mean(values) == 2
    assert latency_stats(values) == {"mean": 2, "median": 2, "p95": 3}
    assert _mean([False]) is None


def test_matched_gold_counts_use_only_completed_measured_query_cohort():
    from codesense.llm.usage import zero_token_usage
    from evaluation.retrieval_report import summarize_token_usage

    metrics = {
        "matched_files": ["A"],
        "matched_functions": [{"file": "A", "function": "f"}],
        "matched_classes": [],
    }
    measured = {"metrics": metrics, "runtime": {"token_usage": zero_token_usage().to_dict()}}
    rows = [
        measured,
        measured,
        {"metrics": metrics},
        {"error": "failed", "runtime": measured["runtime"]},
    ]
    usage = summarize_token_usage(rows)
    assert usage["matched_gold_counts"] == {"files": 2, "functions": 2, "classes": 0}
    assert summarize_token_usage([{"metrics": {}, "runtime": measured["runtime"]}])[
        "matched_gold_counts"
    ] == {"files": None, "functions": None, "classes": None}


def test_token_summary_retains_quality_and_per_result_latency_evidence():
    from codesense.llm.usage import zero_token_usage
    from evaluation.retrieval_report import summarize_token_usage

    runtime = {"token_usage": zero_token_usage().to_dict()}
    summary = summarize_token_usage(
        [
            {
                "metrics": {"file_recall": 1},
                "runtime": runtime,
                "wall_elapsed": 0.01,
                "latency_scope": "scope-a",
            },
            {
                "metrics": {"file_recall": None},
                "runtime": runtime,
                "wall_elapsed": 0.02,
                "latency_scope": "scope-b",
            },
        ]
    )
    assert summary["quality_evidence"]["file_recall"] == {"queries": 1, "mean": 1}
    assert summary["latency_evidence"]["wall_elapsed"] == {
        "queries": 2,
        "scopes": ["scope-a", "scope-b"],
    }


def test_token_coverage_excludes_routes_that_were_not_executed():
    from codesense.llm.usage import zero_token_usage
    from evaluation.retrieval_report import summarize

    cases = [
        {
            "evaluation": {
                "routes": {
                    "r": {"metrics": {}, "runtime": {"token_usage": zero_token_usage().to_dict()}}
                }
            }
        },
        {"evaluation": {"routes": {"other": {"metrics": {}}}}},
    ]
    summary = summarize(cases, ["r"])["r"]["token_usage"]
    assert summary["all_executed_queries"] == summary["completed_queries"] == 1


def test_token_usage_summary_separates_missing_success_and_known_failed_costs():
    from codesense.llm.usage import normalize_openai_usage
    from evaluation.retrieval_report import summarize

    known = normalize_openai_usage(
        {"prompt_tokens": 100, "completion_tokens": 20}, calls=2
    ).to_dict()
    failed = normalize_openai_usage(
        {"prompt_tokens": 50, "completion_tokens": 10}, calls=1
    ).to_dict()
    unknown = normalize_openai_usage(None, calls=3).to_dict()
    results = [
        {"metrics": {}, "runtime": {"token_usage": known}},
        {"metrics": {}},
        {"error": "failed after a request", "runtime": {"token_usage": failed}},
        {"error": "no provider usage", "runtime": {"token_usage": unknown}},
    ]
    cases = [{"evaluation": {"routes": {"r": result}}} for result in results]
    summary = summarize(cases, ["r"])["r"]["token_usage"]
    assert summary["queries_with_usage"] == 1
    assert summary["all_executed_with_usage"] == 2
    assert summary["completed"]["total_tokens"] == {
        "mean": 120,
        "median": 120,
        "p95": 120,
        "sum": 120,
    }
    assert summary["all_executed_sum"]["total_tokens"] == 180
    assert (
        summary["all_executed_sum"]["llm_calls"] == 6
    )  # Failed unknown-usage requests are still counted.
    assert summary["completed"]["reasoning_tokens"] == {"mean": None, "sum": None}


def test_typed_mrr_macro_averages_use_each_types_gold_and_preserve_primary() -> None:
    from evaluation.retrieval_metrics import score_query
    from evaluation.retrieval_report import summarize

    cases = []
    for hits, gold in [
        (
            [{"file": "A", "name": "run", "kind": "method"}],
            [{"file": "A", "functions": ["run"], "classes": ["A"]}],
        ),
        ([], [{"file": "B"}]),
    ]:
        metrics, _ = score_query(hits, gold, [], include_test_files=False, metric_cutoffs=(5,))
        cases.append(
            {
                "evaluation": {
                    "routes": {"cg": {"metrics": metrics, "primary": {"metrics": metrics}}}
                }
            }
        )
    cases.append({"evaluation": {"routes": {"cg": {"error": "timeout"}}}})
    summary = summarize(cases, ["cg"])["cg"]
    for row in [
        summary,
        summary["at_k"]["5"],
        summary["primary"],
        summary["primary"]["at_k"]["5"],
        summary["query_plus_trace_answer"],
    ]:
        assert row["file_mrr"] == 0.5
        assert row["function_mrr"] == 1
        assert row["class_mrr"] == 0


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
        "file_mrr": 0.5,
        "function_mrr": None,
        "class_mrr": None,
    }
    assert result["retrieval_stats"]["queries"] == 2
    assert result["retrieval_stats"]["mean_primary_returned_count"] == 2
    assert result["retrieval_stats"]["backfilled_queries"] == 2
    assert result["primary"]["queries"] == 2
    assert result["primary"]["at_k"]["5"]["file_recall"] == 0.5
