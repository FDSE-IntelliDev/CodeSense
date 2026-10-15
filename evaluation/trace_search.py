"""Deterministic search-episode and Java-location extraction from agent traces."""

from __future__ import annotations

import ast
import json
import re
import shlex
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import PurePosixPath

from evaluation.function_grounding import FunctionGrounder
from evaluation.models import CodeLocation, ToolCall, TraceCase, TraceEvent, UsageEvidence

__all__ = [
    "CandidateLocation",
    "EpisodeDiscovery",
    "SearchEpisode",
    "SupervisedEpisode",
    "SupervisionBatch",
    "extract_trace_answer",
    "find_search_episodes",
    "is_search_event",
    "normalize_action",
    "parse_episode_candidates",
    "supervise_search_episodes",
]

_SEARCH_TOOLS = {
    "code_search",
    "find",
    "grep",
    "ripgrep",
    "rg",
    "search",
    "search_code",
    "symbol_search",
}
_COMMAND_KEYS = ("command", "cmd", "shell")
_INPUT_PATH_KEYS = ("path", "file_path", "file")
_EDIT_BODY_KEYS = ("new_str", "patch", "content", "file_text")
_JAVA_LOCATION = re.compile(
    r"(?P<path>(?:[A-Za-z]:)?(?:/|\.?\.?/)?[^\s:,\"']+\.java)"
    r"(?::(?P<line>\d+))?(?::\s?(?P<text>.*))?"
)
_IDENTIFIER = re.compile(r"[A-Za-z_$][\w$]*")
_CONTROL_WORDS = {"catch", "do", "for", "if", "new", "return", "switch", "throw", "while"}
_IGNORED_DIRS = {"build", "example", "examples", "generated", "target", "test", "tests"}
_OPEN_ACTIONS = {"cat", "head", "less", "open", "read", "sed", "tail", "view"}
_EDIT_ACTIONS = {
    "apply_patch",
    "create",
    "create_file",
    "delete",
    "edit",
    "patch",
    "str_replace",
    "write",
    "write_file",
}
_FINAL_POSITIVE = re.compile(
    r"\b(?:add(?:ed)?|chang(?:e|ed)|creat(?:e|ed)|implement(?:ed)?)\b", re.I
)
_FINAL_NEGATIVE = re.compile(
    r"\b(?:already exists?|existing|not changed|remain(?:s|ed)? unchanged|unchanged)\b",
    re.I,
)
_RESULT_STATUS = re.compile(
    r"^(?:no (?:matches?|results?)(?: found)?|0 (?:matches?|results?)|"
    r"error\b|fatal\b|permission denied\b|"
    r"\S+:\s+.*?:\s*(?:permission denied|no such file|error\b))",
    re.I,
)
_UNQUALIFIED_LINE = re.compile(r"^(?P<line>\d+):\s?(?P<text>.*)$")


@dataclass(frozen=True, slots=True)
class CandidateLocation:
    file: str
    functions: tuple[str, ...]
    line: int | None
    raw_result: str


@dataclass(frozen=True, slots=True)
class SearchEpisode:
    anchor_event: int
    action_event: TraceEvent
    tool_call: ToolCall
    context_events: tuple[TraceEvent, ...]
    result_events: tuple[TraceEvent, ...]
    raw_action: str
    candidates: tuple[CandidateLocation, ...] = ()


@dataclass(frozen=True, slots=True)
class EpisodeDiscovery:
    episodes: tuple[SearchEpisode, ...]
    skip_reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SupervisedEpisode:
    episode: SearchEpisode
    answer: tuple[CodeLocation, ...]
    candidate_answers: tuple[CodeLocation, ...]
    usage_evidence: tuple[UsageEvidence, ...]


@dataclass(frozen=True, slots=True)
class SupervisionBatch:
    episodes: tuple[SupervisedEpisode, ...]
    skip_reasons: tuple[str, ...]
    search_episode_count: int


@dataclass(frozen=True, slots=True)
class ReadSpan:
    file: str
    start_line: int
    end_line: int


@dataclass(frozen=True, slots=True)
class PendingFunction:
    file: str
    function: str
    producer_position: int
    read_event_index: int


@dataclass(frozen=True, slots=True)
class PendingClass:
    file: str
    class_name: str
    producer_position: int
    read_event_index: int


def is_search_event(event: TraceEvent) -> bool:
    """Return whether an assistant event contains at least one search call."""
    if event.role.lower() in {"system", "user", "tool"}:
        return False
    return any(_is_search_call(call) for call in _event_calls(event))


