"""Shared, dependency-free trace retrieval scoring and gold validation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from codesense.lang.paths import is_test_source

_GOLD_FIELDS = ("answer", "trace_answer", "candidate_answers")
_GLOB_CHARS = frozenset("*?[]")


def normalise_metric_cutoffs(cutoffs: Sequence[int], *, limit: int) -> tuple[int, ...]:
    """Validate before side effects; cutoffs never enlarge the retrieval budget."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError("SEARCH_LIMIT must be a positive integer")
    if any(isinstance(k, bool) or not isinstance(k, int) or k <= 0 for k in cutoffs):
        raise ValueError("metric cutoffs must be positive integers")
    ordered = tuple(sorted(set(cutoffs)))
    if ordered and ordered[-1] > limit:
        raise ValueError("metric cutoff exceeds SEARCH_LIMIT")
    return ordered


def retrieval_stats(
    hits: Sequence[object],
    *,
    requested_limit: int,
    primary_count: int | None = None,
) -> dict[str, object]:
    """Expose raw element budgets separately from unique file coverage."""
    normalise_metric_cutoffs((), limit=requested_limit)
    count = len(hits)
    primary = count if primary_count is None else primary_count
    if count > requested_limit:
        raise ValueError("returned hits exceed requested limit")
    if isinstance(primary, bool) or not isinstance(primary, int) or not 0 <= primary <= count:
        raise ValueError("primary_count must be between zero and returned count")
    return {
        "budget_unit": "code_element",
        "requested_limit": requested_limit,
        "primary_returned_count": primary,
        "backfill_count": count - primary,
        "returned_count": count,
        "unique_file_count": len({_hit_file(hit) for hit in hits} - {""}),
        "fill_ratio": count / requested_limit,
        "underfilled": count < requested_limit,
    }


def search_retrieval_stats(
    result: Mapping[str, Any],
    *,
    requested_limit: int,
) -> dict[str, object]:
    """Count lexical additions surviving rerank in both live and saved reports.

    The writer labels hits by symbol ID. Rerank can drop primary hits and
    promote other pool members, so the pre-rerank primary size cannot be
    subtracted from the final length. Legacy reports may lack source labels.
    """

    def non_lexical_count(rows, fallback):
        if all(hit.get("source") for hit in rows):
            return sum(hit["source"] != "lexical_backfill" for hit in rows)
        return fallback

    hits = result["hits"]
    previous = result.get("retrieval_stats") or {}
    primary = non_lexical_count(hits, previous.get("primary_returned_count"))
    stats = retrieval_stats(hits, requested_limit=requested_limit, primary_count=primary)
    pre = (result.get("pre_rerank") or {}).get("hits", ())
    if pre:
        # accepted_count describes the original S5 suffix, before pruning.
        accepted = (result.get("supplementation") or {}).get("accepted_count", 0)
        before = non_lexical_count(pre, len(pre) - accepted)
        if not 0 <= before <= len(pre):
            raise ValueError("accepted_count must be between zero and pre-rerank count")
        stats.update(
            primary_count_before_rerank=before,
            backfill_count_before_rerank=len(pre) - before,
            primary_count_after_rerank=stats["primary_returned_count"],
            backfill_count_after_rerank=stats["backfill_count"],
        )
    return stats


def _prefix_metrics(
    hits: Sequence[object],
    metrics: Mapping[str, object],
    cutoffs: Sequence[int],
) -> dict[str, object]:
    """Scan raw positions once, retaining the existing gold matching semantics."""
    gold_files = set(_strings(metrics.get("gold_files")))
    gold_functions = {
        (str(p["file"]), str(p["function"])) for p in _mappings(metrics.get("gold_functions"))
    }
    gold_classes = {
        (str(p["file"]), str(p["class"])) for p in _mappings(metrics.get("gold_classes"))
    }
    matched_files: set[str] = set()
    matched_functions: set[tuple[str, str]] = set()
    matched_classes: set[tuple[str, str]] = set()
    first_rank: int | None = None
    first_function_rank: int | None = None
    first_class_rank: int | None = None
    offset = 0
    result = {}
    for k in cutoffs:
        while offset < min(k, len(hits)):
            hit = hits[offset]
            offset += 1
            file = _hit_file(hit)
            if file in gold_files:
                matched_files.add(file)
                if first_rank is None:
                    first_rank = offset
            function = (file, _hit_callable_name(hit, file=file))
            if function in gold_functions:
                matched_functions.add(function)
                if first_function_rank is None:
                    first_function_rank = offset
            class_name = _hit_class_name(hit, file=file)
            if _hit_kind(hit) == "class" and (file, class_name) in gold_classes:
                matched_classes.add((file, class_name))
                if first_class_rank is None:
                    first_class_rank = offset
        result[str(k)] = {
            "file_recall": _ratio(len(matched_files), len(gold_files)),
            "function_recall": _ratio(len(matched_functions), len(gold_functions))
            if gold_functions
            else None,
            "class_recall": _ratio(len(matched_classes), len(gold_classes))
            if gold_classes
            else None,
            "mrr": _reciprocal_rank(first_rank),  # Legacy alias for file_mrr.
            "file_mrr": _reciprocal_rank(first_rank),
            "function_mrr": _reciprocal_rank(first_function_rank) if gold_functions else None,
            "class_mrr": _reciprocal_rank(first_class_rank) if gold_classes else None,
        }
    return result


