"""Deterministic search episodes and source evidence from recorded tool calls."""

from __future__ import annotations

import ast
import json
import re
import shlex
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import PurePosixPath

from evaluation.function_grounding import FunctionGrounder
from evaluation.models import CodeLocation, ToolCall, TraceCase, TraceEvent, UsageEvidence
from evaluation.trace_commands import (
    SourceAction,
    is_compound_search,
    is_search_command_head,
    is_shell_edit,
    parse_source_actions,
    repository_path,
    search_command_prefix,
    split_and_commands,
)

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
_SHELL_TOOLS = {
    "bash",
    "execute_bash",
    "exec_command",
    "run_command",
    "run_shell_command",
    "shell",
    "terminal",
}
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
    r"\b(?:add(?:ed)?|chang(?:e|ed)|creat(?:e|ed)|implement(?:ed)?|updat(?:e|ed))\b", re.I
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
_TRUNCATION = re.compile(
    r"^\s*(?:\[.*truncat|\.\.\.\s*(?:\[?truncat|\(\d+ (?:lines|tokens)))", re.I
)
_SOURCE_RESULT = re.compile(r"^(?P<path>[^:\t]+?)(?::(?P<line>[1-9]\d{0,9}):.*)?$")
_SOURCE_MENTION = re.compile(r"[\w./-]+\.(?:py|java)\b")
_UNQUALIFIED_LINE = re.compile(r"^(?P<line>[1-9]\d{0,9}):\s?(?P<text>.*)$")


@dataclass(frozen=True, slots=True)
class CandidateLocation:
    file: str
    functions: tuple[str, ...]
    line: int | None
    raw_result: str
    classes: tuple[str, ...] = ()
    extracted: bool = False


@dataclass(frozen=True, slots=True)
class SearchEpisode:
    anchor_event: int
    action_event: TraceEvent
    tool_call: ToolCall
    context_events: tuple[TraceEvent, ...]
    result_events: tuple[TraceEvent, ...]
    raw_action: str
    candidates: tuple[CandidateLocation, ...] = ()
    compound_search: bool = False

    @property
    def key(self) -> tuple[int, str | None, tuple[int, ...]]:
        """Distinguish searches that share a parallel assistant event."""
        return (
            self.anchor_event,
            self.tool_call.id,
            tuple(event.index for event in self.result_events),
        )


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
    span: ReadSpan | None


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


def find_search_episodes(
    events: Sequence[TraceEvent], *, case: TraceCase | None = None
) -> EpisodeDiscovery:
    """Bind each recognized search call to its result without executing trace input."""
    episodes: list[SearchEpisode] = []
    skipped: list[str] = []
    previous_note = None
    for position, event in enumerate(events):
        prior = previous_note
        if event.role.lower() == "assistant" and event.text.strip():
            previous_note = event
        if event.role.lower() in {"system", "user", "tool"}:
            continue
        all_calls = _event_calls(event)
        calls = []
        for call in all_calls:
            compound = call.name.lower() in _SHELL_TOOLS | _SEARCH_TOOLS and is_compound_search(
                _shell_argument(call)
            )
            if compound or _is_case_search(call, case):
                calls.append((call, compound))
        if not calls:
            continue
        results = _following_tool_results(events, position)
        call_ids = Counter(call.id for call in all_calls)
        identified = all(call.id and call_ids[call.id] == 1 for call, _ in calls)
        result_ids = bool(results) and all(result.tool_call_id for result in results)
        scoped = case is not None and _uses_static_scope(case)
        has_result_ids = any(result.tool_call_id for result in results)
        if (len(all_calls) > 1 and not (identified and result_ids)) or (
            scoped and has_result_ids and not identified
        ):
            skipped.append("ambiguous_tool_result")
            continue
        for call, compound in calls:
            bound = (
                tuple(result for result in results if result.tool_call_id == call.id)
                if call.id and (has_result_ids if scoped else result_ids)
                else results
            )
            context = (prior, event) if prior is not None else (event,)
            episodes.append(
                SearchEpisode(
                    anchor_event=event.index,
                    action_event=event,
                    tool_call=call,
                    context_events=context,
                    result_events=bound,
                    raw_action=(call.arguments or event.tool_input or event.text).strip(),
                    compound_search=compound,
                )
            )
    return EpisodeDiscovery(tuple(episodes), tuple(skipped))


