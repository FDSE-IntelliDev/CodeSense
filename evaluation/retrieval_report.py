"""Shared trace coverage and route summaries for retrieval baselines."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

from evaluation.retrieval_metrics import (
    _location_metrics,
    _mapping,
    _mappings,
    _merge_locations,
    _ratio,
    _scoreable_locations,
)


def _trace_coverage(
    cases: Sequence[Mapping[str, object]],
    routes: Sequence[str],
    *,
    include_test_files: bool,
) -> list[dict[str, object]]:
    """Measure how the union of each trace's query hits covers its final answer."""
    grouped: dict[tuple[str, str, str], list[Mapping[str, object]]] = {}
    for case in cases:
        trajectory = str(case.get("trajectory_id") or case.get("query_id") or "")
        key = (
            str(case.get("repo") or ""),
            str(case.get("instance_id") or ""),
            trajectory,
        )
        grouped.setdefault(key, []).append(case)

    coverage: list[dict[str, object]] = []
    for (repo, instance_id, trajectory_id), trace_cases in grouped.items():
        trace_answers = _merge_locations(
            *(
                _scoreable_locations(
                    _mappings(_mapping(case.get("evaluation")).get("trace_answer")),
                    include_test_files=include_test_files,
                )
                for case in trace_cases
            )
        )
        # Some mined traces have no patch-derived final answer. They cannot
        # contribute a meaningful coverage denominator, so keep them only in
        # per-query evaluation and omit them from this secondary aggregate.
        if not trace_answers:
            continue
        route_coverage: dict[str, object] = {}
        for route in routes:
            # A degraded query still returned hits, so end-to-end coverage counts
            # it; route fidelity is reported separately rather than used to drop
            # the fallback's contribution.
            completed_results = [
                result
                for case in trace_cases
                for evaluation in [_mapping(case.get("evaluation"))]
                if not evaluation.get("skipped")
                for result in [_mapping(_mapping(evaluation.get("routes")).get(route))]
                if "metrics" in result
            ]
            hits = [hit for result in completed_results for hit in _mappings(result.get("hits"))]
            metrics = _location_metrics(
                hits,
                trace_answers,
                include_test_files=include_test_files,
            )
            route_coverage[route] = {
                "completed_queries": len(completed_results),
                "faithful_queries": sum(
                    bool(result.get("route_fidelity")) for result in completed_results
                ),
                "matched_files": metrics["matched_files"],
                "matched_functions": metrics["matched_functions"],
                "matched_classes": metrics["matched_classes"],
                "file_recall": metrics["file_recall"],
                "function_recall": metrics["function_recall"],
                "class_recall": metrics["class_recall"],
            }
        coverage.append(
            {
                "repo": repo,
                "instance_id": instance_id,
                "trajectory_id": trajectory_id,
                "query_count": len(trace_cases),
                "trace_answer": trace_answers,
                "routes": route_coverage,
            }
        )
    return coverage