def _gold_problems(record: Mapping[str, object], root: Path) -> list[dict[str, str]]:
    """List every gold path that is a glob or absent from the checked-out tree.

    Deduplicated by path so a file listed as both primary and bonus gold is
    reported once, under the first field that names it.
    """
    problems: list[dict[str, str]] = []
    seen: set[str] = set()
    for field_name in _GOLD_FIELDS:
        for location in _mappings(record.get(field_name)):
            file = _path(location.get("file"))
            if not file or file in seen:
                continue
            seen.add(file)
            reason = _gold_path_problem(file, root)
            if reason is not None:
                problems.append({"file": file, "reason": reason, "field": field_name})
    return problems


def _gold_path_problem(file: str, root: Path) -> str | None:
    """Classify one gold path: ``glob``, ``missing``, or None when it is valid."""
    if any(character in file for character in _GLOB_CHARS):
        return "glob"
    if not (root / file).exists():
        return "missing"
    return None


def _primary_gold_invalid(
    usable_answers: Sequence[Mapping[str, object]],
    problems: Sequence[Mapping[str, str]],
) -> bool:
    """True when any scoreable primary gold path cannot be trusted."""
    invalid = {problem["file"] for problem in problems}
    return any(_path(answer.get("file")) in invalid for answer in usable_answers)


def _score(
    hits: Sequence[object],
    answers: Sequence[Mapping[str, object]],
    candidate_answers: Sequence[Mapping[str, object]],
    *,
    trace_answers: Sequence[Mapping[str, object]] = (),
    include_test_files: bool,
    metric_cutoffs: Sequence[int] = (),
) -> tuple[dict[str, object], list[str]]:
    """Score query gold, the augmented gold, and trace-only bonus coverage."""
    primary = _location_metrics(hits, answers, include_test_files=include_test_files)
    trace = _location_metrics(hits, trace_answers, include_test_files=include_test_files)
    augmented = _location_metrics(
        hits,
        (*answers, *trace_answers),
        include_test_files=include_test_files,
    )
    gold_file_set = set(_strings(primary.get("gold_files")))
    trace_file_set = set(_strings(trace.get("gold_files"))) - gold_file_set
    candidate_files = (
        set(
            _unique(
                _path(answer.get("file"))
                for answer in _scoreable_locations(
                    candidate_answers,
                    include_test_files=include_test_files,
                )
            )
        )
        - gold_file_set
        - trace_file_set
    )
    hit_paths = [_hit_file(hit) for hit in hits]
    labels = [
        (
            "gold_hit"
            if path in gold_file_set
            else "trace_answer_hit"
            if path in trace_file_set
            else "candidate_hit"
            if path in candidate_files
            else "unlabeled_hit"
        )
        for path in hit_paths
    ]
    metrics = dict(primary)
    if metric_cutoffs:
        # The caller validates its requested budget separately; underfilled
        # lists still get every requested cutoff, including cutoffs above N.
        cutoffs = normalise_metric_cutoffs(metric_cutoffs, limit=max(metric_cutoffs))
        metrics["at_k"] = _prefix_metrics(hits, primary, cutoffs)
        augmented["at_k"] = _prefix_metrics(hits, augmented, cutoffs)
    metrics["query_plus_trace_answer"] = augmented
    metrics["trace_answer"] = {
        "files": trace["gold_files"],
        "functions": trace["gold_functions"],
        "classes": trace["gold_classes"],
        "matched_files": trace["matched_files"],
        "matched_functions": trace["matched_functions"],
        "matched_classes": trace["matched_classes"],
        "file_recall": trace["file_recall"],
        "function_recall": trace["function_recall"],
        "class_recall": trace["class_recall"],
    }
    return metrics, labels