def has_early_source_search(case: TraceCase) -> bool:
    """Prefilter early searches, deferring compound result extraction to mining."""
    edit_at = next(
        (
            event.index
            for event in case.events
            if event.role.lower() == "assistant"
            and (
                _action_operation(event) in _EDIT_ACTIONS
                or any(_is_edit_call(call) for call in _event_calls(event))
            )
        ),
        None,
    )
    return any(
        (edit_at is None or all(result.index < edit_at for result in episode.result_events))
        and (
            parse_episode_candidates(episode, case.repo, case=case)
            or (
                episode.compound_search
                and any(
                    line.strip() and not _non_hit_line(line.strip())
                    for result in episode.result_events
                    for line in (result.tool_output or result.text).splitlines()
                )
            )
        )
        for episode in find_search_episodes(case.events, case=case).episodes
    )


def early_trace_prefix(case: TraceCase) -> tuple[tuple[TraceEvent, ...], int | None]:
    """Stop at the first action that could expose source, using original trace order."""
    prefix = []
    pending_overview = False
    for event in case.events:
        role = event.role.lower()
        if role == "assistant":
            calls = _event_calls(event)
            pending_overview = False
            if calls:
                if len(calls) != 1 or not _is_directory_overview(calls[0], case):
                    return tuple(prefix), event.index
                pending_overview = True
            if calls:
                prefix.append(
                    TraceEvent(
                        event.index,
                        role,
                        "",
                        calls[0].name,
                        _shell_argument(calls[0]),
                        tool_call_id=calls[0].id,
                    )
                )
            elif event.text.strip():
                prefix.append(TraceEvent(event.index, role, event.text))
        elif role == "tool":
            if not pending_overview:
                return tuple(prefix), event.index
            pending_overview = False
            call = _event_calls(prefix[-1])[0]
            if (call.id or event.tool_call_id) and call.id != event.tool_call_id:
                return tuple(prefix), event.index
            lines = _result_lines(event)
            if lines:
                prefix.append(
                    replace(event, text="", tool_input=None, tool_output="\n".join(lines))
                )
        elif role not in {"system", "user"}:
            return tuple(prefix), event.index
    return tuple(prefix), None


def _is_directory_overview(call: ToolCall, case: TraceCase) -> bool:
    """Keep only directory listings with no targeted file or dynamic operands."""
    if call.name.lower() not in _SHELL_TOOLS:
        return False
    command = _shell_argument(call).strip()
    if command == "pwd":
        return True
    actions = _static_actions(call, case)
    return (
        bool(actions)
        and actions[0].kind == "enumerate"
        and re.match(r"^(?:cd\s+.+?\s*&&\s*)?ls(?:\s|$)", command) is not None
        and all(not PurePosixPath(path).suffix for path in actions[0].paths)
    )


def normalize_action(action: str) -> str:
    """Collapse presentation-only whitespace in a trace action."""
    return " ".join(action.split())


def parse_episode_candidates(
    episode: SearchEpisode, repo: str, *, case: TraceCase | None = None
) -> tuple[CandidateLocation, ...]:
    """Parse production source locations from the paired result events."""
    if case is not None and _uses_static_scope(case):
        return _static_candidates(episode, case)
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


def _uses_static_scope(case: TraceCase) -> bool:
    return case.language.lower() != "java" or isinstance(case.raw.get("workspace_root"), str)


def _scope(case: TraceCase, call: ToolCall) -> tuple[str, str]:
    root = str(case.raw.get("workspace_root") or "/")
    data = _action_mapping(call.arguments or "") or {}
    cwd = data.get("workdir") or data.get("cwd") or case.raw.get("cwd") or root
    return root, str(cwd)


