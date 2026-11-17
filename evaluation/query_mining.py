"""Generate semantic code-search queries from useful trace search episodes."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Protocol

from evaluation.function_grounding import FunctionGrounder
from evaluation.models import CodeLocation, PreparedQuery, SearchTaskSegment, TraceCase, TraceEvent
from evaluation.task_segmentation import (
    build_segmentation_prompt,
    parse_task_segments,
    render_trace_event,
)
from evaluation.task_supervision import SupervisedTask, supervise_search_task
from evaluation.trace_search import (
    SupervisedEpisode,
    extract_trace_answer,
    find_search_episodes,
    is_search_event,
    supervise_search_episodes,
)

__all__ = [
    "GeneratedQuery",
    "MiningBatch",
    "MiningOutcome",
    "OpenAIQueryGenerator",
    "QueryGenerator",
    "build_prompt",
    "build_task_query_prompt",
    "contains_shell_or_java_path",
    "is_pure_direct_lookup",
    "is_search_event",
    "mine_queries",
    "mine_task_queries",
    "mine_query",
    "search_context",
]

_SHELL_OR_PATH = re.compile(r"(?:^|\s)(?:rg|grep|git\s+grep)\b|[\w./-]+\.java\b", re.IGNORECASE)
_PURE_DIRECT_LOOKUP = re.compile(
    r"\s*(?:find|list|locate|search for)\s+(?:all\s+)?(?:java\s+)?"
    r"(?:files?\s+(?:that\s+)?(?:contain|reference)|implementations?\s+of|"
    r"calls?\s+to|(?:class|method)\s+named)\b[^,.]*[.]?\s*",
    re.IGNORECASE,
)


class QueryGenerator(Protocol):
    def generate(self, prompt: str) -> str | None:
        """Return model text for one semantic-query prompt."""


@dataclass(frozen=True, slots=True)
class GeneratedQuery:
    query: str
    reason: str
    anchor_terms: tuple[str, ...]
    semantic_constraints: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class MiningBatch:
    queries: tuple[PreparedQuery, ...]
    skip_reasons: tuple[str, ...]
    search_episode_count: int
    eligible_episode_count: int


@dataclass(frozen=True, slots=True)
class MiningOutcome:
    """Compatibility view for callers that still consume one result."""

    query: PreparedQuery | None
    skip_reason: str | None = None


def search_context(events: Sequence[TraceEvent]) -> tuple[TraceEvent, ...]:
    """Keep each search event and its immediate assistant/tool neighbors."""
    search_positions = {position for position, event in enumerate(events) if is_search_event(event)}
    positions = {
        neighbor
        for position in search_positions
        for neighbor in (position - 1, position, position + 1)
        if 0 <= neighbor < len(events)
    }
    return tuple(
        event
        for position, event in enumerate(events)
        if position in positions and event.role.lower() in {"assistant", "tool"}
    )


def build_prompt(
    case: TraceCase,
    episode: SupervisedEpisode | None = None,
    *,
    prompt_version: str,
) -> str:
    """Expose issue, pre-search reasoning, and action but no answer-side event."""
    if not case.events:
        raise ValueError("cannot build a prompt for an empty trace")
    context = episode.episode.context_events if episode is not None else search_context(case.events)
    rendered = [text for event in context if (text := _render_prompt_event(event))]
    return f"""You create one semantic code-search query for a Java repository.

Prompt version: {prompt_version}
Issue statement:
{case.issue_statement}

Reasoning immediately before this search and the current search action:
{chr(10).join(rendered) or "(none)"}

A good query describes behavior, responsibility, state transitions, side effects,
performance impact, or a failure mechanism. Exact technical, class, or method anchors
from the action are allowed, but the query must also say what behavior or effect matters.
A good query should be concise (less than 20 words): use one short sentence that keeps
only the core search intent, without repeating issue background, explanations, or
implementation steps.

The following examples are fictional. Learn the distinction, but do not reuse their names
or wording in the generated query.