def find_search_episodes(events: Sequence[TraceEvent]) -> EpisodeDiscovery:
    """Bind each recognized search call to its result without executing trace input."""
    episodes: list[SearchEpisode] = []
    skipped: list[str] = []
    for position, event in enumerate(events):
        if event.role.lower() in {"system", "user", "tool"}:
            continue
        all_calls = _event_calls(event)
        calls = tuple(call for call in all_calls if _is_search_call(call))
        if not calls:
            continue
        results = _following_tool_results(events, position)
        identified = bool(calls) and all(call.id for call in calls)
        result_ids = bool(results) and all(result.tool_call_id for result in results)
        if len(all_calls) > 1 and not (identified and result_ids):
            skipped.append("ambiguous_tool_result")
            continue
        for call in calls:
            bound = (
                tuple(result for result in results if result.tool_call_id == call.id)
                if call.id and result_ids
                else results
            )
            context = _prompt_context(events, position)
            episodes.append(
                SearchEpisode(
                    anchor_event=event.index,
                    action_event=event,
                    tool_call=call,
                    context_events=context,
                    result_events=bound,
                    raw_action=(call.arguments or event.tool_input or event.text).strip(),
                )
            )
    return EpisodeDiscovery(tuple(episodes), tuple(skipped))


def normalize_action(action: str) -> str:
    """Collapse presentation-only whitespace in a trace action."""
    return " ".join(action.split())


def parse_episode_candidates(episode: SearchEpisode, repo: str) -> tuple[CandidateLocation, ...]:
    """Parse production Java locations from this episode's result events."""
    del repo  # Workspace normalization is independent of the GitHub slug.
    by_file: dict[str, CandidateLocation] = {}
    allow_functions = episode.tool_call.name.lower() != "find"
    for event in episode.result_events:
        for raw_line in (event.tool_output or event.text).splitlines():
            stripped = raw_line.strip()
            if _non_hit_line(stripped):
                continue
            match = _JAVA_LOCATION.search(stripped)
            if not match:
                continue
            file = _normalize_java_path(match.group("path"))
            if not file or not _is_production_java(file):
                continue
            line = int(match.group("line")) if match.group("line") else None
            function = _declared_function(match.group("text") or "") if allow_functions else None
            previous = by_file.get(file)
            functions = list(previous.functions if previous else ())
            if function and function not in functions:
                functions.append(function)
            by_file[file] = CandidateLocation(
                file=file,
                functions=tuple(functions),
                line=previous.line if previous and previous.line is not None else line,
                raw_result=previous.raw_result if previous else raw_line.strip(),
            )
    if by_file:
        return tuple(by_file.values())

    # Tool output may omit the file when the search targeted one explicit file.
    paths = _input_java_files(episode.tool_call)
    if len(paths) != 1:
        return ()
    lines = [
        line.strip()
        for event in episode.result_events
        for line in (event.tool_output or event.text).splitlines()
        if line.strip() and not _non_hit_line(line.strip())
    ]
    if not lines:
        return ()
    first = _UNQUALIFIED_LINE.match(lines[0])
    functions = (
        tuple(
            dict.fromkeys(
                function
                for line in lines
                if (function := _declared_function(_UNQUALIFIED_LINE.sub(r"\g<text>", line)))
            )
        )
        if allow_functions
        else ()
    )
    return (
        CandidateLocation(
            paths[0],
            functions,
            int(first.group("line")) if first else None,
            lines[0],
        ),
    )


def _non_hit_line(line: str) -> bool:
    """Reject status text and structured empty results before input-path fallback."""
    if _RESULT_STATUS.match(line):
        return True
    if not line.startswith(("[", "{")):
        return False
    try:
        value = json.loads(line)
    except json.JSONDecodeError:
        return False
    if value == []:
        return True
    return isinstance(value, dict) and (
        bool(value.get("error"))
        or any(value.get(key) == [] for key in ("results", "matches", "hits"))
    )


def _input_java_files(call: ToolCall) -> tuple[str, ...]:
    """Read unambiguous file arguments; never execute a trace command."""
    value = _action_mapping(call.arguments or "")
    raw_paths: list[str] = []
    commands: list[str] = []
    if value is not None:
        raw_paths.extend(value[key] for key in _INPUT_PATH_KEYS if isinstance(value.get(key), str))
        commands.extend(value[key] for key in _COMMAND_KEYS if isinstance(value.get(key), str))
    else:
        commands.append(call.arguments or "")

    for command in commands:
        try:
            lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
            lexer.whitespace_split = True
            lexer.commenters = ""
            tokens = list(lexer)
        except ValueError:
            continue
        in_search = False
        seen_pattern = False
        for token in tokens:
            if token in {"&&", "||", ";", "|"}:
                in_search = False
                seen_pattern = False
                continue
            if not in_search:
                in_search = token.lower() in _SEARCH_TOOLS
                continue
            if token.startswith("-"):
                continue
            # An apparent filename before the search pattern may itself be
            # that pattern. Shell fallback therefore requires a prior term.
            if seen_pattern and "/" in token and token.endswith(".java"):
                raw_paths.append(token)
            else:
                seen_pattern = True

    found: list[str] = []
    for path in raw_paths:
        if any(char in path for char in "*?[]{}"):
            continue
        normalized = _normalize_java_path(path)
        if normalized and _is_production_java(normalized) and normalized not in found:
            found.append(normalized)
    return tuple(found)