def _shell_argument(call: ToolCall) -> str:
    raw = call.arguments or ""
    data = _action_mapping(raw)
    if data is None:
        decoded = _parse_action(raw)
        return decoded if isinstance(decoded, str) else raw
    return next((data[key] for key in _COMMAND_KEYS if isinstance(data.get(key), str)), "")


def _static_actions(call: ToolCall, case: TraceCase) -> tuple[SourceAction, ...]:
    root, cwd = _scope(case, call)
    name = call.name.strip().lower()
    command = _shell_argument(call)
    if name in _SHELL_TOOLS or name in _SEARCH_TOOLS:
        parsed = parse_source_actions(command, workspace_root=root, cwd=cwd)
        if parsed:
            return parsed
    # Structured native tools have their own operand schema.
    data = _action_mapping(call.arguments or "")
    if not data:
        return ()
    operation = data.get("command") if name == "str_replace_editor" else name
    if not isinstance(operation, str) or operation not in _SEARCH_TOOLS | {"view", "open", "read"}:
        return ()
    value = next((data[key] for key in _INPUT_PATH_KEYS if isinstance(data.get(key), str)), "")
    path = repository_path(value, workspace_root=root, cwd=cwd)
    directory = repository_path(".", workspace_root=root, cwd=cwd)
    if directory is None or (value and path is None):
        return ()
    paths = (path,) if path is not None else ()
    if operation in _SEARCH_TOOLS:
        if command:
            return ()
        return (
            SourceAction("enumerate" if operation == "find" else "search", paths, cwd=directory),
        )
    if path is None:
        return ()
    view = data.get("view_range")
    if (
        isinstance(view, list)
        and len(view) == 2
        and all(type(line) is int for line in view)
        and 0 < view[0] <= view[1]
    ):
        return (SourceAction("read_range", paths, (view[0], view[1]), directory),)
    return (SourceAction("read_file", paths, cwd=directory),)


def _is_case_search(call: ToolCall, case: TraceCase | None) -> bool:
    if case is not None and _uses_static_scope(case):
        return any(action.kind in {"search", "enumerate"} for action in _static_actions(call, case))
    if case is not None and re.search(
        r"(?:^|&&|;)\s*find\b.*\s-(?:exec(?:dir)?|delete|ok(?:dir)?)\b", _shell_argument(call)
    ):
        return False
    if _is_search_call(call):
        return True
    return any(
        action.kind in {"search", "enumerate"}
        for action in parse_source_actions(_shell_argument(call), workspace_root="/", cwd="/")
    )


def is_production_source(file: str, language: str) -> bool:
    if language.lower() == "java":
        return _is_production_java(file)
    path = PurePosixPath(file)
    return (
        language.lower() == "python"
        and path.suffix == ".py"
        and not (_IGNORED_DIRS & set(path.parts[:-1]))
        and not path.name.startswith("test_")
        and not path.name.endswith("_test.py")
        and path.name != "test.py"
    )


def _result_lines(event: TraceEvent) -> list[str]:
    """Return the visible prefix of a successful tool result."""
    lines = []
    for line in (event.tool_output if event.tool_output is not None else event.text).splitlines():
        if _TRUNCATION.match(line):
            break
        if _non_hit_line(line.strip()) or re.match(
            r"^\s*(?:exit code|return code):\s*[1-9]", line, re.I
        ):
            return []
        lines.append(line)
    return lines