Good: Find where ZephyrQueue delays producers to keep buffered tasks within its memory budget.
Good: Find the logic that can leave lunar-map tiles stale after an ObservatorySession changes
regions.
Good: Find code that batches telemetry envelopes to reduce radio wake-ups without delaying
urgent signals.

Bad: Find Java files that reference ZephyrQueue.
Bad: Find implementations of LunarTileStore.
Bad: Locate calls to flushTelemetry.
Bad: Search for ObservatorySession.java.

Return one JSON object only:
{{"status":"valid","query":"...","reason":"...","anchor_terms":["..."],
"semantic_constraints":["..."]}}
`anchor_terms` may be empty. `semantic_constraints` must contain at least one behavioral,
state, failure, performance, responsibility, or side-effect constraint.
If this search cannot support such a query, return {{"status":"invalid trace"}}.
Do not return a result path, shell command, code fence, answer, or future-trace information.
""".strip()


def build_task_query_prompt(
    case: TraceCase,
    segments: Sequence[tuple[int, SearchTaskSegment]],
    *,
    prompt_version: str,
) -> str:
    """Ask for a chronological chain of questions, one per retained task."""
    by_id = {event.index: event for event in case.events}
    task_blocks = []
    for task_index, segment in segments:
        events = [
            by_id[index]
            for index in segment.event_ids
            if by_id[index].role.lower() in {"assistant", "tool"}
        ]
        first_search = next(
            (event.index for event in events if is_search_event(event)), events[0].index
        )
        before = "\n".join(
            render_trace_event(event) for event in events if event.index < first_search
        )
        action = next(event for event in events if event.index == first_search)
        after = "\n".join(
            render_trace_event(event) for event in events if event.index > first_search
        )
        task_blocks.append(
            f"task_index {task_index}: {segment.summary}\n"
            f"first_search_event_index: {first_search}\n"
            f"Selected context genuinely available before searching:\n{before or '(none)'}\n"
            f"First search action (retrospective intent clue):\n{render_trace_event(action)}\n"
            f"Later observations (retrospective evidence):\n{after or '(none)'}"
        )
    tasks = "\n\n".join(task_blocks)
    return f"""You are a software engineer investigating an issue in a Java repository.
You do not yet know which code is responsible.

Prompt version: {prompt_version}
Issue statement:
{case.issue_statement}

Search tasks in chronological order:
{tasks}

Instructions:
1. Write one English code-search query for each task, in task_index order. The queries
   should form a progressive investigation, not independent summaries of found code.

2. For a task, use only the issue and events whose index is earlier than its
   first_search_event_index as known facts. The first search action and all later
   observations are retrospective clues about the task's intent, not knowledge the
   engineer had when asking the query. This also applies when tasks overlap in time.

3. Ask an unresolved question about behavior, state, responsibility, or a causal code
   relationship. Describe what the engineer needs to discover, not the location or
   signature of a symbol already visible in the trace.

4. Do not put file names, class names, method names, variable names, or other exact
   code identifiers in the query or anchor_terms, even if they appear in the issue
   or earlier events. Use ordinary domain concepts instead. A single exact-identifier
   text search must not be sufficient to answer the query.

5. Keep each query to one concise English sentence under 20 words. Do not reveal a
   later finding, assert the root cause, prescribe a patch, mention a test result,
   or copy a shell command. The reason should briefly state the known motivation
   and the uncertainty that remains.

6. If a task only supports looking up a known symbol or its signature, and cannot
   support a meaningful behavioral search question, mark that task invalid.

Fictional example issue: After a drone reconnects, some queued commands are delivered twice.
Good investigation chain:
- Find the code that retains undelivered commands when the connection drops.
- How does reconnect determine which retained commands should be sent again?
- Find where acknowledgements update pending-command state to prevent duplicate delivery.

Bad direct lookup: Find AeroRelay.replayPending in AeroRelay.java.
Bad hindsight: Find the function that fixes duplicate delivery by clearing the retry queue.
The examples are fictional; do not copy their names or wording.

