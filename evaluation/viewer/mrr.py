"""Complete missing MRR in memory using saved retrieval evidence only."""

from collections.abc import Mapping

from evaluation.retrieval_metrics import _prefix_metrics, location_metrics
from evaluation.retrieval_report import summarize

_GOLD_KEYS = {
    "file_mrr": "gold_files",
    "function_mrr": "gold_functions",
    "class_mrr": "gold_classes",
}


def _mapping(value: object) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _complete_metrics(
    raw: Mapping,
    hits: object,
    answers: object,
    trace: object,
    *,
    include_tests: bool,
    cutoffs: list[int],
) -> dict:
    """Preserve recorded fields, including null; saved effective gold wins."""
    result = dict(raw)
    if "file_mrr" not in result and "mrr" in result:
        result["file_mrr"] = result["mrr"]
    if not isinstance(hits, list):
        return result

    at_k = _mapping(raw.get("at_k"))
    keys = {str(k) for k in cutoffs} | {str(k) for k in at_k if str(k).isdigit() and int(k) > 0}
    groups = [result, *(_mapping(at_k.get(k)) for k in keys)]
    augmented = raw.get("query_plus_trace_answer")
    if isinstance(augmented, Mapping):
        groups.extend(
            [augmented, *(_mapping(_mapping(augmented.get("at_k")).get(k)) for k in keys)]
        )
    # Modern reports already contain all scores: avoid matching their hits again.
    if all(all(key in group for key in _GOLD_KEYS) for group in groups):
        return result

    # Raw answers are a fallback only. They retain revision-existence flags and
    # are cleaned by the same scorer as evaluation, without opening repositories.
    fallback = (
        location_metrics([], answers, include_test_files=include_tests)
        if isinstance(answers, list)
        and any(not isinstance(raw.get(key), list) for key in _GOLD_KEYS.values())
        else {}
    )
    gold = {
        key: raw[key] if isinstance(raw.get(key), list) else fallback[key]
        for key in _GOLD_KEYS.values()
        if isinstance(raw.get(key), list) or key in fallback
    }
    known = {key for key, gold_key in _GOLD_KEYS.items() if gold_key in gold}
    # Include N for the full list; N=0 is scored as an empty prefix of length 1.
    full = max(1, len(hits))
    scores = _prefix_metrics(hits, gold, sorted({full, *(int(k) for k in keys)}))
    for key in known:
        result.setdefault(key, scores[str(full)][key])
    if keys:
        prefixes = dict(at_k)
        for k in keys:
            values = dict(_mapping(prefixes.get(k)))
            if "mrr" in values:
                values.setdefault("file_mrr", values["mrr"])
            for key in known:
                values.setdefault(key, scores[k][key])
            prefixes[k] = values
        result["at_k"] = prefixes

    if isinstance(augmented, Mapping):
        combined = (
            [*answers, *trace] if isinstance(answers, list) and isinstance(trace, list) else None
        )
        result["query_plus_trace_answer"] = _complete_metrics(
            augmented, hits, combined, None, include_tests=include_tests, cutoffs=cutoffs
        )
    return result


def _complete_summary(saved: Mapping, computed: Mapping) -> dict:
    """Add MRR fields recursively without replacing saved scores or counts."""
    result = dict(saved)
    for key in _GOLD_KEYS:
        if key not in result and key in computed:
            result[key] = computed[key]
    if "file_mrr" not in saved and "mrr" in saved:
        result["file_mrr"] = saved["mrr"]
    for key in ("primary", "query_plus_trace_answer", "at_k"):
        if key not in computed:
            continue
        old, new = _mapping(saved.get(key)), _mapping(computed[key])
        if key == "at_k":
            result[key] = {
                **old,
                **{
                    k: _complete_summary(_mapping(old.get(k)), _mapping(values))
                    for k, values in new.items()
                },
            }
        else:
            result[key] = _complete_summary(old, new)
    # Counts are required when no saved summary exists, but existing values win.
    for key in ("queries", "completed", "errors", "function_queries", "class_queries"):
        if key in computed:
            result.setdefault(key, computed[key])
    return result


def complete_saved_mrr(records: list[dict], route_summary: Mapping, meta: Mapping) -> dict:
    """Fill missing final/primary/prefix MRR and aggregate it for offline views.

    Caller-owned reports are never mutated: only the normalized record shells
    are updated, and score/result/summary dictionaries use copy-on-write.
    """
    include_tests = meta.get("include_test_files") is True
    cutoffs = [
        k
        for k in meta.get("metric_cutoffs", [])
        if isinstance(k, int) and not isinstance(k, bool) and k > 0
    ]
    active = set()
    for record in records:
        evaluation = record["evaluation"]
        if evaluation.get("skipped") or not isinstance(evaluation.get("routes"), Mapping):
            continue
        routes = dict(_mapping(evaluation.get("routes")))
        for name, raw in routes.items():
            raw = _mapping(raw)
            if not isinstance(raw.get("metrics"), Mapping):
                continue
            result = dict(raw)
            result["metrics"] = _complete_metrics(
                raw["metrics"],
                raw.get("hits"),
                evaluation.get("answer"),
                evaluation.get("trace_answer"),
                include_tests=include_tests,
                cutoffs=cutoffs,
            )
            primary = raw.get("primary")
            if isinstance(primary, Mapping) and isinstance(primary.get("metrics"), Mapping):
                result["primary"] = {
                    **primary,
                    "metrics": _complete_metrics(
                        primary["metrics"],
                        primary.get("hits"),
                        evaluation.get("answer"),
                        evaluation.get("trace_answer"),
                        include_tests=include_tests,
                        cutoffs=cutoffs,
                    ),
                }
            routes[name] = result
            if any(key in result["metrics"] for key in _GOLD_KEYS):
                active.add(name)
        evaluation["routes"] = routes
    if not active:
        return dict(route_summary)
    computed = summarize(records, sorted(active))
    return {
        **route_summary,
        **{
            name: _complete_summary(_mapping(route_summary.get(name)), computed[name])
            for name in active
        },
    }