def supervise_search_episodes(
    case: TraceCase,
    *,
    grounder: FunctionGrounder | None = None,
    strict_functions: bool = False,
    allowed_event_ids: frozenset[int] | None = None,
    include_final_answer: bool = True,
    deduplicate: bool = True,
) -> SupervisionBatch:
    """Build gold and weak candidates from deterministic later-use evidence."""
    discovery = find_search_episodes(case.events)
    episodes = tuple(
        replace(episode, candidates=parse_episode_candidates(episode, case.repo))
        for episode in discovery.episodes
    )
    evidence: list[list[UsageEvidence]] = [[] for _ in episodes]

    strict = strict_functions or grounder is not None
    if grounder is not None:
        _collect_grounded_evidence(
            case.events,
            episodes,
            evidence,
            grounder,
            allowed_event_ids=allowed_event_ids,
            include_final_answer=include_final_answer,
        )
    else:
        _collect_legacy_evidence(
            case.events,
            episodes,
            evidence,
            include_functions=not strict,
            precise_reads=strict,
            allowed_event_ids=allowed_event_ids,
        )
        if not strict and include_final_answer:
            _add_final_answer_function_evidence(case.events, episodes, evidence)

    skipped = list(discovery.skip_reasons)
    supervised: list[SupervisedEpisode] = []
    for episode, items in zip(episodes, evidence, strict=True):
        if not episode.candidates:
            skipped.append("no_candidates")
            continue
        if not items:
            skipped.append("no_usage_evidence")
            continue
        gold_files = {item.file for item in items}
        answer = tuple(
            CodeLocation(
                candidate.file,
                tuple(
                    dict.fromkeys(
                        function
                        for item in items
                        if item.file == candidate.file
                        for function in item.functions
                    )
                ),
                tuple(
                    dict.fromkeys(
                        class_name
                        for item in items
                        if item.file == candidate.file
                        for class_name in item.classes
                    )
                ),
            )
            for candidate in episode.candidates
            if candidate.file in gold_files
        )
        candidates = tuple(
            CodeLocation(candidate.file, candidate.functions if not strict else ())
            for candidate in episode.candidates
            if candidate.file not in gold_files
        )
        supervised.append(SupervisedEpisode(episode, answer, candidates, tuple(items)))

    if not deduplicate:
        return SupervisionBatch(tuple(supervised), tuple(skipped), len(discovery.episodes))

    deduplicated: dict[tuple[object, ...], SupervisedEpisode] = {}
    for episode in supervised:
        signature = _episode_signature(episode)
        if signature in deduplicated:
            skipped.append("duplicate_episode")
        deduplicated[signature] = episode
    kept = tuple(sorted(deduplicated.values(), key=lambda item: item.episode.anchor_event))
    return SupervisionBatch(kept, tuple(skipped), len(discovery.episodes))


def _collect_legacy_evidence(
    events: Sequence[TraceEvent],
    episodes: Sequence[SearchEpisode],
    evidence: list[list[UsageEvidence]],
    *,
    include_functions: bool,
    precise_reads: bool,
    allowed_event_ids: frozenset[int] | None = None,
) -> None:
    """Collect file evidence with optional legacy function inference."""
    for event in events:
        if allowed_event_ids is not None and event.index not in allowed_event_ids:
            continue
        kind = _usage_kind(event, precise_reads=precise_reads)
        if kind is None and (event.role.lower() != "assistant" or bool(_event_calls(event))):
            continue
        prior = [
            (position, episode)
            for position, episode in enumerate(episodes)
            if episode.anchor_event < event.index and episode.candidates
        ]
        if not prior:
            continue
        # A later search result supersedes an older producer for the same file.
        latest: dict[str, tuple[int, CandidateLocation]] = {}
        for position, episode in prior:
            for candidate in episode.candidates:
                latest[candidate.file] = (position, candidate)
        action = _event_action(event)
        matched = _match_candidate(action, [item[1] for item in latest.values()])
        if kind is None:
            matched = tuple(
                candidate for candidate in matched if _is_qualified_reference(action, candidate)
            )
            kind = "referenced"
        for candidate in matched:
            position, owned = latest[candidate.file]
            functions = _evidenced_functions(event, owned, kind) if include_functions else ()
            item = UsageEvidence(owned.file, functions, event.index, kind)
            if item not in evidence[position]:
                evidence[position].append(item)


