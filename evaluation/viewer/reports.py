"""Read and adapt saved evaluation reports without running searches."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from .live import LiveEvaluationViewer


def read_evaluation_report(path: Path) -> dict[str, object]:
    """Load either saved report shape into the live page's snapshot format."""
    raw = json.loads(path.expanduser().read_text(encoding="utf-8"))
    return normalise_evaluation_report(raw)


def normalise_evaluation_report(raw: object) -> dict[str, object]:
    """Adapt an already-read report without reopening a path or changing scores."""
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
            "latency_scope",
            "model",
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

    return {
        "meta": meta,
        "records": records,
        "summary": {
            "routes": dict(summary) if isinstance(summary, Mapping) else {},
            "trace_coverage": list(trace_coverage) if isinstance(trace_coverage, list) else [],
        },
    }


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