Return one JSON object with exactly {len(segments)} items in the listed task_index order.
Each valid item has this shape:
{{"task_index": <index>, "status": "valid", "query": "...", "reason": "...",
 "anchor_terms": ["domain concepts only"], "semantic_constraints": ["behavior or uncertainty"]}}

{{"task_index": <index>, "status": "invalid trace"}}

Wrap all items in {{"queries": [...]}}. Use the original task_index values; do not renumber.
""".strip()


def _build_answer_fallback_prompt(
    case: TraceCase, tasks: Sequence[tuple[int, SearchTaskSegment, SupervisedTask]]
) -> str:
    """Ask for symbols only within already confirmed task-level gold files."""
    example_index = tasks[0][0]
    by_id = {event.index: event for event in case.events}
    blocks = []
    for task_index, segment, supervised in tasks:
        context = "\n".join(
            render_trace_event(by_id[index])
            for index in segment.event_ids
            if by_id[index].role.lower() in {"assistant", "tool"}
        )
        files = [location.file for location in supervised.answer]
        blocks.append(
            f"task_index {task_index}: {segment.summary}\n"
            f"Allowed gold files: {json.dumps(files)}\n"
            f"Selected trace events:\n{context or '(none)'}"
        )
    return f"""Extract Java code symbols investigated by each search task.

Issue statement:
{case.issue_statement}

{chr(10).join(blocks)}