def _collect_grounded_evidence(
    events: Sequence[TraceEvent],
    episodes: Sequence[SearchEpisode],
    evidence: list[list[UsageEvidence]],
    grounder: FunctionGrounder,
    *,
    allowed_event_ids: frozenset[int] | None = None,
    include_final_answer: bool = True,
) -> None:
    """Collect file evidence and confirm only functions read before later use."""
    pending: list[PendingFunction] = []
    pending_classes: list[PendingClass] = []

    for event in events:
        if allowed_event_ids is not None and event.index not in allowed_event_ids:
            continue
        kind = _usage_kind(event, precise_reads=True)
        if kind is None and (event.role.lower() != "assistant" or bool(_event_calls(event))):
            continue
        prior = [
            (position, episode)
            for position, episode in enumerate(episodes)
            if episode.anchor_event < event.index and episode.candidates
        ]
        if not prior:
            continue
        latest: dict[str, tuple[int, CandidateLocation]] = {}
        for position, episode in prior:
            for candidate in episode.candidates:
                latest[candidate.file] = (position, candidate)

        action = _event_action(event)
        matched = _match_candidate(action, [item[1] for item in latest.values()])
        class_matches = _pending_class_matches(action, event.index, latest, pending_classes)
        if kind == "searched":
            matched = tuple(
                dict.fromkeys(
                    (
                        *matched,
                        *_pending_search_candidates(action, event.index, latest, pending),
                        *(latest[file][1] for file in class_matches),
                    )
                )
            )
        if kind is None:
            matched = tuple(
                candidate
                for candidate in dict.fromkeys(
                    (*matched, *(latest[file][1] for file in class_matches))
                )
                if _is_qualified_reference(action, candidate)
                or candidate.file in class_matches
                or _mentions_pending_function(
                    action,
                    candidate.file,
                    latest[candidate.file][0],
                    event.index,
                    pending,
                )
            )
            kind = "referenced"
        read_span = _read_span(event) if kind == "opened" else None

        for candidate in matched:
            position, owned = latest[candidate.file]
            confirmed = _confirmed_pending_functions(
                event,
                kind,
                owned.file,
                position,
                pending,
                read_span,
                grounder,
            )
            confirmed_classes = _confirmed_pending_classes(
                action, owned.file, position, event.index, pending_classes, class_matches, grounder
            )
            item = UsageEvidence(owned.file, confirmed, event.index, kind, confirmed_classes)
            if item not in evidence[position]:
                evidence[position].append(item)

            if read_span is not None and read_span.file == owned.file:
                for function in grounder.functions_in_range(
                    owned.file, read_span.start_line, read_span.end_line
                ):
                    candidate_function = PendingFunction(
                        owned.file, function, position, event.index
                    )
                    if candidate_function not in pending:
                        pending.append(candidate_function)
                for class_name in grounder.classes_in_range(
                    owned.file, read_span.start_line, read_span.end_line
                ):
                    candidate_class = PendingClass(owned.file, class_name, position, event.index)
                    if candidate_class not in pending_classes:
                        pending_classes.append(candidate_class)

    final = _final_answer(events) if include_final_answer else None
    if final is None or not _FINAL_POSITIVE.search(final[1]):
        return
    final_event, text = final
    for item in pending:
        position = item.producer_position
        latest = _latest_producer(episodes, item.file, final_event.index)
        if latest is None or latest[0] != position:
            continue
        if not _mentions_exact_file(text, item.file):
            continue
        if not _is_positive_function_mention(text, item.function):
            continue
        functions = grounder.existing_functions(item.file, (item.function,))
        if functions:
            final_evidence = UsageEvidence(item.file, functions, final_event.index, "final_answer")
            if final_evidence not in evidence[position]:
                evidence[position].append(final_evidence)


def _add_final_answer_function_evidence(
    events: Sequence[TraceEvent],
    episodes: Sequence[SearchEpisode],
    evidence: list[list[UsageEvidence]],
) -> None:
    """Use a final summary only to fill functions for an already-used result file."""
    final = _final_answer(events)
    if final is None or not _FINAL_POSITIVE.search(final[1]):
        return
    final_event, text = final
    for position, episode in enumerate(episodes):
        for candidate in episode.candidates:
            # A final summary cannot promote an otherwise unused search result.
            file_evidence = [item for item in evidence[position] if item.file == candidate.file]
            if not file_evidence or any(item.functions for item in file_evidence):
                continue
            if not _mentions_exact_file(text, candidate.file):
                continue
            edited = _edited_functions(
                events, candidate.file, episode.anchor_event, final_event.index
            )
            functions = tuple(
                function for function in edited if _is_positive_function_mention(text, function)
            )
            if functions:
                evidence[position].append(
                    UsageEvidence(candidate.file, functions, final_event.index, "final_answer")
                )


