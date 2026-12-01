"""Select auditable search-task event groups from an LLM response."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace

from evaluation.models import SearchTaskSegment, TraceCase, TraceEvent
from evaluation.trace_search import EpisodeDiscovery, find_search_episodes


@dataclass(frozen=True, slots=True)
class TaskSegmentation:
    segments: tuple[SearchTaskSegment, ...]
    skip_reasons: tuple[str, ...]


def build_segmentation_prompt(
    case: TraceCase,
    *,
    prompt_version: str,
    max_prompt_chars: int,
    discovery: EpisodeDiscovery | None = None,
) -> str:
    """Show recognized search pairs, excluding parallel non-search arguments."""
    episodes = (discovery or find_search_episodes(case.events, case=case)).episodes
    calls = {}
    for episode in episodes:
        calls.setdefault(episode.anchor_event, []).append(episode.tool_call)
    search_ids = {
        index
        for episode in episodes
        for index in (episode.anchor_event, *(result.index for result in episode.result_events))
    }
    hints = "\n".join(
        f"action {episode.anchor_event} -> result "
        + ", ".join(str(event.index) for event in episode.result_events)
        for episode in episodes
    )
    events = "\n".join(
        rendered
        for event in case.events
        if event.index in search_ids
        if (
            rendered := render_trace_event(
                replace(
                    event, tool_calls=tuple(calls[event.index]), tool_name=None, tool_input=None
                )
                if event.index in calls
                else event
            )
        )
    )
    language = case.language.title()
    prompt = f"""Extract independent code-search tasks from this {language} coding-agent trace.

Prompt version: {prompt_version}
Issue statement:
{case.issue_statement}

Recognized code-search action/result pairs (hints, not an exhaustive list):
{hints or "(none)"}

Recognized search events and their paired outputs in original order:
{events or "(none)"}

Return one JSON object only:
{{"tasks":[{{"event_ids":[...],"summary":"one brief task description"}}]}}
Emit only code-location tasks. Group the supplied search calls and paired results
by investigative intent. Return only their original event IDs. Later use is
verified separately and is not required for segmentation.
Parallel tool results are paired by call ID. Selected events may have gaps. Event
IDs refer to the original trace and may be sparse. Group repeated searches
serving one semantic goal; keep different search goals separate.
Do not emit implementation, test-running, build, or git-history tasks. A task summary
describes what code to locate, not a fix to make. If none qualify, return
{{"tasks":[]}}. Do not assign the final finish response. Do not output queries
or code answers.
""".strip()
    if len(prompt) > max_prompt_chars:
        raise ValueError("trace_too_large")
    return prompt


def parse_task_segments(
    case: TraceCase,
    raw: str | None,
    *,
    search_only: bool = False,
    discovery: EpisodeDiscovery | None = None,
) -> TaskSegmentation:
    """Validate model-selected event IDs against actual search/result binding."""
    payload = _json_object(raw)
    if not isinstance(payload, dict) or not isinstance(payload.get("tasks"), list):
        return TaskSegmentation((), ("invalid_model_json",))

    by_id = {event.index: event for event in case.events}
    discovery = discovery or find_search_episodes(case.events, case=case)
    anchors = {episode.anchor_event for episode in discovery.episodes}
    found: list[tuple[int, SearchTaskSegment]] = []
    reasons: list[str] = []
    owned_searches: set[int] = set()

    for task in payload["tasks"]:
        if not isinstance(task, dict):
            reasons.append("invalid_task")
            continue
        ids = task.get("event_ids")
        summary = task.get("summary")
        if (
            not isinstance(ids, list)
            or not ids
            or any(type(item) is not int for item in ids)
            or not isinstance(summary, str)
            or not summary.strip()
        ):
            reasons.append("invalid_task")
            continue
        if len(ids) != len(set(ids)):
            reasons.append("duplicate_event_id")
            continue
        if any(index not in by_id for index in ids):
            reasons.append("unknown_event_id")
            continue
        selected = set(ids)
        if any(by_id[index].role.lower() not in {"assistant", "tool"} for index in ids):
            reasons.append("invalid_event_role")
            continue
        if any(_is_finish(by_id[index]) for index in ids):
            reasons.append("final_answer_event")
            continue

        if not selected & anchors:
            reasons.append(
                "ambiguous_tool_result"
                if "ambiguous_tool_result" in discovery.skip_reasons
                else "no_search_episode"
            )
            continue
        # A multi-call assistant event can belong to two tasks when each task
        # selects a distinct, tool-call-ID-bound result.
        complete = [
            position
            for position, episode in enumerate(discovery.episodes)
            if episode.anchor_event in selected
            and episode.result_events
            and {event.index for event in episode.result_events} <= selected
        ]
        if not complete:
            reasons.append("missing_search_result")
            continue
        if any(position in owned_searches for position in complete):
            reasons.append("duplicate_search_owner")
            continue
        owned_searches.update(complete)
        first_search = min(discovery.episodes[position].anchor_event for position in complete)
        if search_only:
            owned = {
                index
                for position in complete
                for index in (
                    discovery.episodes[position].anchor_event,
                    *(r.index for r in discovery.episodes[position].result_events),
                )
            }
            if selected != owned:
                reasons.append("non_search_context_removed")
            ids = sorted(owned)
        segment = SearchTaskSegment(tuple(sorted(ids)), summary.strip(), first_search)
        found.append((first_search, segment))

    found.sort(key=lambda item: (item[0], item[1].event_ids))
    return TaskSegmentation(tuple(segment for _, segment in found), tuple(reasons))


def render_trace_event(event: TraceEvent) -> str:
    label = f"[event {event.index} role={event.role}"
    if event.tool_name:
        label += f" tool={event.tool_name}"
    parts = [label + "]"]
    if event.text.strip():
        parts.append(f"text: {_clip(event.text)}")
    if event.tool_input:
        parts.append(f"input: {_clip(event.tool_input)}")
    if event.tool_call_id:
        parts.append(f"result_for: {event.tool_call_id}")
    if event.tool_output:
        parts.append(f"output: {_clip(event.tool_output)}")
    for call in event.tool_calls:
        parts.append(f"call: {call.name} id={call.id or '-'} {_clip(call.arguments or '')}")
    return " ".join(parts)


def _clip(value: str) -> str:
    value = value.strip()
    return value if len(value) <= 4000 else value[:4000] + "... [truncated]"


def _json_object(raw: str | None) -> object:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        text = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _is_finish(event: TraceEvent) -> bool:
    return event.tool_name == "finish" or any(
        call.name.strip().lower() == "finish" for call in event.tool_calls
    )