def _static_candidates(episode: SearchEpisode, case: TraceCase) -> tuple[CandidateLocation, ...]:
    actions = _static_actions(episode.tool_call, case)
    if not actions:
        return ()
    action = actions[0]
    root, _ = _scope(case, episode.tool_call)
    explicit = [path for path in action.paths if is_production_source(path, case.language)]
    hits: dict[str, CandidateLocation] = {}
    for event in episode.result_events:
        lines = [line.strip() for line in _result_lines(event) if line.strip()]
        # Only a result consisting entirely of line-numbered hits can inherit
        # its path from a uniquely named file argument.
        line_only = len(action.paths) == len(explicit) == 1 and all(
            _UNQUALIFIED_LINE.fullmatch(line) for line in lines
        )
        heading: str | None = None
        for raw in lines:
            unqualified = _UNQUALIFIED_LINE.fullmatch(raw)
            if unqualified and action.kind == "search":
                file = explicit[0] if line_only else heading
                line = unqualified["line"]
            else:
                match = _SOURCE_RESULT.fullmatch(raw)
                path = match["path"] if match else ""
                file = repository_path(path, workspace_root=root, cwd=action.cwd)
                if any(char.isspace() for char in path) and file not in explicit:
                    file = None
                line = match["line"] if match else None
                if action.kind == "enumerate" and line:
                    continue
                if action.kind == "enumerate" and len(action.paths) == 1 and "/" not in path:
                    directory = action.paths[0]
                    if (
                        file
                        and directory != "."
                        and not is_production_source(directory, case.language)
                    ):
                        file = repository_path(path, workspace_root=root, cwd=directory)
                if (
                    file
                    and action.paths
                    and not any(
                        target == "." or file == target or file.startswith(f"{target}/")
                        for target in action.paths
                    )
                ):
                    file = None
                heading = file if file and is_production_source(file, case.language) else None
            if file and is_production_source(file, case.language):
                previous = hits.get(file)
                if previous is None or (previous.line is None and line is not None):
                    hits[file] = CandidateLocation(file, (), int(line) if line else None, raw)
    return tuple(hits.values())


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


def _compound_result_path(path: str, case: TraceCase, root: str, cwd: str) -> str | None:
    if not _uses_static_scope(case) and path.startswith("/workspace/"):
        path = _normalize_java_path(path)
    file = repository_path(path, workspace_root=root, cwd=cwd)
    return file if file and is_production_source(file, case.language) else None


def _compound_output_files(
    case: TraceCase, episode: SearchEpisode, output: str, grounder: FunctionGrounder
) -> set[str]:
    """Ground visible output paths and pathless hits with a unique command target."""
    root, cwd = _scope(case, episode.tool_call)
    directories: set[str] = set()
    targets: set[str] = set()
    explicit_targets = True
    for part in split_and_commands(_shell_argument(episode.tool_call)):
        if part.startswith(("cd ", "cd\t")):
            overview = parse_source_actions(f"{part} && ls", workspace_root=root, cwd=cwd)
            if overview:
                cwd = str(PurePosixPath(root, overview[0].cwd))
            else:
                explicit_targets = False
        if not is_search_command_head(part):
            continue
        directories.add(cwd)
        actions = parse_source_actions(search_command_prefix(part), workspace_root=root, cwd=cwd)
        if (
            not actions
            or actions[0].kind != "search"
            or not actions[0].paths
            or any(not is_production_source(path, case.language) for path in actions[0].paths)
        ):
            explicit_targets = False
        else:
            targets.update(actions[0].paths)

    files = set()
    pathless_hits = []
    for value in output.splitlines():
        line = value.strip()
        if _TRUNCATION.match(line):
            break
        if not line or _non_hit_line(line):
            continue
        prefix, _, content = value.lstrip().partition(":")
        if _SOURCE_MENTION.fullmatch(prefix):
            possible = {
                file
                for directory in directories
                if (file := _compound_result_path(prefix, case, root, directory))
                and grounder.file_exists(file)
            }
            if len(possible) == 1:
                files.update(possible)
        elif re.fullmatch(r"[1-9]\d{0,9}", prefix):
            pathless_hits.append((int(prefix), content))
    if explicit_targets and len(targets) == 1:
        target = next(iter(targets))
        if any(grounder.matches_lines(target, line, (content,)) for line, content in pathless_hits):
            files.add(target)
    return files