def _final_answer(events: Sequence[TraceEvent]) -> tuple[TraceEvent, str] | None:
    """Return the last explicit finish message."""
    for event in reversed(events):
        if event.role.lower() != "assistant":
            continue
        for call in reversed(_event_calls(event)):
            if call.name.strip().lower() != "finish":
                continue
            data = _action_mapping(call.arguments or "")
            message = data.get("message") if data else None
            if isinstance(message, str) and message.strip():
                return event, message.strip()
    return None


def extract_trace_answer(case: TraceCase) -> tuple[CodeLocation, ...]:
    """Extract final locations while allowing only existing reference-gold files."""
    final = _final_answer(case.events)
    if final is None or not case.answer:
        return ()
    final_event, text = final
    matched = _mentioned_trace_locations(text, case.answer)
    if not matched:
        return ()

    candidates = {
        location.file: tuple(
            dict.fromkeys(
                (
                    *location.functions,
                    *_edited_functions(case.events, location.file, -1, final_event.index),
                )
            )
        )
        for location in matched
    }
    owners: dict[str, set[str]] = defaultdict(set)
    for file, functions in candidates.items():
        for function in functions:
            owners[function].add(file)

    return tuple(
        CodeLocation(
            location.file,
            tuple(
                function
                for function in candidates[location.file]
                if _mentions_trace_function(text, location.file, function, owners[function])
            ),
        )
        for location in matched
    )


def _mentioned_trace_locations(
    text: str, locations: Sequence[CodeLocation]
) -> tuple[CodeLocation, ...]:
    """Return final-answer files, allowing a basename only when it is unique."""
    path_text = text.replace("`", "")
    basenames: dict[str, list[CodeLocation]] = defaultdict(list)
    for location in locations:
        basenames[PurePosixPath(location.file).name].append(location)

    found: list[CodeLocation] = []
    for location in locations:
        basename = PurePosixPath(location.file).name
        basename_match = re.search(rf"(?<![\w$]){re.escape(basename)}(?![\w$])", text)
        if _mentions_exact_file(path_text, location.file) or (
            len(basenames[basename]) == 1 and basename_match
        ):
            found.append(location)
    return tuple(found)


def _mentions_trace_function(text: str, file: str, function: str, owners: set[str]) -> bool:
    """Accept an explicit function mention, disambiguating shared names by class."""
    if not re.search(rf"(?<![\w$]){re.escape(function)}(?![\w$])", text):
        return False
    if len(owners) == 1:
        return True
    class_name = PurePosixPath(file).stem
    return bool(
        re.search(
            rf"(?<![\w$]){re.escape(class_name)}\s*\.\s*"
            rf"{re.escape(function)}(?![\w$])",
            text,
        )
    )


def _edited_functions(
    events: Sequence[TraceEvent], file: str, after: int, before: int
) -> tuple[str, ...]:
    """Extract Java declarations from edits to one exact candidate path."""
    found: list[str] = []
    for event in events:
        if not after < event.index < before or _usage_kind(event) != "edited":
            continue
        if not _mentions_exact_file(_event_action(event), file):
            continue
        for text in _edit_bodies(event):
            for line in text.splitlines():
                function = _declared_function(line)
                if function and function not in found:
                    found.append(function)
    return tuple(found)


def _edit_bodies(event: TraceEvent) -> tuple[str, ...]:
    """Decode the source-bearing fields of an edit action."""
    found: list[str] = []
    for raw in [*(call.arguments or "" for call in _event_calls(event)), event.tool_input or ""]:
        data = _action_mapping(raw)
        if data:
            found.extend(data[key] for key in _EDIT_BODY_KEYS if isinstance(data.get(key), str))
    return tuple(dict.fromkeys(found))


def _mentions_exact_file(text: str, file: str) -> bool:
    """Match a complete normalized Java path, never a basename alone."""
    return any(
        _normalize_java_path(match.group("path")) == file
        for match in _JAVA_LOCATION.finditer(text.replace("\\", "/"))
    )


def _is_positive_function_mention(text: str, function: str) -> bool:
    """Reject final-summary mentions immediately described as existing or unchanged."""
    matches = list(re.finditer(rf"(?<![\w$]){re.escape(function)}(?![\w$])", text))
    return any(
        not _FINAL_NEGATIVE.search(text[max(0, match.start() - 24) : match.end() + 64])
        for match in matches
    )


def _latest_producer(
    episodes: Sequence[SearchEpisode], file: str, before: int
) -> tuple[int, CandidateLocation] | None:
    """Return the latest search episode that produced ``file`` before an event."""
    latest: tuple[int, CandidateLocation] | None = None
    for position, episode in enumerate(episodes):
        if episode.anchor_event >= before:
            continue
        for candidate in episode.candidates:
            if candidate.file == file:
                latest = position, candidate
    return latest


