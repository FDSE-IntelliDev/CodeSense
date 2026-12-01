"""Merge search episodes into one task-level, evidence-scoped answer."""

from __future__ import annotations

from dataclasses import dataclass

from evaluation.function_grounding import FunctionGrounder
from evaluation.models import CodeLocation, SearchTaskSegment, TraceCase, UsageEvidence
from evaluation.trace_evidence import TraceEvidenceCache
from evaluation.trace_search import (
    EpisodeDiscovery,
    resolve_search_candidates,
    supervise_search_episodes,
)


@dataclass(frozen=True, slots=True)
class SupervisedTask:
    answer: tuple[CodeLocation, ...]
    candidate_answers: tuple[CodeLocation, ...]
    usage_evidence: tuple[UsageEvidence, ...]
    search_event_indices: tuple[int, ...]
    result_event_indices: tuple[int, ...]


def supervise_search_task(
    case: TraceCase,
    segment: SearchTaskSegment,
    *,
    grounder: FunctionGrounder | None = None,
    strict_functions: bool = True,
    search_candidates: EpisodeDiscovery | None = None,
    evidence_cache: TraceEvidenceCache | None = None,
) -> SupervisedTask | None:
    """Score only selected events while retaining every global search producer."""
    if evidence_cache is not None:
        return _supervise_cached_task(segment, evidence_cache, search_candidates)
    selected = frozenset(segment.event_ids)
    if search_candidates is None:
        search_candidates = resolve_search_candidates(case)
    episodes = tuple(
        episode
        for episode in search_candidates.episodes
        if episode.anchor_event in selected
        and episode.result_events
        and all(event.index in selected for event in episode.result_events)
    )
    if not episodes:
        return None

    scoped = supervise_search_episodes(
        case,
        grounder=grounder,
        strict_functions=strict_functions,
        allowed_event_ids=selected,
        include_final_answer=False,
        deduplicate=False,
        search_candidates=search_candidates,
    )
    selected_keys = {episode.key for episode in episodes}
    scored = [item for item in scoped.episodes if item.episode.key in selected_keys]

    # Collect candidates from all selected searches, including ones with no
    # later use; the lower-level supervision omits those episodes entirely.
    candidate_files: dict[str, None] = {}
    for episode in episodes:
        for candidate in episode.candidates:
            candidate_files.setdefault(candidate.file, None)

    gold_functions: dict[str, list[str]] = {}
    gold_classes: dict[str, list[str]] = {}
    evidence: list[UsageEvidence] = []
    for item in scored:
        evidence.extend(item.usage_evidence)
        for answer in item.answer:
            functions = gold_functions.setdefault(answer.file, [])
            classes = gold_classes.setdefault(answer.file, [])
            for function in answer.functions:
                if function not in functions:
                    functions.append(function)
            for class_name in answer.classes:
                if class_name not in classes:
                    classes.append(class_name)
    if not gold_functions:
        return None

    return SupervisedTask(
        answer=tuple(
            CodeLocation(file, tuple(functions), tuple(gold_classes[file]))
            for file, functions in gold_functions.items()
        ),
        candidate_answers=tuple(
            CodeLocation(file, ()) for file in candidate_files if file not in gold_functions
        ),
        usage_evidence=tuple(dict.fromkeys(evidence)),
        search_event_indices=tuple(dict.fromkeys(episode.anchor_event for episode in episodes)),
        result_event_indices=tuple(
            dict.fromkeys(event.index for episode in episodes for event in episode.result_events)
        ),
    )


def _supervise_cached_task(
    segment: SearchTaskSegment,
    cache: TraceEvidenceCache,
    search_candidates: EpisodeDiscovery | None,
) -> SupervisedTask | None:
    """Match each selected search against later operations without replacing its owner."""
    discovery = search_candidates if search_candidates is not None else cache.search_candidates()
    selected = set(segment.event_ids)
    episodes = [
        ep
        for ep in discovery.episodes
        if ep.anchor_event in selected
        and ep.result_events
        and all(result.index in selected for result in ep.result_events)
    ]
    answer: dict[str, tuple[set[str], set[str]]] = {}
    candidates: dict[str, None] = {}
    evidence = []
    for episode in episodes:
        returned = max(result.index for result in episode.result_events)
        source_operations = [
            op
            for parsed in cache.get(episode.anchor_event).calls
            if parsed.call_id == episode.tool_call.id
            for op in parsed.operations
            if op.kind in {"search", "enumerate"}
        ]
        for candidate in episode.candidates:
            candidates.setdefault(candidate.file, None)
            pending_functions = set(candidate.functions)
            pending_classes = set(candidate.classes)
            scoped_candidate = bool(pending_functions or pending_classes)
            usages = list(cache.usages_after(candidate.file, returned))
            # A sequential operation inside the same call can confirm an earlier
            # search only when its own command position is evidenced.
            for source in source_operations:
                if source.file != candidate.file or source.command_index is None:
                    continue
                for parsed in cache.get(episode.anchor_event).calls:
                    if parsed.call_id != episode.tool_call.id:
                        continue
                    usages.extend(
                        op
                        for op in parsed.operations
                        if op.file == candidate.file
                        and op.kind in {"read", "edit"}
                        and op.command_index is not None
                        and op.command_index > source.command_index
                        and _ordered_output_evidence(source, op)
                    )
            for operation in usages:
                internal = (
                    operation.event_id == episode.anchor_event
                    and operation.call_id == episode.tool_call.id
                )
                if (
                    not internal and operation.event_id <= returned
                ) or operation.kind == "enumerate":
                    continue
                if operation.kind == "search" and not operation.targeted:
                    continue
                functions = tuple(n for n in operation.functions if n in pending_functions)
                classes = tuple(n for n in operation.classes if n in pending_classes)
                if (
                    scoped_candidate
                    and (operation.functions or operation.classes)
                    and not (functions or classes)
                ):
                    continue
                answer_functions, answer_classes = answer.setdefault(candidate.file, (set(), set()))
                answer_functions.update(functions)
                answer_classes.update(classes)
                kind = {"read": "opened", "edit": "edited", "search": "searched"}.get(
                    operation.kind, "referenced"
                )
                item = UsageEvidence(
                    candidate.file,
                    functions,
                    operation.event_id,
                    kind,
                    classes,
                    search_event_id=episode.anchor_event,
                    search_call_id=episode.tool_call.id,
                    search_result_event_ids=tuple(r.index for r in episode.result_events),
                    usage_call_id=operation.call_id,
                    usage_call_index=operation.call_index,
                    usage_result_event_ids=operation.result_event_ids,
                )
                if item not in evidence:
                    evidence.append(item)
                if operation.kind == "read" and not scoped_candidate:
                    pending_functions.update(operation.functions)
                    pending_classes.update(operation.classes)
    if not answer:
        return None
    return SupervisedTask(
        tuple(
            CodeLocation(file, tuple(sorted(names)), tuple(sorted(classes)))
            for file, (names, classes) in answer.items()
        ),
        tuple(CodeLocation(file, ()) for file in candidates if file not in answer),
        tuple(evidence),
        tuple(dict.fromkeys(ep.anchor_event for ep in episodes)),
        tuple(dict.fromkeys(result.index for ep in episodes for result in ep.result_events)),
    )


def _ordered_output_evidence(source, usage):
    """A later command must cite distinct, later lines of the same paired output."""
    first = [e for e in source.evidence if e.get("source") == "output"]
    later = [e for e in usage.evidence if e.get("source") == "output"]
    return bool(first and later) and all(
        a["result_event_id"] == b["result_event_id"] and a["end_line"] < b["start_line"]
        for a in first
        for b in later
    )