def ground_compound_candidates(
    case: TraceCase,
    episode: SearchEpisode,
    result: TraceEvent,
    locations: Sequence[CodeLocation],
    grounder: FunctionGrounder,
) -> tuple[CandidateLocation, ...]:
    """Validate extracted paths and symbols against the paired output and pinned source."""
    root, _ = _scope(case, episode.tool_call)
    output = result.tool_output or result.text
    files = _compound_output_files(case, episode, output, grounder)
    grounded = []
    for location in locations:
        path = location.file.removeprefix("./")
        file = _compound_result_path(path, case, root, root)
        if "/" not in path:
            same_name = {f for f in files if PurePosixPath(f).name == path}
            file = next(iter(same_name)) if len(same_name) == 1 else None
        if file not in files:
            continue
        assert file is not None
        functions = grounder.existing_functions(
            file,
            (
                name
                for name in location.functions
                if _symbol_mentioned(output, name.rsplit(".", 1)[-1])
            ),
        )
        classes = grounder.existing_classes(
            file,
            (
                name
                for name in location.classes
                if _symbol_mentioned(output, name.rsplit(".", 1)[-1])
            ),
        )
        grounded.append(CandidateLocation(file, functions, None, "", classes, extracted=True))
    return tuple(grounded)


def resolve_search_candidates(
    case: TraceCase,
    discovery: EpisodeDiscovery | None = None,
    *,
    overrides: Mapping[tuple[int, str | None, tuple[int, ...]], tuple[CandidateLocation, ...]]
    | None = None,
) -> EpisodeDiscovery:
    """Prepare reusable candidates once, applying even empty model overrides."""
    if discovery is None:
        discovery = find_search_episodes(case.events, case=case)
    overrides = overrides or {}
    episodes = tuple(
        replace(
            episode,
            candidates=overrides[episode.key]
            if episode.key in overrides
            else parse_episode_candidates(episode, case.repo, case=case),
        )
        for episode in discovery.episodes
    )
    return EpisodeDiscovery(episodes, discovery.skip_reasons)


def supervise_search_episodes(
    case: TraceCase,
    *,
    grounder: FunctionGrounder | None = None,
    strict_functions: bool = False,
    allowed_event_ids: frozenset[int] | None = None,
    include_final_answer: bool = True,
    deduplicate: bool = True,
    search_candidates: EpisodeDiscovery | None = None,
) -> SupervisionBatch:
    """Build gold and weak candidates from deterministic later-use evidence."""
    discovery = (
        search_candidates if search_candidates is not None else resolve_search_candidates(case)
    )
    episodes = discovery.episodes
    evidence: list[list[UsageEvidence]] = [[] for _ in episodes]

    strict = strict_functions or grounder is not None
    if grounder is not None or _uses_static_scope(case):
        _collect_grounded_evidence(
            case.events,
            episodes,
            evidence,
            grounder,
            allowed_event_ids=allowed_event_ids,
            include_final_answer=include_final_answer,
            case=case,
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
    grounder: FunctionGrounder | None,
    *,
    case: TraceCase,
    allowed_event_ids: frozenset[int] | None = None,
    include_final_answer: bool = True,
) -> None:
    """Collect file evidence and confirm only functions read before later use."""
    pending: list[PendingFunction] = []
    pending_classes: list[PendingClass] = []

    static = _uses_static_scope(case)
    if static and grounder is None:
        return
    assert grounder is not None
    invalid_ranges: set[str] = set()
    unknown_edit_target = False
    latest: dict[str, tuple[int, CandidateLocation]] = {}
    producers = sorted(
        (max(result.index for result in episode.result_events), position)
        for position, episode in enumerate(episodes)
        if episode.result_events and episode.candidates
    )
    next_producer = 0

    for event_position, event in enumerate(events):
        while next_producer < len(producers) and producers[next_producer][0] < event.index:
            _, position = producers[next_producer]
            episode = episodes[position]
            observed_at = producers[next_producer][0]
            for candidate in episode.candidates:
                latest[candidate.file] = (position, candidate)
                if candidate.extracted:
                    # Extracted declarations are pending until a later action confirms use.
                    pending.extend(
                        PendingFunction(candidate.file, name, position, observed_at, None)
                        for name in candidate.functions
                    )
                    pending_classes.extend(
                        PendingClass(candidate.file, name, position, observed_at)
                        for name in candidate.classes
                    )
            next_producer += 1
        if event.role.lower() != "assistant":
            continue
        if static:
            actions = _static_usages(events, event_position, case, grounder, allowed_event_ids)
        else:
            actions = ((event, _usage_kind(event, precise_reads=True), set(), None),)
        for event, kind, static_files, span in actions:
            if static and kind == "edited":
                invalid_ranges.update(static_files)
                unknown_edit_target |= not static_files
            if allowed_event_ids is not None and event.index not in allowed_event_ids:
                continue
            action = _event_action(event)
            if not latest or (kind is None and _event_calls(event)):
                continue
            if static and kind in {"opened", "searched", "edited"}:
                matched = tuple(latest[file][1] for file in latest if file in static_files)
            elif static:
                matched = _static_references(action, latest, case)
            else:
                matched = _match_candidate(action, [item[1] for item in latest.values()])
            class_matches = _pending_class_matches(
                action, event.index, latest, pending_classes, language=grounder.language
            )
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
            read_span = (span if static else _read_span(event)) if kind == "opened" else None
            if read_span is not None and (unknown_edit_target or read_span.file in invalid_ranges):
                read_span = None

            for candidate in matched:
                position, owned = latest[candidate.file]
                if not grounder.file_exists(owned.file):
                    continue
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
                    action,
                    owned.file,
                    position,
                    event.index,
                    pending_classes,
                    class_matches,
                    grounder,
                )
                item = UsageEvidence(owned.file, confirmed, event.index, kind, confirmed_classes)
                if item not in evidence[position]:
                    evidence[position].append(item)

                if read_span is not None and read_span.file == owned.file:
                    for function in grounder.functions_in_range(
                        owned.file, read_span.start_line, read_span.end_line
                    ):
                        candidate_function = PendingFunction(
                            owned.file, function, position, event.index, read_span
                        )
                        if candidate_function not in pending:
                            pending.append(candidate_function)
                    for class_name in grounder.classes_in_range(
                        owned.file, read_span.start_line, read_span.end_line
                    ):
                        candidate_class = PendingClass(
                            owned.file, class_name, position, event.index
                        )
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