def _location_metrics(
    hits: Sequence[object],
    locations: Sequence[Mapping[str, object]],
    *,
    include_test_files: bool,
) -> dict[str, object]:
    """Compute one consistent metric set for a collection of answer locations."""
    gold_locations = _scoreable_locations(
        locations,
        include_test_files=include_test_files,
    )
    gold_files = _unique(_path(location.get("file")) for location in gold_locations)
    gold_file_set = set(gold_files)
    hit_paths = [_hit_file(hit) for hit in hits]
    hit_files = _unique(hit_paths)
    hit_file_set = set(hit_files)
    matched_files = [file for file in gold_files if file in hit_file_set]
    first_gold_rank = next(
        (index for index, path in enumerate(hit_paths, 1) if path in gold_file_set),
        None,
    )

    gold_functions = _unique_pairs(
        (
            _path(location.get("file")),
            _function_name(function, qualified=_path(location.get("file")).lower().endswith(".py")),
        )
        for location in gold_locations
        for function in _strings(location.get("functions"))
    )
    hit_functions = _unique_pairs(
        (_hit_file(hit), _hit_callable_name(hit, file=_hit_file(hit))) for hit in hits
    )
    hit_function_set = set(hit_functions)
    matched_functions = [pair for pair in gold_functions if pair in hit_function_set]
    file_precision = _ratio(len(matched_files), len(hit_files))
    file_recall = _ratio(len(matched_files), len(gold_files))
    function_precision = (
        _ratio(len(matched_functions), len(hit_functions)) if gold_functions else None
    )
    function_recall = (
        _ratio(len(matched_functions), len(gold_functions)) if gold_functions else None
    )
    gold_classes = _unique_pairs(
        (_path(location.get("file")), name)
        for location in gold_locations
        for name in _strings(location.get("classes"))
    )
    # Method hits sharing a class name do not prove the class was retrieved.
    hit_classes = _unique_pairs(
        (_hit_file(hit), _hit_class_name(hit, file=_hit_file(hit)))
        for hit in hits
        if _hit_kind(hit) == "class"
    )
    hit_class_set = set(hit_classes)
    matched_classes = [pair for pair in gold_classes if pair in hit_class_set]
    class_precision = _ratio(len(matched_classes), len(hit_classes)) if gold_classes else None
    class_recall = _ratio(len(matched_classes), len(gold_classes)) if gold_classes else None
    # Preserve raw element positions: unrelated files/types still occupy ranks.
    # Identity matching is shared with recall, including Python qualified names.
    gold_function_set, gold_class_set = set(gold_functions), set(gold_classes)
    first_function_rank = (
        next(
            (
                rank
                for rank, hit in enumerate(hits, 1)
                if (_hit_file(hit), _hit_callable_name(hit, file=_hit_file(hit)))
                in gold_function_set
            ),
            None,
        )
        if gold_functions
        else None
    )
    first_class_rank = (
        next(
            (
                rank
                for rank, hit in enumerate(hits, 1)
                if _hit_kind(hit) == "class"
                and (_hit_file(hit), _hit_class_name(hit, file=_hit_file(hit))) in gold_class_set
            ),
            None,
        )
        if gold_classes
        else None
    )
    return {
        "gold_files": gold_files,
        "gold_functions": [_pair_dict(pair) for pair in gold_functions],
        "matched_files": matched_files,
        "matched_functions": [_pair_dict(pair) for pair in matched_functions],
        "gold_classes": [_class_pair_dict(pair) for pair in gold_classes],
        "matched_classes": [_class_pair_dict(pair) for pair in matched_classes],
        "observed_file_precision": file_precision,
        "file_recall": file_recall,
        "file_f1": _f1(file_precision, file_recall),
        "first_gold_rank": first_gold_rank,
        "mrr": _reciprocal_rank(first_gold_rank),  # Legacy alias for file_mrr.
        "file_mrr": _reciprocal_rank(first_gold_rank),
        "function_mrr": _reciprocal_rank(first_function_rank) if gold_functions else None,
        "class_mrr": _reciprocal_rank(first_class_rank) if gold_classes else None,
        "function_precision": function_precision,
        "function_recall": function_recall,
        "function_f1": _f1(function_precision, function_recall),
        "class_precision": class_precision,
        "class_recall": class_recall,
        "class_f1": _f1(class_precision, class_recall),
    }


def _reciprocal_rank(rank: int | None) -> float:
    """A scoreable query with no match contributes zero to its type's mean."""
    return 1 / rank if rank is not None else 0.0


def _is_test_file(file: str) -> bool:
    return is_test_source(_path(file))


def _path(value: object) -> str:
    return str(value or "").strip().replace("\\", "/").removeprefix("./")


def _function_name(value: object, *, qualified: bool = False) -> str:
    name = str(value or "").strip().split("(", 1)[0].strip()
    return name if qualified else name.rsplit(".", 1)[-1]


def _hit_lexical_name(hit: object, *, file: str) -> str:
    """Prefer explicit Python identity, never infer an absent method owner."""
    name = _hit_name(hit)
    if not file.lower().endswith(".py"):
        return name
    qualified = _hit_value(hit, "qualified_name")
    if qualified:
        return qualified
    if "." in name:
        return name
    container = _hit_value(hit, "container")
    return f"{container}.{name}" if container and name else name


