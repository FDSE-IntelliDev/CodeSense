"""Build and validate event-backed context for sequential trace query mining."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from itertools import chain

from evaluation.models import SearchTaskSegment, TraceCase, TraceEvent
from evaluation.task_segmentation import render_trace_event
from evaluation.trace_search import _event_calls, find_search_episodes

DEFAULT_PRIOR_CONTEXT_CHARS = 12000
_FIELDS = ("actions", "findings", "open_questions")
_INITIAL_AGENT_MESSAGES = 4


@dataclass(frozen=True, slots=True)
class ContextEntry:
    task_index: int
    field: str
    text: str
    event_ids: tuple[int, ...]

    @property
    def observed_at(self) -> int:
        return self.event_ids[-1]

    def to_dict(self) -> dict[str, object]:
        return {
            "task_index": self.task_index,
            "kind": self.field,
            "text": self.text,
            "event_ids": list(self.event_ids),
        }


def evidence_ids(value: object, allowed: set[int]) -> tuple[int, ...] | None:
    """Accept unique original event IDs that the model was allowed to cite."""
    if not isinstance(value, list) or any(
        type(index) is not int or index not in allowed for index in value
    ):
        return None
    return tuple(sorted(value)) if len(value) == len(set(value)) else None


def parse_context(
    payload: Mapping[str, object], task_index: int, allowed: set[int]
) -> tuple[tuple[ContextEntry, ...], bool]:
    """Recover valid entries independently from the query and other entries."""
    entries = []
    valid_fields = True
    for field in _FIELDS:
        rows = payload.get(field, [] if field == "open_questions" else None)
        if not isinstance(rows, list):
            valid_fields = False
            continue
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            ids = evidence_ids(row.get("event_ids"), allowed)
            value = row.get("text")
            if ids and isinstance(value, str) and value.strip():
                entries.append(ContextEntry(task_index, field, value.strip(), ids))
    return tuple(entries), valid_fields


def select_context(
    history: Sequence[ContextEntry], cutoff: int, budget: int
) -> tuple[list[ContextEntry], str, int]:
    """Apply the event cutoff, deduplicate, then spend the rendered character budget."""
    candidates = sorted(
        (entry for entry in history if entry.observed_at < cutoff),
        key=lambda entry: (entry.observed_at, entry.task_index),
        reverse=True,
    )
    seen = set()
    selected = []
    size = 0
    # Conclusions and unresolved questions are consulted before the actions.
    findings = [entry for entry in candidates if entry.field != "actions"]
    actions = [entry for entry in candidates if entry.field == "actions"]
    related = {entry.task_index for entry in findings}
    actions.sort(key=lambda entry: entry.task_index not in related)
    for entry in chain(findings, actions):
        key = entry.field, " ".join(entry.text.lower().split())
        if key in seen:
            continue
        seen.add(key)
        line = json.dumps(entry.to_dict(), ensure_ascii=False)
        width = len(line) + bool(selected)
        if size + width <= budget:
            selected.append((entry, line))
            size += width

    selected.sort(key=lambda item: (item[0].observed_at, item[0].task_index))
    return (
        [entry for entry, _ in selected],
        "\n".join(line for _, line in selected),
        len(history) - len(selected),
    )


@dataclass(frozen=True, slots=True)
class RenderedSlice:
    before_search: dict[int, str]
    during_and_after: dict[int, str]
    initial_overview: dict[int, str]
    between_searches: dict[int, str]
    followup: dict[int, str]


class TraceContext:
    """Index original messages once and render a slice with its own tool calls."""

    def __init__(self, case: TraceCase):
        self.events = {event.index: event for event in case.events}
        self.agent_events = [event for event in case.events if event.role.lower() == "assistant"]
        self.previous = {
            event.index: previous
            for previous, event in zip(case.events, case.events[1:], strict=False)
        }
        raw = case.raw.get("trajectory")
        self.raw_messages = raw if isinstance(raw, list) else []
        provenance = case.raw.get("provenance")
        self.inline_text_after_call = (
            isinstance(provenance, Mapping) and provenance.get("source") == "taskflow"
        )
        self.search_episodes = find_search_episodes(case.events, case=case).episodes

    def render(
        self,
        segment: SearchTaskSegment,
        cutoff: int,
        initial_prefix: Sequence[TraceEvent] | None = None,
        *,
        max_context_chars: int = 12000,
        followup_messages: int = 2,
    ) -> RenderedSlice:
        events = [self.events[index] for index in segment.event_ids]
        owned_calls = {event.tool_call_id for event in events if event.role.lower() == "tool"}
        before: dict[int, str] = {}
        after: dict[int, str] = {}
        # Adapters can emit a standalone assistant prelude immediately before a tool call.
        previous = self.previous.get(cutoff)
        if (
            previous is not None
            and previous.index < cutoff
            and previous.role.lower() == "assistant"
            and not previous.tool_calls
            and not previous.tool_name
            and not previous.tool_input
            and (rendered := self._render_event(previous, owned_calls))
        ):
            before[previous.index] = rendered
        for event in events:
            if event.index == cutoff and event.role.lower() == "assistant":
                prose, action = self._split_cutoff_event(event, owned_calls)
                if prose:
                    before[event.index] = prose
                if action:
                    after[event.index] = action
                continue
            if rendered := self._render_event(event, owned_calls):
                target = before if event.index < cutoff else after
                target[event.index] = rendered
        # The first task can use the trace's initial overview as query background.
        overview = {}
        for event in initial_prefix or ():
            if event.index >= cutoff or event.index in before:
                continue
            if event.role.lower() == "assistant":
                event = replace(event, text=self.events[event.index].text)
            if rendered := self._render_event(event, owned_calls):
                overview[event.index] = rendered
        if initial_prefix is not None:
            # Some traces interleave thought, commands and results before the
            # first selected task. Keep the latest explanations without
            # pulling unrelated earlier tool inputs and results into the task.
            remaining = _INITIAL_AGENT_MESSAGES
            for event in reversed(self.agent_events):
                if event.index >= cutoff or event.index in before or event.index in overview:
                    continue
                explanation = replace(
                    event,
                    tool_name=None,
                    tool_input=None,
                    tool_calls=tuple(
                        call for call in event.tool_calls if call.name.lower() == "think"
                    ),
                )
                if rendered := self._render_event(explanation, owned_calls):
                    overview[event.index] = rendered
                    remaining -= 1
                    if not remaining:
                        break
        between, followup = self._additional_context(segment, max_context_chars, followup_messages)
        return RenderedSlice(
            dict(sorted(before.items())), after, dict(sorted(overview.items())), between, followup
        )

    def _additional_context(self, segment, budget, followup_messages):
        """Add bounded agent prose, stopping the trailing window at the next action."""
        selected = set(segment.event_ids)
        episodes = [
            ep
            for ep in self.search_episodes
            if ep.anchor_event in selected
            and ep.result_events
            and all(r.index in selected for r in ep.result_events)
        ]
        if not episodes:
            return {}, {}
        start = min(ep.anchor_event for ep in episodes)
        end = max(r.index for ep in episodes for r in ep.result_events)
        between, followup = {}, {}
        used = 0
        for event in self.agent_events:
            if event.index > end and _event_calls(event):
                break
            if event.index <= start or event.index in selected:
                continue
            after = event.index > end
            if after and len(followup) >= followup_messages:
                break
            # Only the explicit agent text is included, even on mixed-call events.
            text = self._render_event(
                replace(event, tool_calls=(), tool_name=None, tool_input=None), set()
            )
            if not event.text.strip() and not text:
                continue
            if not text or used >= budget:
                continue
            text = text[: budget - used]
            target = followup if after else between
            target[event.index] = text
            used += len(text)
        return between, followup

    def _split_cutoff_event(
        self, event: TraceEvent, owned_calls: set[str | None]
    ) -> tuple[str, str]:
        """Expose same-message reasoning before the search, retaining calls only after it."""
        calls = _event_calls(event)
        # TaskFlow already emitted pre-call prose as a separate event. Its
        # inline text is explicitly after the first call in Responses order.
        if self.inline_text_after_call:
            return "", self._render_event(event, owned_calls)
        if event.role.lower() != "assistant" or not any(c.name.lower() != "think" for c in calls):
            return "", self._render_event(event, owned_calls)
        prose = self._render_event(
            replace(
                event,
                text="" if not event.tool_calls and event.tool_input is None else event.text,
                tool_name=None,
                tool_input=None,
                tool_call_id=None,
                tool_calls=tuple(c for c in event.tool_calls if c.name.lower() == "think"),
            ),
            set(),
        )
        if not prose:
            return "", self._render_event(event, owned_calls)
        action = self._render_event(
            replace(
                event,
                text="",
                tool_input=calls[0].arguments if not event.tool_calls else event.tool_input,
                tool_calls=tuple(c for c in event.tool_calls if c.name.lower() != "think"),
            ),
            owned_calls,
            include_reasoning=False,
        )
        return prose, action

    def _render_event(
        self, event: TraceEvent, owned_calls: set[str | None], *, include_reasoning: bool = True
    ) -> str:
        if event.role.lower() != "assistant":
            return render_trace_event(event)
        texts = [event.text]
        if include_reasoning and 0 <= event.index < len(self.raw_messages):
            raw = self.raw_messages[event.index]
            if isinstance(raw, Mapping) and raw.get("role") == "assistant":
                reasoning = raw.get("reasoning_content")
                if isinstance(reasoning, str):
                    texts.append(reasoning)

        calls = []
        for call in event.tool_calls:
            if call.name.lower() == "think":
                # Think emits the agent's own text alongside its other actions.
                try:
                    arguments = json.loads(call.arguments or "")
                except ValueError:
                    arguments = None
                if isinstance(arguments, Mapping) and isinstance(
                    thought := arguments.get("thought"), str
                ):
                    texts.append(thought)
                    continue
            if (call.id is not None and call.id in owned_calls) or (
                len(event.tool_calls) == 1 and None in owned_calls
            ):
                calls.append(call)

        text = "\n".join(dict.fromkeys(value.strip() for value in texts if value.strip()))
        # Open-SWE mirrors the first call into tool_name and tool_input. The
        # explicit calls are authoritative when a slice owns only a subset.
        tool_name = event.tool_name if not event.tool_calls else None
        tool_input = event.tool_input if not event.tool_calls else None
        if not (text or calls or tool_input):
            return ""
        return render_trace_event(
            replace(
                event,
                text=text,
                tool_name=tool_name,
                tool_input=tool_input,
                tool_calls=tuple(calls),
            )
        )