def _summarize(
    cases: Sequence[Mapping[str, object]],
    routes: Sequence[str],
    *,
    trace_coverage: Sequence[Mapping[str, object]] = (),
) -> dict[str, object]:
    summary: dict[str, object] = {}
    for route in routes:
        results = [
            route_result
            for case in cases
            for evaluation in [_mapping(case.get("evaluation"))]
            if not evaluation.get("skipped")
            for route_result in [_mapping(_mapping(evaluation.get("routes")).get(route))]
        ]
        valid = [result for result in results if "metrics" in result]
        faithful = [result for result in valid if result.get("route_fidelity")]
        metrics = [_mapping(result.get("metrics")) for result in valid]
        augmented = [_mapping(metric.get("query_plus_trace_answer")) for metric in metrics]
        trace_metrics = [
            _mapping(_mapping(trace.get("routes")).get(route)) for trace in trace_coverage
        ]
        summary[route] = {
            "queries": len(results),
            "completed": len(valid),
            "errors": sum("error" in result for result in results),
            # Route fidelity is reported apart from retrieval quality: `completed`
            # counts every search that returned hits (faithful or degraded), while
            # `degraded` isolates how many fell back to another route.
            "degraded": len(valid) - len(faithful),
            "route_fidelity": _ratio(len(faithful), len(valid)),
            "latency": {
                "wall_elapsed": _latency_stats(result.get("wall_elapsed") for result in valid),
                "search_elapsed": _latency_stats(
                    result.get("search_elapsed", result.get("elapsed")) for result in valid
                ),
                "faithful_wall_elapsed": _latency_stats(
                    result.get("wall_elapsed") for result in faithful
                ),
            },
            "observed_file_precision": _mean(
                metric.get("observed_file_precision") for metric in metrics
            ),
            "file_recall": _mean(metric.get("file_recall") for metric in metrics),
            "file_f1": _mean(metric.get("file_f1") for metric in metrics),
            "mrr": _mean(metric.get("mrr") for metric in metrics),
            "function_precision": _mean(metric.get("function_precision") for metric in metrics),
            "function_recall": _mean(metric.get("function_recall") for metric in metrics),
            "function_f1": _mean(metric.get("function_f1") for metric in metrics),
            "class_precision": _mean(metric.get("class_precision") for metric in metrics),
            "class_recall": _mean(metric.get("class_recall") for metric in metrics),
            "class_f1": _mean(metric.get("class_f1") for metric in metrics),
            "query_plus_trace_answer": {
                "observed_file_precision": _mean(
                    metric.get("observed_file_precision") for metric in augmented
                ),
                "file_recall": _mean(metric.get("file_recall") for metric in augmented),
                "file_f1": _mean(metric.get("file_f1") for metric in augmented),
                "mrr": _mean(metric.get("mrr") for metric in augmented),
                "function_precision": _mean(
                    metric.get("function_precision") for metric in augmented
                ),
                "function_recall": _mean(metric.get("function_recall") for metric in augmented),
                "function_f1": _mean(metric.get("function_f1") for metric in augmented),
                "class_precision": _mean(metric.get("class_precision") for metric in augmented),
                "class_recall": _mean(metric.get("class_recall") for metric in augmented),
                "class_f1": _mean(metric.get("class_f1") for metric in augmented),
            },
            "trace_answer_coverage": {
                "traces": len(trace_metrics),
                "file_recall": _mean(metric.get("file_recall") for metric in trace_metrics),
                "function_recall": _mean(metric.get("function_recall") for metric in trace_metrics),
                "class_recall": _mean(metric.get("class_recall") for metric in trace_metrics),
            },
        }
        values = summary[route]
        _add_ranked_summary(values, metrics)
        _add_ranked_summary(values["query_plus_trace_answer"], augmented)
        stats = [
            _mapping(result.get("retrieval_stats"))
            for result in valid
            if "retrieval_stats" in result
        ]
        if stats:
            values["retrieval_stats"] = {
                "queries": len(stats),
                **{
                    f"mean_{key}": _mean(row.get(key) for row in stats)
                    for key in (
                        "returned_count",
                        "primary_returned_count",
                        "backfill_count",
                        "unique_file_count",
                        "fill_ratio",
                    )
                },
                "underfilled_queries": sum(bool(row.get("underfilled")) for row in stats),
                "backfilled_queries": sum(bool(row.get("backfill_count")) for row in stats),
                "zero_hit_queries": sum(row.get("returned_count") == 0 for row in stats),
            }
        primary = [
            _mapping(_mapping(result.get("primary")).get("metrics"))
            for result in valid
            if "metrics" in _mapping(result.get("primary"))
        ]
        if primary:
            values["primary"] = _primary_summary(primary)
    return summary


def _add_ranked_summary(destination: dict, metrics: Sequence[Mapping[str, object]]) -> None:
    """Aggregate recorded prefixes only; old reports are not fabricated zeros."""
    grouped: dict[str, list[Mapping[str, object]]] = {}
    for metric in metrics:
        for k, value in _mapping(metric.get("at_k")).items():
            grouped.setdefault(k, []).append(_mapping(value))
    if grouped:
        destination["at_k"] = {
            k: {
                "queries": len(rows),
                "function_queries": sum(row.get("function_recall") is not None for row in rows),
                "class_queries": sum(row.get("class_recall") is not None for row in rows),
                **{
                    key: _mean(row.get(key) for row in rows)
                    for key in (
                        "file_recall",
                        "function_recall",
                        "class_recall",
                        "mrr",
                    )
                },
            }
            for k, rows in sorted(grouped.items(), key=lambda item: int(item[0]))
        }


def _primary_summary(metrics: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """Separate original successful codegen quality from end-to-end fallback."""
    keys = (
        "observed_file_precision",
        "file_recall",
        "file_f1",
        "mrr",
        "function_precision",
        "function_recall",
        "function_f1",
        "class_precision",
        "class_recall",
        "class_f1",
    )
    result: dict[str, object] = {
        "queries": len(metrics),
        **{key: _mean(row.get(key) for row in metrics) for key in keys},
    }
    _add_ranked_summary(result, metrics)
    augmented = [_mapping(metric.get("query_plus_trace_answer")) for metric in metrics]
    result["query_plus_trace_answer"] = {
        key: _mean(row.get(key) for row in augmented) for key in keys
    }
    _add_ranked_summary(result["query_plus_trace_answer"], augmented)
    return result


def _mean(values: Any) -> float | None:
    numbers = [float(value) for value in values if isinstance(value, (int, float))]
    return sum(numbers) / len(numbers) if numbers else None


def _latency_stats(values: Any) -> dict[str, float | None]:
    """Summarize completed task times; P95 uses nearest-rank selection."""
    numbers = sorted(float(value) for value in values if isinstance(value, (int, float)))
    if not numbers:
        return {"mean": None, "median": None, "p95": None}
    size = len(numbers)
    middle = size // 2
    median = numbers[middle] if size % 2 else (numbers[middle - 1] + numbers[middle]) / 2
    return {
        "mean": sum(numbers) / size,
        "median": median,
        "p95": numbers[math.ceil(0.95 * size) - 1],
    }


trace_coverage = _trace_coverage
summarize = _summarize
latency_stats = _latency_stats