def _confirmed_pending_functions(
    event: TraceEvent,
    kind: str,
    file: str,
    producer_position: int,
    pending: Sequence[PendingFunction],
    read_span: ReadSpan | None,
    grounder: FunctionGrounder,
) -> tuple[str, ...]:
    """Confirm functions from an earlier read using this later agent action."""
    eligible = [
        item
        for item in pending
        if item.file == file
        and item.producer_position == producer_position
        and item.read_event_index < event.index
    ]
    if not eligible:
        return ()

    names: set[str]
    if read_span is not None and read_span.file == file:
        names = set(grounder.functions_in_range(file, read_span.start_line, read_span.end_line))
    else:
        text = _event_action(event)
        if kind == "edited":
            text = "\n".join((text, *_edit_bodies(event)))
        names = {
            item.function
            for item in eligible
            if re.search(rf"(?<![\w$]){re.escape(item.function)}(?![\w$])", text)
        }

    requested = [item.function for item in eligible if item.function in names]
    return grounder.existing_functions(file, requested)


def _pending_class_matches(
    action: str,
    event_index: int,
    latest: Mapping[str, tuple[int, CandidateLocation]],
    pending: Sequence[PendingClass],
) -> dict[str, tuple[str, ...]]:
    """Resolve class-name-only references when one current file owns the name."""
    eligible = [
        item
        for item in pending
        if item.read_event_index < event_index
        and item.file in latest
        and latest[item.file][0] == item.producer_position
        and re.search(rf"(?<![\w$]){re.escape(item.class_name)}(?![\w$])", action)
    ]
    owners: dict[str, set[str]] = defaultdict(set)
    for item in eligible:
        owners[item.class_name].add(item.file)
    matched: dict[str, list[str]] = defaultdict(list)
    for item in eligible:
        if len(owners[item.class_name]) == 1 and item.class_name not in matched[item.file]:
            matched[item.file].append(item.class_name)
    return {file: tuple(names) for file, names in matched.items()}


def _confirmed_pending_classes(
    action: str,
    file: str,
    producer_position: int,
    event_index: int,
    pending: Sequence[PendingClass],
    class_matches: Mapping[str, tuple[str, ...]],
    grounder: FunctionGrounder,
) -> tuple[str, ...]:
    """Confirm only classes read earlier under this still-current producer."""
    names = (
        item.class_name
        for item in pending
        if item.file == file
        and item.producer_position == producer_position
        and item.read_event_index < event_index
        and (_mentions_exact_file(action, file) or item.class_name in class_matches.get(file, ()))
    )
    return grounder.existing_classes(file, names)


def _mentions_pending_function(
    action: str,
    file: str,
    producer_position: int,
    event_index: int,
    pending: Sequence[PendingFunction],
) -> bool:
    """Accept a unique filename reference only when it names an earlier pending function."""
    return any(
        item.file == file
        and item.producer_position == producer_position
        and item.read_event_index < event_index
        and re.search(rf"(?<![\w$]){re.escape(item.function)}(?![\w$])", action)
        for item in pending
    )


def _pending_search_candidates(
    action: str,
    event_index: int,
    latest: Mapping[str, tuple[int, CandidateLocation]],
    pending: Sequence[PendingFunction],
) -> tuple[CandidateLocation, ...]:
    """Resolve a later function-name search only when each name has one owner."""
    eligible = [
        item
        for item in pending
        if item.read_event_index < event_index
        and item.file in latest
        and latest[item.file][0] == item.producer_position
        and re.search(rf"(?<![\w$]){re.escape(item.function)}(?![\w$])", action)
    ]
    owners: dict[str, set[str]] = defaultdict(set)
    for item in eligible:
        owners[item.function].add(item.file)
    files = {item.file for item in eligible if len(owners[item.function]) == 1}
    return tuple(latest[file][1] for file in latest if file in files)


def _read_span(event: TraceEvent) -> ReadSpan | None:
    """Parse one unambiguous Java source range from a read action."""
    raw_actions = [*(call.arguments or "" for call in _event_calls(event))]
    if event.tool_input:
        raw_actions.append(event.tool_input)

    shell_commands: list[str] = []
    for raw in dict.fromkeys(raw_actions):
        data = _action_mapping(raw)
        if data:
            path = data.get("path")
            value = data.get("view_range")
            if (
                isinstance(path, str)
                and isinstance(value, Sequence)
                and not isinstance(value, str)
                and len(value) == 2
                and all(isinstance(item, int) for item in value)
            ):
                file = _normalize_java_path(path)
                start, end = int(value[0]), int(value[1])
                if file and _is_production_java(file) and 0 < start <= end:
                    return ReadSpan(file, start, end)
            shell_commands.extend(
                value for key in _COMMAND_KEYS if isinstance((value := data.get(key)), str)
            )
        else:
            shell_commands.append(raw)

    for command in shell_commands:
        span = _sed_read_span(command)
        if span is not None:
            return span
    return None