def _static_usages(
    events: Sequence[TraceEvent],
    position: int,
    case: TraceCase,
    grounder: FunctionGrounder,
    allowed_event_ids: frozenset[int] | None,
) -> tuple[tuple[TraceEvent, str | None, set[str], ReadSpan | None], ...]:
    """Pair each parallel source action with its own selected tool result."""
    event = events[position]
    calls = _event_calls(event)
    edits = [call for call in calls if _is_edit_call(call)]
    if _action_operation(event) in _EDIT_ACTIONS and not edits:
        edits = list(calls)
    if edits:
        # Discard range evidence from a batch that may read and write concurrently.
        targets = [_edit_targets(case, call) for call in edits]
        return ((event, "edited", set.union(*targets) if all(targets) else set(), None),)
    if not calls:
        return ((event, None, set(), None),)

    results = _following_tool_results(events, position)
    by_id: dict[str, list[TraceEvent]] = defaultdict(list)
    for result in results:
        if result.tool_call_id:
            by_id[result.tool_call_id].append(result)
    call_ids = Counter(call.id for call in calls)
    usages = []
    for call in calls:
        if call.id and by_id and call_ids[call.id] == 1:
            paired = by_id.get(call.id, ())
        elif len(calls) == 1 and not by_id:
            paired = results
        else:
            continue
        if len(paired) != 1 or (
            allowed_event_ids is not None and paired[0].index not in allowed_event_ids
        ):
            continue
        scope = replace(event, text="", tool_calls=(call,), tool_input=None)
        kind, files, span = _static_usage(call, paired[0], case, grounder)
        if kind is not None:
            usages.append((scope, kind, files, span))
    return tuple(usages)


