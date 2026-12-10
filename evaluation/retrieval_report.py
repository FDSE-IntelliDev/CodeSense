"""Shared trace coverage and route summaries for retrieval baselines."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

from codesense.llm.usage import TOKEN_USAGE_SCHEMA, extract_token_usage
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
            **_typed_mrr_summary(metrics),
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
                **_typed_mrr_summary(augmented),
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
        # Missing routes are placeholders in legacy quality summaries, not runs.
        token_usage = summarize_token_usage([result for result in results if result])
        if token_usage is not None:
            values["token_usage"] = token_usage
    return summary


def summarize_token_usage(results: Sequence[Mapping[str, object]]) -> dict | None:
    """Keep measured costs separate from missing data and include failed calls.

    Atomic-bucket statistics use the same fully measured cohort. Request counts
    can still be known when provider usage is missing, and retain their own count.
    """
    parsed = [
        (result, usage)
        for result in results
        if (usage := extract_token_usage(result.get("runtime"))) is not None
    ]
    if not parsed:
        return None
    completed = [usage for result, usage in parsed if "metrics" in result]
    measured = [usage for usage in completed if usage.usage_available]
    measured_metrics = [
        _mapping(result["metrics"])
        for result, usage in parsed
        if "metrics" in result and usage.usage_available
    ]
    all_measured = [usage for _, usage in parsed if usage.usage_available]
    fields = (
        "unique_input_tokens",
        "uncached_input_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
        "output_tokens",
        "total_tokens",
    )

    def stats(values):
        values = [value for value in values if value is not None]
        return {**_latency_stats(values), "sum": sum(values) if values else None}

    distributions = {key: stats([getattr(usage, key) for usage in measured]) for key in fields}
    distributions["llm_calls"] = stats([usage.llm_calls for usage in completed])
    reasoning = [usage.reasoning_tokens for usage in measured if usage.reasoning_tokens is not None]
    distributions["reasoning_tokens"] = {
        "mean": _mean(reasoning),
        "sum": sum(reasoning) if reasoning else None,
    }
    return {
        "schema_version": TOKEN_USAGE_SCHEMA,
        "queries_with_usage": len(measured),
        "all_executed_with_usage": len(all_measured),
        "queries_with_call_count": sum(usage.llm_calls is not None for usage in completed),
        "all_executed_with_call_count": sum(usage.llm_calls is not None for _, usage in parsed),
        "completed_queries": sum("metrics" in result for result in results),
        "all_executed_queries": len(results),
        "completed": distributions,
        **_usage_evidence(results),
        # Match the numerator's measured-query cohort exactly. Missing legacy
        # match arrays are unknown, including when no query reported usage.
        "matched_gold_counts": {
            kind: sum(len(metric[field]) for metric in measured_metrics)
            if measured_metrics
            and all(isinstance(metric.get(field), list) for metric in measured_metrics)
            else None
            for kind, field in (
                ("files", "matched_files"),
                ("functions", "matched_functions"),
                ("classes", "matched_classes"),
            )
        },
        "all_executed_sum": {
            **{
                key: sum(getattr(usage, key) for usage in all_measured) if all_measured else None
                for key in fields
            },
            "llm_calls": sum(usage.llm_calls for _, usage in parsed if usage.llm_calls is not None)
            if any(usage.llm_calls is not None for _, usage in parsed)
            else None,
        },
    }


def _usage_evidence(results: Sequence[Mapping[str, object]]) -> dict:
    """Keep actual quality/timing denominators, including missing legacy values."""
    valid = [result for result in results if "metrics" in result]

    def number(value):
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and value >= 0
        )

    quality = {}
    for name, field in (
        ("file_recall", "file_recall"),
        ("file_mrr", "file_mrr"),
        ("function_mrr", "function_mrr"),
        ("file_f1", "file_f1"),
        ("file20", "file_recall"),
        ("fn20", "function_recall"),
        ("cls20", "class_recall"),
    ):
        values = []
        for row in valid:
            metrics = _mapping(row["metrics"])
            if name.endswith("20"):
                metrics = _mapping(_mapping(metrics.get("at_k")).get("20"))
            value = metrics.get(field, metrics.get("mrr") if field == "file_mrr" else None)
            if number(value):
                values.append(value)
        quality[name] = {"queries": len(values), "mean": _mean(values)}
    latency = {}
    for key in ("wall_elapsed", "search_elapsed"):
        rows = [
            row
            for row in valid
            if number(row.get(key, row.get("elapsed") if key == "search_elapsed" else None))
        ]
        latency[key] = {
            "queries": len(rows),
            "scopes": sorted({str(row.get("latency_scope") or "") for row in rows}),
        }
    return {"quality_evidence": quality, "latency_evidence": latency}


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
                # Offline viewers may complete only MRR for a legacy prefix.
                # Its defined MRR still proves that type had scoreable gold.
                "function_queries": sum(
                    row.get("function_recall", row.get("function_mrr")) is not None for row in rows
                ),
                "class_queries": sum(
                    row.get("class_recall", row.get("class_mrr")) is not None for row in rows
                ),
                **_typed_mrr_summary(rows),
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
        **_typed_mrr_summary(metrics),
    }
    _add_ranked_summary(result, metrics)
    augmented = [_mapping(metric.get("query_plus_trace_answer")) for metric in metrics]
    result["query_plus_trace_answer"] = {
        **{key: _mean(row.get(key) for row in augmented) for key in keys},
        **_typed_mrr_summary(augmented),
    }
    _add_ranked_summary(result["query_plus_trace_answer"], augmented)
    return result


def _typed_mrr_summary(metrics: Sequence[Mapping[str, object]]) -> dict[str, float | None]:
    """Average only recorded, scoreable rows; legacy MRR is file-only."""
    return {
        "file_mrr": _mean(row.get("file_mrr", row.get("mrr")) for row in metrics),
        "function_mrr": _mean(row.get("function_mrr") for row in metrics),
        "class_mrr": _mean(row.get("class_mrr") for row in metrics),
    }


def _mean(values: Any) -> float | None:
    numbers = [float(value) for value in values if _finite_number(value)]
    return sum(numbers) / len(numbers) if numbers else None


def _latency_stats(values: Any) -> dict[str, float | None]:
    """Summarize completed task times; P95 uses nearest-rank selection."""
    numbers = sorted(float(value) for value in values if _finite_number(value))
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


def _finite_number(value: object) -> bool:
    """Ignore non-measurements rather than letting bool/NaN distort statistics."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


trace_coverage = _trace_coverage
summarize = _summarize
latency_stats = _latency_stats