def _sed_read_span(command: str) -> ReadSpan | None:
    """Parse direct ``sed -n N[,M]p FILE`` reads without evaluating shell syntax."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    if not tokens or tokens[0].lower() != "sed" or "-n" not in tokens[1:]:
        return None

    ranges = [match for token in tokens[1:] if (match := re.fullmatch(r"(\d+)(?:,(\d+))?p", token))]
    files = tuple(
        dict.fromkeys(
            file
            for token in tokens[1:]
            if (file := _normalize_java_path(token)) and _is_production_java(file)
        )
    )
    if len(ranges) != 1 or len(files) != 1:
        return None
    start = int(ranges[0].group(1))
    end = int(ranges[0].group(2) or start)
    return ReadSpan(files[0], start, end) if 0 < start <= end else None


def _usage_kind(event: TraceEvent, *, precise_reads: bool = False) -> str | None:
    """Classify a later assistant action as opened, searched, or edited."""
    if event.role.lower() != "assistant":
        return None
    operation = _action_operation(event)
    if operation in _EDIT_ACTIONS:
        return "edited"
    if operation in _OPEN_ACTIONS or (precise_reads and _read_span(event) is not None):
        return "opened"
    calls = _event_calls(event)
    if any(_is_search_call(call) for call in calls):
        return "searched"
    return None


def _match_candidate(
    action: str, candidates: Sequence[CandidateLocation]
) -> tuple[CandidateLocation, ...]:
    """Prefer complete paths, then unique suffixes, then unique basenames."""
    if not action:
        return ()
    normalized = action.replace("\\", "/")
    exact = [candidate for candidate in candidates if candidate.file in normalized]
    if exact:
        return tuple(dict.fromkeys(exact))

    mentioned = [
        _normalize_java_path(match.group("path")) for match in _JAVA_LOCATION.finditer(normalized)
    ]
    suffixes: list[CandidateLocation] = []
    for path in mentioned:
        if "/" not in path:
            continue
        matches = [
            candidate
            for candidate in candidates
            if candidate.file == path or candidate.file.endswith(f"/{path}")
        ]
        if len(matches) == 1:
            suffixes.extend(matches)
    if suffixes:
        return tuple(dict.fromkeys(suffixes))

    found: list[CandidateLocation] = []
    for basename in {PurePosixPath(path).name for path in mentioned}:
        matches = [
            candidate for candidate in candidates if PurePosixPath(candidate.file).name == basename
        ]
        if len(matches) == 1:
            found.extend(matches)
    return tuple(dict.fromkeys(found))


def _event_action(event: TraceEvent) -> str:
    parts = [call.arguments or "" for call in _event_calls(event)]
    if event.tool_input:
        parts.append(event.tool_input)
    if event.text:
        parts.append(event.text)
    return "\n".join(dict.fromkeys(part for part in parts if part))


def _action_operation(event: TraceEvent) -> str:
    for raw in [call.arguments or "" for call in _event_calls(event)]:
        data = _action_mapping(raw)
        if data:
            command = next(
                (data[key] for key in _COMMAND_KEYS if isinstance(data.get(key), str)),
                None,
            )
            if command:
                try:
                    return shlex.split(command)[0].lower()
                except (ValueError, IndexError):
                    return command.lower()
    name = (event.tool_name or "").strip().lower()
    return name


def _action_mapping(value: str) -> Mapping[str, object] | None:
    pending: object | None = value
    for _ in range(3):
        if isinstance(pending, Mapping):
            return pending
        if not isinstance(pending, str):
            return None
        if len(pending) >= 2 and pending[0] == pending[-1] == "'":
            pending = pending[1:-1]
            continue
        parsed = _parse_action(pending)
        if parsed == pending:
            return None
        pending = parsed
    return pending if isinstance(pending, Mapping) else None


def _is_qualified_reference(action: str, candidate: CandidateLocation) -> bool:
    if candidate.file in action.replace("\\", "/"):
        return True
    basename = PurePosixPath(candidate.file).name
    has_basename = re.search(rf"(?<![\w$]){re.escape(basename)}(?![\w$])", action)
    return bool(has_basename and _mentioned_functions(action, candidate))


def _evidenced_functions(
    event: TraceEvent, candidate: CandidateLocation, kind: str
) -> tuple[str, ...]:
    action = _event_action(event)
    found = list(_mentioned_functions(action, candidate))
    read_range = _read_range(event) if kind == "opened" else None
    if (
        read_range
        and candidate.line is not None
        and read_range[0] <= candidate.line <= read_range[1]
    ):
        for function in candidate.functions:
            if function not in found:
                found.append(function)
    return tuple(found)


def _mentioned_functions(action: str, candidate: CandidateLocation) -> tuple[str, ...]:
    return tuple(
        function
        for function in candidate.functions
        if re.search(rf"(?<![\w$]){re.escape(function)}(?![\w$])", action)
    )


def _read_range(event: TraceEvent) -> tuple[int, int] | None:
    for raw in [call.arguments or "" for call in _event_calls(event)]:
        data = _action_mapping(raw)
        if not data:
            continue
        value = data.get("view_range")
        if (
            isinstance(value, Sequence)
            and not isinstance(value, str)
            and len(value) == 2
            and all(isinstance(item, int) for item in value)
        ):
            return int(value[0]), int(value[1])
    return None


def _episode_signature(value: SupervisedEpisode) -> tuple[object, ...]:
    return (
        normalize_action(value.episode.raw_action),
        tuple(sorted(value.answer, key=lambda item: (item.file, item.functions))),
        tuple(sorted(value.candidate_answers, key=lambda item: (item.file, item.functions))),
    )


def _event_calls(event: TraceEvent) -> tuple[ToolCall, ...]:
    tool_calls = getattr(event, "tool_calls", ())
    if tool_calls:
        return tuple(tool_calls)
    tool_name = getattr(event, "tool_name", None)
    if tool_name:
        return (
            ToolCall(
                getattr(event, "tool_call_id", None),
                tool_name,
                getattr(event, "tool_input", None) or getattr(event, "text", ""),
            ),
        )
    return ()


def _is_search_call(call: ToolCall) -> bool:
    if call.name.strip().lower() in _SEARCH_TOOLS:
        return True
    return _contains_search_command((call.arguments or "").strip())


def _contains_search_command(action: str) -> bool:
    pending = [action]
    seen: set[str] = set()
    while pending:
        candidate = pending.pop().strip()
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        if len(candidate) >= 2 and candidate[0] == candidate[-1] == "'":
            pending.append(candidate[1:-1])
            continue
        if _has_search_segment(candidate):
            return True
        parsed = _parse_action(candidate)
        if isinstance(parsed, str):
            pending.append(parsed)
        elif isinstance(parsed, Mapping):
            pending.extend(
                value for key in _COMMAND_KEYS if isinstance((value := parsed.get(key)), str)
            )
    return False


def _has_search_segment(command: str) -> bool:
    """Recognize source searches at shell starts, excluding pipe filters."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        return False

    at_start = True
    for token in tokens:
        lowered = token.lower()
        if at_start:
            if lowered in {"find", "grep", "rg"}:
                return True
            at_start = False
        if token in {"&&", "||", ";"}:
            at_start = True
        elif token == "|":
            at_start = False
    return False