def _static_usage(
    call: ToolCall,
    result: TraceEvent,
    case: TraceCase,
    grounder: FunctionGrounder,
) -> tuple[str | None, set[str], ReadSpan | None]:
    """Evaluate evidence attributable to one already paired action and result."""
    actions = _static_actions(call, case)
    if not actions:
        return None, set(), None
    action = actions[0]
    if action.kind == "enumerate":
        return None, set(), None
    lines = _result_lines(result)
    if not any(line.strip() for line in lines):
        return None, set(), None
    if action.kind == "search":
        return "searched", set(action.paths), None
    file = action.paths[0]
    if action.lines is None:
        return "opened", {file}, None
    start, end = action.lines
    lines = lines[: end - start + 1]
    if action.numbered:
        unnumbered = []
        for index, line in enumerate(lines, start=start):
            match = re.fullmatch(r"\s*(\d{1,10})(?:\t| )(.*)", line)
            if match is None or int(match[1]) != index:
                return "opened", {file}, None
            unnumbered.append(match[2])
        lines = unnumbered
    if grounder.language == "python" and not grounder.matches_lines(file, start, tuple(lines)):
        return "opened", {file}, None
    return "opened", {file}, ReadSpan(file, start, start + len(lines) - 1)


def _is_edit_call(call: ToolCall) -> bool:
    name = call.name.lower()
    if name in _EDIT_ACTIONS:
        return True
    command = _shell_argument(call)
    if name == "str_replace_editor":
        return command in _EDIT_ACTIONS
    return name in _SHELL_TOOLS and is_shell_edit(command)


def _edit_targets(case: TraceCase, call: ToolCall) -> set[str]:
    """Use structured edit paths. Unknown edit targets invalidate range mapping."""
    data = _action_mapping(call.arguments or "") or {}
    root, cwd = _scope(case, call)
    return {
        path
        for key in _INPUT_PATH_KEYS
        if isinstance(value := data.get(key), str)
        if (path := repository_path(value, workspace_root=root, cwd=cwd))
    }


def _static_references(
    text: str, latest: Mapping[str, tuple[int, CandidateLocation]], case: TraceCase
) -> tuple[CandidateLocation, ...]:
    root = str(case.raw.get("workspace_root") or "/")
    matches = {}
    for spelling in _SOURCE_MENTION.findall(text):
        file = repository_path(spelling, workspace_root=root, cwd=str(case.raw.get("cwd") or root))
        if file in latest:
            matches[file] = latest[file][1]
        elif file and "/" not in spelling:
            possible = [
                candidate
                for path, (_, candidate) in latest.items()
                if PurePosixPath(path).name == file
            ]
            if len(possible) == 1:
                matches[possible[0].file] = possible[0]
    return tuple(matches.values())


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


def extract_trace_answer(
    case: TraceCase, *, grounder: FunctionGrounder | None = None
) -> tuple[CodeLocation, ...]:
    """Extract final locations while allowing only existing reference-gold files."""
    final = _final_answer(case.events)
    if final is None or not case.answer:
        return ()
    final_event, text = final
    if case.language.lower() == "python":
        possible = {
            item.file: (0, CandidateLocation(item.file, (), None, "")) for item in case.answer
        }
        files = {item.file for item in _static_references(text, possible, case)}
        matched = [item for item in case.answer if item.file in files]
        return _python_trace_answer(matched, text, grounder)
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


def _python_trace_answer(
    locations: Sequence[CodeLocation], text: str, grounder: FunctionGrounder | None
) -> tuple[CodeLocation, ...]:
    if grounder is None or not _FINAL_POSITIVE.search(text):
        return ()
    declared = {
        location.file: grounder.declared_names(location.file)
        for location in locations
        if grounder.file_exists(location.file)
    }
    functions_by_name: dict[str, set[str]] = defaultdict(set)
    classes_by_name: dict[str, set[str]] = defaultdict(set)
    for file, (functions, classes) in declared.items():
        for name in functions:
            functions_by_name[name].add(file)
        for name in classes:
            classes_by_name[name].add(file)
    return tuple(
        CodeLocation(
            file,
            _mentioned_python_names(
                file, functions, text, functions_by_name, grounder.existing_functions
            ),
            _mentioned_python_names(
                file, classes, text, classes_by_name, grounder.existing_classes
            ),
        )
        for file, (functions, classes) in declared.items()
    )


