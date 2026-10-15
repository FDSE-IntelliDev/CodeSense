"""Merge search episodes into one task-level, evidence-scoped answer."""

from __future__ import annotations

from dataclasses import dataclass

from evaluation.function_grounding import FunctionGrounder
from evaluation.models import CodeLocation, SearchTaskSegment, TraceCase, UsageEvidence
from evaluation.trace_search import (
    SearchEpisode,
    find_search_episodes,
    parse_episode_candidates,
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
) -> SupervisedTask | None:
    """Score only selected events while retaining every global search producer."""
    selected = frozenset(segment.event_ids)
    episodes = tuple(
        episode
        for episode in find_search_episodes(case.events).episodes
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
    )
    selected_keys = {_episode_key(episode) for episode in episodes}
    scored = [item for item in scoped.episodes if _episode_key(item.episode) in selected_keys]

    # Collect candidates from all selected searches, including ones with no
    # later use; the lower-level supervision omits those episodes entirely.
    candidate_files: dict[str, None] = {}
    for episode in episodes:
        for candidate in parse_episode_candidates(episode, case.repo):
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


def _episode_key(episode: SearchEpisode) -> tuple[object, ...]:
    """Identify a call even when two searches share an assistant event."""
    return (
        episode.anchor_event,
        episode.tool_call.id,
        tuple(event.index for event in episode.result_events),
    )
