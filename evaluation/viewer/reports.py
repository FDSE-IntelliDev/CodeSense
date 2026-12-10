"""Read and adapt saved evaluation reports without running searches."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from codesense.llm.usage import ATOM_FIELDS, TOKEN_USAGE_SCHEMA, extract_token_usage
from evaluation.retrieval_report import summarize_token_usage

from .live import LiveEvaluationViewer
from .mrr import complete_saved_mrr


def _mapping(value: object) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def read_evaluation_report(path: Path) -> dict[str, object]:
    """Load either saved report shape into the live page's snapshot format."""
    raw = json.loads(path.expanduser().read_text(encoding="utf-8"))
    return normalise_evaluation_report(raw)


def normalise_evaluation_report(raw: object) -> dict[str, object]:
    """Adapt saved reports and complete missing MRR without rerunning searches."""
    if not isinstance(raw, Mapping):
        raise ValueError("evaluation report must contain a JSON object")
    cases = raw.get("cases")
    if not isinstance(cases, list):
        raise ValueError("evaluation report cases must be an array")

    config = raw.get("config")
    summary = raw.get("summary")
    trace_coverage = raw.get("trace_coverage")
    meta = {
        "benchmark": raw.get("benchmark", ""),
        "routes": config.get("routes", []) if isinstance(config, Mapping) else [],
    }
    if isinstance(config, Mapping):
        for key in (
            "search_limit",
            "metric_cutoffs",
            "codegen_candidate_limit",
            "include_test_files",
            "source_scope_policy",
            "latency_scope",
            "model",
            "rerank_min_keep",
            "thinking",
        ):
            if key in config:
                meta[key] = config[key]
    records: list[dict[str, object]] = []
    for case_number, case in enumerate(cases, 1):
        if not isinstance(case, Mapping):
            raise ValueError(f"evaluation report case {case_number} must be an object")
        identity = {
            key: case[key]
            for key in ("query_id", "repo", "base_commit", "instance_id", "trajectory_id")
            if key in case
        }
        evaluation = case.get("evaluation")
        if isinstance(evaluation, Mapping):
            records.append({"key": str(case_number), **identity, "evaluation": dict(evaluation)})
            continue

        # Older reports placed several searches under one case. The page's
        # contract is one card per query, so flatten only this legacy shape.
        searches = case.get("searches")
        if not isinstance(searches, list):
            raise ValueError(f"evaluation report case {case_number} has no query results")
        for search_number, search in enumerate(searches, 1):
            if not isinstance(search, Mapping):
                raise ValueError(
                    f"evaluation report search {case_number}:{search_number} must be an object"
                )
            converted = dict(search)
            converted["answer"] = converted.pop("answers", [])
            converted["source_event_indices"] = converted.pop("event_indices", [])
            records.append(
                {
                    "key": f"{case_number}:{search_number}",
                    **identity,
                    "evaluation": converted,
                }
            )

    # Config is an ordering hint, not an allowlist: older metadata must not
    # hide newly added strategies from the catalog or single-report renderer.
    declared = meta["routes"]
    routes = (
        dict.fromkeys(name for name in declared if isinstance(name, str))
        if isinstance(declared, list)
        else {}
    )
    for record in records:
        actual = record["evaluation"].get("routes")
        if isinstance(actual, Mapping):
            routes.update(dict.fromkeys(actual))
    meta["routes"] = list(routes)

    summary_routes = complete_saved_mrr(
        records, summary if isinstance(summary, Mapping) else {}, meta
    )
    summary_routes = complete_saved_token_usage(records, summary_routes)
    return {
        "meta": meta,
        "records": records,
        "summary": {
            "routes": summary_routes,
            "trace_coverage": list(trace_coverage) if isinstance(trace_coverage, list) else [],
        },
    }


def complete_saved_token_usage(records: list[dict], summary_routes: Mapping) -> dict:
    """Derive missing usage in memory without altering raw provider telemetry."""
    grouped: dict[str, list[Mapping]] = {}
    for record in records:
        evaluation = record["evaluation"]
        routes = evaluation.get("routes")
        if not isinstance(routes, Mapping) or evaluation.get("skipped"):
            continue
        updated = dict(routes)
        for name, raw in routes.items():
            if not isinstance(raw, Mapping):
                continue
            runtime = raw.get("runtime")
            if isinstance(runtime, Mapping) and runtime.get("token_usage") is None:
                usage = extract_token_usage(runtime)
                if usage is not None:
                    updated[name] = {**raw, "runtime": {**runtime, "token_usage": usage.to_dict()}}
            grouped.setdefault(name, []).append(updated[name])
        evaluation["routes"] = updated
    result = dict(summary_routes)
    for name, rows in grouped.items():
        saved = result.get(name)
        saved = saved if isinstance(saved, Mapping) else {}
        prior = saved.get("token_usage")
        if "token_usage" not in saved and (usage := summarize_token_usage(rows)) is not None:
            result[name] = {**saved, "token_usage": usage}
        elif (
            isinstance(prior, Mapping)
            and prior.get("schema_version") == TOKEN_USAGE_SCHEMA
            and any(
                key not in prior
                for key in ("matched_gold_counts", "quality_evidence", "latency_evidence")
            )
            and (usage := summarize_token_usage(rows)) is not None
            and prior.get("queries_with_usage") == usage["queries_with_usage"]
            and prior.get("completed_queries") == usage["completed_queries"]
            and all(
                _mapping(_mapping(prior.get("completed")).get(key)).get("sum")
                == usage["completed"][key]["sum"]
                for key in ATOM_FIELDS
            )
        ):
            # Incrementally upgrade old normalized summaries only when their
            # saved cost cohort agrees; never replace existing measurements.
            result[name] = {
                **saved,
                "token_usage": {
                    **prior,
                    **{
                        key: usage[key]
                        for key in ("matched_gold_counts", "quality_evidence", "latency_evidence")
                        if key not in prior
                    },
                },
            }
    return result


def start_evaluation_viewer(path: Path, *, port: int = 8767) -> LiveEvaluationViewer:
    """Start the existing read-only page, preloaded from one saved report."""
    snapshot = read_evaluation_report(path)
    viewer = LiveEvaluationViewer.start(port=port, meta=snapshot["meta"])
    try:
        for record in snapshot["records"]:
            viewer.publish(record)
        viewer.finish(snapshot["summary"])
    except Exception:
        viewer.close()
        raise
    return viewer