def _mentioned_python_names(
    file: str,
    names: tuple[str, ...],
    text: str,
    owners: Mapping[str, set[str]],
    resolve: Callable[[str, Iterable[str]], tuple[str, ...]],
) -> tuple[str, ...]:
    """Require an explicit reference and disambiguate overlapping file declarations."""
    module = PurePosixPath(file).stem
    short_owners: dict[str, set[str]] = defaultdict(set)
    for name, files in owners.items():
        short_owners[name.rsplit(".", 1)[-1]].update(files)
    confirmed = []
    for name in names:
        short = name.rsplit(".", 1)[-1]
        if _is_positive_function_mention(text, f"{module}.{name}", qualified=True) or (
            len(owners[name]) == 1
            and (
                _is_positive_function_mention(text, name, qualified=True)
                or (
                    short != name
                    and len(short_owners[short]) == 1
                    and _is_positive_function_mention(text, short, qualified=True)
                    and resolve(file, (short,)) == (name,)
                )
            )
        ):
            confirmed.append(name)
    return tuple(confirmed)


def _symbol_mentioned(text: str, name: str) -> bool:
    """Match a whole symbol without accepting a different dotted owner."""
    return bool(re.search(rf"(?<![\w$.]){re.escape(name)}(?![\w$]|\.[\w$])", text))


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


def _is_positive_function_mention(text: str, function: str, *, qualified: bool = False) -> bool:
    """Reject final-summary mentions immediately described as existing or unchanged."""
    pattern = (
        rf"(?<![\w$.]){re.escape(function)}(?![\w$]|\.[\w$])"
        if qualified
        else rf"(?<![\w$]){re.escape(function)}(?![\w$])"
    )
    matches = re.finditer(pattern, text)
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
        if grounder.language == "python":
            if len(names) != 1:
                return ()
            eligible = [
                item
                for item in eligible
                if item.span is None
                or (
                    item.span != read_span
                    and item.span.start_line
                    <= read_span.start_line
                    <= read_span.end_line
                    <= item.span.end_line
                )
            ]
    else:
        text = _event_action(event)
        if kind == "edited":
            text = "\n".join((text, *_edit_bodies(event)))
        names = {
            item.function
            for item in eligible
            if (
                (
                    grounder.language == "java"
                    and re.search(rf"(?<![\w$]){re.escape(item.function)}(?![\w$])", text)
                )
                or (
                    grounder.language == "python"
                    and (
                        _symbol_mentioned(text, item.function)
                        or (
                            (short := item.function.rsplit(".", 1)[-1]) != item.function
                            and _symbol_mentioned(text, short)
                            and grounder.existing_functions(file, (short,)) == (item.function,)
                        )
                    )
                )
            )
        }

    requested = [item.function for item in eligible if item.function in names]
    return grounder.existing_functions(file, requested)


def _pending_class_matches(
    action: str,
    event_index: int,
    latest: Mapping[str, tuple[int, CandidateLocation]],
    pending: Sequence[PendingClass],
    *,
    language: str,
) -> dict[str, tuple[str, ...]]:
    """Resolve class-name-only references when one current file owns the name."""
    eligible = [
        item
        for item in pending
        if item.read_event_index < event_index
        and item.file in latest
        and latest[item.file][0] == item.producer_position
        and (
            _symbol_mentioned(action, item.class_name)
            if language == "python"
            else re.search(rf"(?<![\w$]){re.escape(item.class_name)}(?![\w$])", action)
        )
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
        and (
            (grounder.language == "java" and _mentions_exact_file(action, file))
            or item.class_name in class_matches.get(file, ())
            or (grounder.language == "python" and _symbol_mentioned(action, item.class_name))
        )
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
    for offset in range(position + 1, len(events)):
        event = events[offset]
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