def _hit_callable_name(hit: object, *, file: str) -> str:
    """Share callable identity between total and prefix scoring."""
    return _function_name(_hit_lexical_name(hit, file=file), qualified=file.lower().endswith(".py"))


def _hit_class_name(hit: object, *, file: str) -> str:
    """Preserve a Python nested class owner without changing the Java contract."""
    return _hit_lexical_name(hit, file=file)


def _hit_value(hit: object, field: str) -> str:
    value = hit.get(field, "") if isinstance(hit, Mapping) else getattr(hit, field, "")
    return str(value or "")


def _mappings(value: object) -> tuple[Mapping[str, object], ...]:
    return tuple(item for item in _sequence(value) if isinstance(item, Mapping))


def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _hit_file(hit: object) -> str:
    """Read a normalized hit path from either runtime objects or saved mappings."""
    value = hit.get("file") if isinstance(hit, Mapping) else getattr(hit, "file", "")
    return _path(value)


def _hit_name(hit: object) -> str:
    """Read a hit name from either runtime objects or saved mappings."""
    value = hit.get("name") if isinstance(hit, Mapping) else getattr(hit, "name", "")
    return str(value or "")


def _hit_kind(hit: object) -> str:
    """Read the symbol kind from runtime hits or saved JSON hits."""
    value = hit.get("kind") if isinstance(hit, Mapping) else getattr(hit, "kind", "")
    return str(value or "")


def _integers(value: object) -> tuple[int, ...]:
    return tuple(
        item for item in _sequence(value) if isinstance(item, int) and not isinstance(item, bool)
    )


def _strings(value: object) -> tuple[str, ...]:
    return tuple(item for item in _sequence(value) if isinstance(item, str) and item.strip())


def _sequence(value: object) -> Sequence[object]:
    return value if isinstance(value, Sequence) and not isinstance(value, (str, bytes)) else ()


def _unique(values: Any) -> list[str]:
    return list(dict.fromkeys(value for value in values if value))


def _unique_pairs(values: Any) -> list[tuple[str, str]]:
    return list(dict.fromkeys(pair for pair in values if all(pair)))


def _merge_locations(
    *groups: Sequence[Mapping[str, object]],
) -> list[dict[str, object]]:
    """Union answer locations by file while preserving first-seen order."""
    merged: dict[str, dict[str, list[str]]] = {}
    for group in groups:
        for location in group:
            file = _path(location.get("file"))
            if not file:
                continue
            names = merged.setdefault(file, {"functions": [], "classes": []})
            for key in ("functions", "classes"):
                for name in _strings(location.get(key)):
                    if name not in names[key]:
                        names[key].append(name)
    return [{"file": file, **names} for file, names in merged.items()]


def _scoreable_locations(
    locations: Sequence[Mapping[str, object]],
    *,
    include_test_files: bool,
) -> list[dict[str, object]]:
    """Return revision-valid gold while preserving legacy benchmark support.

    New benchmarks annotate every location. A missing file is excluded
    completely; an existing file remains valid file-level gold while only
    functions explicitly marked present contribute function-level gold.
    Records without the annotations retain the previous scoring behaviour.
    """
    scoreable: list[dict[str, object]] = []
    for location in locations:
        file = str(location.get("file") or "")
        if location.get("file_exist") is False:
            continue
        if not include_test_files and _is_test_file(file):
            continue
        functions = list(_strings(location.get("functions")))
        existence = location.get("function_exist")
        if isinstance(existence, Mapping):
            functions = [function for function in functions if existence.get(function) is True]
        classes = list(_strings(location.get("classes")))
        class_existence = location.get("class_exist")
        if isinstance(class_existence, Mapping):
            classes = [name for name in classes if class_existence.get(name) is True]
        scoreable.append({**dict(location), "functions": functions, "classes": classes})
    return scoreable


def _pair_dict(pair: tuple[str, str]) -> dict[str, str]:
    return {"file": pair[0], "function": pair[1]}


def _class_pair_dict(pair: tuple[str, str]) -> dict[str, str]:
    return {"file": pair[0], "class": pair[1]}


def _ratio(numerator: int, denominator: int) -> float:
    return numerator / denominator if denominator else 0.0


def _f1(precision: float | None, recall: float | None) -> float | None:
    """Return the harmonic mean, preserving an undefined metric as ``None``."""
    if precision is None or recall is None:
        return None
    total = precision + recall
    return 2 * precision * recall / total if total else 0.0


score_query = _score
location_metrics = _location_metrics
gold_problems = _gold_problems
primary_gold_invalid = _primary_gold_invalid
scoreable_locations = _scoreable_locations
mapping_records = _mappings