Return one JSON object with a tasks array in the same task_index order. For each task,
report only functions or classes supported by its selected events and belonging to its
allowed gold files. Do not use the final issue answer, reference patch, candidate files,
or facts from other tasks. Omit uncertain symbols; an empty answer is allowed.
Format: {{"tasks":[{{"task_index":{example_index},"answer":[{{"file":"path/to/File.java",
"functions":["methodName"],"classes":["ClassName"]}}]}}]}}
""".strip()


def _parse_answer_fallback(
    raw: str | None, expected_indices: tuple[int, ...]
) -> tuple[object, ...] | None:
    """Reject batches whose task positions could mispair symbols and gold."""
    payload = _json_payload(raw) if isinstance(raw, str) else None
    if not isinstance(payload, Mapping) or not isinstance(payload.get("tasks"), list):
        return None
    rows = payload["tasks"]
    if len(rows) != len(expected_indices) or any(
        not isinstance(row, Mapping)
        or type(row.get("task_index")) is not int
        or row["task_index"] != index
        for row, index in zip(rows, expected_indices, strict=True)
    ):
        return None
    return tuple(row.get("answer") for row in rows)


def _ground_fallback_answer(
    supervised: SupervisedTask, raw_answer: object, grounder: FunctionGrounder
) -> SupervisedTask | None:
    """Keep only AST-verified symbols in deterministic file-level gold."""
    if not isinstance(raw_answer, list):
        return None
    allowed = {location.file for location in supervised.answer}
    found: dict[str, tuple[list[str], list[str]]] = {}
    for item in raw_answer:
        if not isinstance(item, Mapping):
            continue
        file = item.get("file")
        if not isinstance(file, str) or file not in allowed:
            continue
        functions = _string_tuple(item.get("functions"))
        classes = _string_tuple(item.get("classes"))
        if functions is None or classes is None:
            continue
        merged_functions, merged_classes = found.setdefault(file, ([], []))
        merged_functions.extend(grounder.existing_functions(file, functions))
        merged_classes.extend(grounder.existing_classes(file, classes))
    if not any(functions or classes for functions, classes in found.values()):
        return None
    answer = tuple(
        CodeLocation(
            location.file,
            tuple(dict.fromkeys(found.get(location.file, ([], []))[0])),
            tuple(dict.fromkeys(found.get(location.file, ([], []))[1])),
        )
        for location in supervised.answer
    )
    return replace(supervised, answer=answer)


def mine_task_queries(
    case: TraceCase,
    generator: QueryGenerator,
    *,
    segmentation_prompt_version: str,
    query_prompt_version: str,
    max_segmentation_prompt_chars: int,
    grounder: FunctionGrounder | None = None,
    strict_functions: bool = True,
) -> MiningBatch:
    """Filter symbol-bearing tasks, then generate their query chain in one call."""
    search_count = len(find_search_episodes(case.events).episodes)
    try:
        segmentation_prompt = build_segmentation_prompt(
            case,
            prompt_version=segmentation_prompt_version,
            max_prompt_chars=max_segmentation_prompt_chars,
        )
    except ValueError as exc:
        return MiningBatch((), (str(exc),), search_count, 0)

    raw_segmentation = generator.generate(segmentation_prompt)
    segmentation = parse_task_segments(case, raw_segmentation)
    trace_answer = extract_trace_answer(case)
    by_id = {event.index: event for event in case.events}
    skipped = list(segmentation.skip_reasons)
    eligible_tasks: list[tuple[int, SearchTaskSegment, SupervisedTask]] = []
    fallback_tasks: list[tuple[int, SearchTaskSegment, SupervisedTask]] = []
    fallback_indices: set[int] = set()
    fallback_prompt: str | None = None
    fallback_output: str | None = None
    model = getattr(generator, "model", None)

    for task_index, segment in enumerate(segmentation.segments):
        supervised = supervise_search_task(
            case, segment, grounder=grounder, strict_functions=strict_functions
        )
        if supervised is None:
            skipped.append("no_task_gold")
            continue
        if not any(location.functions or location.classes for location in supervised.answer):
            if grounder is None:
                skipped.append("no_symbol_gold")
            else:
                fallback_tasks.append((task_index, segment, supervised))
            continue
        eligible_tasks.append((task_index, segment, supervised))

    if fallback_tasks and grounder is not None:
        fallback_prompt = _build_answer_fallback_prompt(case, fallback_tasks)
        fallback_output = generator.generate(fallback_prompt)
        fallback_answers = _parse_answer_fallback(
            fallback_output, tuple(index for index, _, _ in fallback_tasks)
        )
        for position, (task_index, segment, supervised) in enumerate(fallback_tasks):
            grounded = (
                _ground_fallback_answer(supervised, fallback_answers[position], grounder)
                if fallback_answers is not None
                else None
            )
            if grounded is None:
                skipped.append("no_symbol_gold")
                continue
            eligible_tasks.append((task_index, segment, grounded))
            fallback_indices.add(task_index)

    eligible_tasks.sort(key=lambda task: task[0])

    eligible = len(eligible_tasks)
    if not eligible_tasks:
        return MiningBatch((), tuple(skipped), search_count, 0)
    prompt = build_task_query_prompt(
        case,
        tuple((index, segment) for index, segment, _ in eligible_tasks),
        prompt_version=query_prompt_version,
    )
    generated_batch, batch_error = _parse_task_batch(
        generator.generate(prompt), tuple(index for index, _, _ in eligible_tasks)
    )
    if generated_batch is None:
        return MiningBatch(
            (), (*skipped, batch_error or "invalid_model_json"), search_count, eligible
        )

    queries: list[PreparedQuery] = []
    for (task_index, segment, supervised), (generated, error) in zip(
        eligible_tasks, generated_batch, strict=True
    ):
        if generated is None:
            skipped.append(error or "invalid_model_json")
            continue
        if error := _query_error(generated):
            skipped.append(error)
            continue

        provenance: dict[str, object] = {
            "answer_source": "llm_fallback" if task_index in fallback_indices else "deterministic",
            "segmentation_prompt_version": segmentation_prompt_version,
            "segmentation_prompt": segmentation_prompt,
            "segmentation_output": raw_segmentation or "",
            "prompt_version": query_prompt_version,
            "prompt": prompt,
            "query_reason": generated.reason,
            "candidate_count": len(supervised.candidate_answers),
        }
        if task_index in fallback_indices:
            provenance["answer_fallback_prompt"] = fallback_prompt
            provenance["answer_fallback_output"] = fallback_output
        if model:
            provenance["model"] = model
        queries.append(
            PreparedQuery(
                query_id=f"{case.trajectory_id}:task:{task_index}",
                repo=case.repo,
                instance_id=case.instance_id,
                trajectory_id=case.trajectory_id,
                issue_statement=case.issue_statement,
                query=generated.query,
                answer=supervised.answer,
                base_commit=case.base_commit,
                trace_answer=trace_answer,
                candidate_answers=supervised.candidate_answers,
                usage_evidence=supervised.usage_evidence,
                anchor_terms=generated.anchor_terms,
                semantic_constraints=generated.semantic_constraints,
                source_event_indices=tuple(
                    index for index in segment.event_ids if by_id[index].role.lower() != "tool"
                ),
                result_event_indices=tuple(
                    index for index in segment.event_ids if by_id[index].role.lower() == "tool"
                ),
                strategy="trace-task-generated",
                source_events=case.events,
                provenance=provenance,
                segment_event_indices=segment.event_ids,
                segment_summary=segment.summary,
            )
        )
    return MiningBatch(tuple(queries), tuple(skipped), search_count, eligible)


def mine_queries(
    case: TraceCase,
    generator: QueryGenerator,
    *,
    prompt_version: str = "trace-search-v3",
    grounder: FunctionGrounder | None = None,
    strict_functions: bool = False,
) -> MiningBatch:
    """Generate one query per supervised episode and isolate episode failures."""
    supervision = supervise_search_episodes(
        case, grounder=grounder, strict_functions=strict_functions
    )
    trace_answer = extract_trace_answer(case)
    queries: list[PreparedQuery] = []
    skipped = list(supervision.skip_reasons)
    anchor_counts = Counter(item.episode.anchor_event for item in supervision.episodes)
    anchor_positions: Counter[int] = Counter()
    for supervised in supervision.episodes:
        episode = supervised.episode
        call_position = anchor_positions[episode.anchor_event]
        anchor_positions[episode.anchor_event] += 1
        query_id = f"{case.trajectory_id}:{episode.anchor_event}"
        if anchor_counts[episode.anchor_event] > 1:
            query_id += f":{call_position}"
        prompt = build_prompt(case, supervised, prompt_version=prompt_version)
        generated, error = _parse_result(generator.generate(prompt))
        if generated is None:
            skipped.append(error or "invalid_model_json")
            continue
        if error := _query_error(generated):
            skipped.append(error)
            continue
        provenance: dict[str, object] = {
            "prompt_version": prompt_version,
            "prompt": prompt,
            "raw_action": episode.raw_action,
            "query_reason": generated.reason,
            "candidate_count": len(supervised.candidate_answers),
        }
        if model := getattr(generator, "model", None):
            provenance["model"] = model
        queries.append(
            PreparedQuery(
                query_id=query_id,
                repo=case.repo,
                instance_id=case.instance_id,
                trajectory_id=case.trajectory_id,
                issue_statement=case.issue_statement,
                query=generated.query,
                answer=supervised.answer,
                base_commit=case.base_commit,
                trace_answer=trace_answer,
                candidate_answers=supervised.candidate_answers,
                usage_evidence=supervised.usage_evidence,
                anchor_terms=generated.anchor_terms,
                semantic_constraints=generated.semantic_constraints,
                source_event_indices=tuple(event.index for event in episode.context_events),
                result_event_indices=tuple(event.index for event in episode.result_events),
                strategy="trace-search-generated",
                source_events=case.events,
                provenance=provenance,
            )
        )
    return MiningBatch(
        tuple(queries),
        tuple(skipped),
        supervision.search_episode_count,
        len(supervision.episodes),
    )


def mine_query(
    case: TraceCase,
    generator: QueryGenerator,
    *,
    prompt_version: str = "trace-search-v3",
) -> MiningOutcome:
    """Return the first batch result for transitional single-row callers."""
    batch = mine_queries(case, generator, prompt_version=prompt_version)
    if batch.queries:
        return MiningOutcome(batch.queries[0])
    return MiningOutcome(None, batch.skip_reasons[0] if batch.skip_reasons else None)


def contains_shell_or_java_path(query: str) -> bool:
    return bool(_SHELL_OR_PATH.search(query))


def is_pure_direct_lookup(query: str) -> bool:
    return bool(_PURE_DIRECT_LOOKUP.fullmatch(query))


def _query_error(generated: GeneratedQuery) -> str | None:
    if not generated.semantic_constraints:
        return "missing_semantic_constraint"
    if contains_shell_or_java_path(generated.query):
        return "query_leaks_result"
    if is_pure_direct_lookup(generated.query):
        return "direct_lookup_query"
    return None


def _render_prompt_event(event: TraceEvent) -> str:
    label = f"[event {event.index} role={event.role}"
    if event.tool_name:
        label += f" tool={event.tool_name}"
    parts = [label + "]"]
    if event.text.strip():
        parts.append(f"text: {_clip(event.text)}")
    if event.tool_input:
        parts.append(f"input: {_clip(event.tool_input)}")
    return " ".join(parts) if len(parts) > 1 else ""


def _clip(text: str, limit: int = 4000) -> str:
    value = text.strip()
    return value if len(value) <= limit else value[:limit] + "... [truncated]"


def _parse_result(raw: str | None) -> tuple[GeneratedQuery | None, str | None]:
    if not isinstance(raw, str):
        return None, "generator_failed"
    return _parse_query_payload(_json_payload(raw))


def _parse_task_batch(
    raw: str | None, expected_indices: tuple[int, ...]
) -> tuple[tuple[tuple[GeneratedQuery | None, str | None], ...] | None, str | None]:
    """Reject incomplete or misordered batches before pairing queries with gold."""
    if not isinstance(raw, str):
        return None, "generator_failed"
    payload = _json_payload(raw)
    if not isinstance(payload, Mapping) or not isinstance(payload.get("queries"), list):
        return None, "invalid_model_json"
    rows = payload["queries"]
    if len(rows) != len(expected_indices) or any(
        not isinstance(row, Mapping)
        or type(row.get("task_index")) is not int
        or row["task_index"] != expected_index
        for row, expected_index in zip(rows, expected_indices, strict=True)
    ):
        return None, "invalid_model_json"
    return tuple(_parse_query_payload(row) for row in rows), None


def _parse_query_payload(payload: object) -> tuple[GeneratedQuery | None, str | None]:
    if not isinstance(payload, Mapping):
        return None, "invalid_model_json"
    status = str(payload.get("status") or "").strip().lower().replace("_", " ")
    if status == "invalid trace":
        return None, "non_semantic_query"
    query = payload.get("query")
    reason = payload.get("reason")
    anchors = _string_tuple(payload.get("anchor_terms"))
    constraints = _string_tuple(payload.get("semantic_constraints"))
    if (
        status != "valid"
        or not isinstance(query, str)
        or not isinstance(reason, str)
        or anchors is None
        or constraints is None
    ):
        return None, "invalid_model_json"
    query = query.strip()
    reason = reason.strip()
    if not query or not reason:
        return None, "invalid_model_json"
    return GeneratedQuery(query, reason, anchors, constraints), None


def _string_tuple(value: object) -> tuple[str, ...] | None:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return None
    return tuple(item.strip() for item in value if item.strip())


def _json_payload(raw: str) -> object | None:
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        body = lines[1:-1] if len(lines) > 1 and lines[-1].strip() == "```" else lines[1:]
        text = "\n".join(body)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


class OpenAIQueryGenerator:
    """Minimal OpenAI-compatible query generator with an injectable session."""

    def __init__(self, config: Any, session: object | None = None) -> None:
        self._config = config
        self._session = session
        self.model = config.model

    def generate(self, prompt: str) -> str | None:
        session = self._session or _default_session()
        try:
            response = session.post(
                f"{self._config.base_url.rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {self._config.api_key}"},
                json={
                    "model": self._config.model,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0,
                },
                timeout=self._config.timeout,
            )
            response.raise_for_status()
            return str(response.json()["choices"][0]["message"]["content"])
        except Exception as exc:  # noqa: BLE001 -- one bad episode must not stop the batch
            print(exc)
            return None


def _default_session() -> object:
    import requests

    return requests.Session()