def _parse_action(value: str) -> object | None:
    for parser in (json.loads, ast.literal_eval):
        try:
            return parser(value)
        except (ValueError, SyntaxError, TypeError):
            continue
    return None


def _following_tool_results(events: Sequence[TraceEvent], position: int) -> tuple[TraceEvent, ...]:
    found: list[TraceEvent] = []
    for event in events[position + 1 :]:
        role = event.role.lower()
        if role in {"assistant", "user", "system"}:
            break
        if role == "tool" or event.tool_output is not None:
            found.append(event)
    return tuple(found)


def _prompt_context(events: Sequence[TraceEvent], position: int) -> tuple[TraceEvent, ...]:
    action = events[position]
    prior = next(
        (
            event
            for event in reversed(events[:position])
            if event.role.lower() == "assistant" and event.text.strip()
        ),
        None,
    )
    return (prior, action) if prior is not None else (action,)


def _normalize_java_path(path: str) -> str:
    value = path.strip().replace("\\", "/")
    if "/workspace/" in value:
        value = value.partition("/workspace/")[2]
        value = value.split("/", 1)[1] if "/" in value else ""
    value = value.removeprefix("./")
    if value.startswith(("a/", "b/")):
        value = value[2:]
    return value.lstrip("/")


def _is_production_java(path: str) -> bool:
    parsed = PurePosixPath(path)
    if parsed.suffix.lower() != ".java":
        return False
    if any(part.lower() in _IGNORED_DIRS for part in parsed.parts[:-1]):
        return False
    return re.search(r"(?:Test|Tests|TestCase|IT)\.java$", parsed.name) is None


def _declared_function(line: str) -> str | None:
    text = line.strip()
    if not text or text.startswith(("//", "/*", "*", "@")) or "(" not in text:
        return None
    before, after = text.split("(", 1)
    if "." in before or "=" in before or "->" in text:
        return None
    words = _IDENTIFIER.findall(before)
    if not words or "new" in words or words[-1] in _CONTROL_WORDS:
        return None
    if len(words) == 1 and "{" not in after:
        return None
    return words[-1]
