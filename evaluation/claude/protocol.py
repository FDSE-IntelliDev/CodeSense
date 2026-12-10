"""Build a search-only prompt and validate structured answers independently of gold."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from pathlib import Path

from .models import ClaudeError, ClaudeHit, ClaudeRuntime, CommandResult

PROMPT_VERSION = "claude-search-v2"
VALID_KINDS = ("function", "method", "class", "variable", "field", "file")
_VALID_KIND_SET = frozenset(VALID_KINDS)
_REQUIRED_HIT_KEYS = frozenset({"file", "name", "kind", "line", "why"})
_ALLOWED_HIT_KEYS = _REQUIRED_HIT_KEYS | {"end_line"}


def validate_limit(limit: int) -> None:
    """The agent's element budget is always finite and at most twenty."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 20:
        raise ValueError("search limit must be an integer in 1..20")


def build_prompt(query: str, *, limit: int) -> str:
    """Do not accept gold, trace, other queries or preselected source files."""
    validate_limit(limit)
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query must be nonempty")
    return (
        "Search the source code in the current working directory for the query below. "
        "Inspect local code to establish relevance. Do not use network search or fetch, "
        "modify files, access parent directories, or consult other queries or prior sessions. "
        f"Return at most {limit} distinct code elements in descending relevance order. "
        "Return fewer when the evidence is insufficient. Each hit must use a project-relative "
        "file path, the exact declaration name, kind "
        "(function/method/class/variable/field/file), one-based start line, and a concise "
        "relevance explanation (why). For file-only hits use kind 'file' and an empty name. "
        "Do not invent scores, token usage or time.\n\n"
        f"Query:\n{query.strip()}"
    )


def build_hit_schema(*, limit: int) -> dict[str, object]:
    """Only answers are generated; timing and usage come from the CLI envelope."""
    validate_limit(limit)
    properties = {
        "file": {"type": "string", "minLength": 1},
        "name": {"type": "string"},
        "kind": {"type": "string", "enum": list(VALID_KINDS)},
        "line": {"type": "integer", "minimum": 1},
        "why": {"type": "string", "minLength": 1},
    }
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["hits"],
        "properties": {
            "hits": {
                "type": "array",
                "maxItems": limit,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": list(properties),
                    "properties": properties,
                },
            }
        },
    }


def parse_result(
    command: CommandResult, *, root: Path, limit: int
) -> tuple[tuple[ClaudeHit, ...], ClaudeRuntime]:
    """Validate structured output and return hits + runtime, dropping warnings."""
    hits, runtime, _ = parse_result_with_warnings(command, root=root, limit=limit)
    return hits, runtime


def parse_result_with_warnings(
    command: CommandResult, *, root: Path, limit: int
) -> tuple[tuple[ClaudeHit, ...], ClaudeRuntime, tuple[str, ...]]:
    """Validate structured output, recording auditable non-fatal normalizations."""
    validate_limit(limit)
    runtime = None
    try:
        payload = json.loads(command.stdout.decode("utf-8"))
        if not isinstance(payload, dict) or payload.get("type") != "result":
            raise ValueError("expected a CLI result object")
        runtime = _runtime(payload)
        if _network_used(runtime.usage) or _network_used(runtime.model_usage):
            raise ClaudeError("isolation_error", "CLI reported network search or fetch")
        if command.returncode or runtime.cli_is_error or runtime.cli_subtype != "success":
            kind = (
                "budget_exceeded"
                if runtime.cli_subtype in {"error_max_turns", "error_max_budget_usd"}
                else "command_error"
            )
            raise ClaudeError(kind, f"Claude failed ({runtime.cli_subtype})")
        if runtime.model_usage and any(name != "qwen3.7-plus" for name in runtime.model_usage):
            raise ClaudeError("model_mismatch", "CLI reported a model other than qwen3.7-plus")
        output = payload.get("structured_output")
        if not isinstance(output, dict) or set(output) != {"hits"}:
            raise ValueError("missing or invalid structured_output.hits")
        rows = output["hits"]
        if not isinstance(rows, list) or len(rows) > limit:
            raise ValueError("hits must be an array within the requested budget")
        hits, warnings = _hits(rows, root.resolve())
        return hits, runtime, warnings
    except ClaudeError as error:
        error.command, error.runtime = command, runtime
        raise
    except (ValueError, TypeError, OSError, KeyError, OverflowError, RecursionError) as error:
        raise ClaudeError("protocol_error", str(error), command=command, runtime=runtime) from error


def _runtime(payload: dict) -> ClaudeRuntime:
    """Preserve provider counters without assuming cache accounting conventions."""
    for key in ("usage", "modelUsage"):
        if payload.get(key) is not None and not isinstance(payload[key], dict):
            raise ValueError(f"{key} must be an object or absent")
    if not isinstance(payload.get("is_error"), bool):
        raise ValueError("is_error must be a boolean")
    if not isinstance(payload.get("subtype"), str) or not payload["subtype"]:
        raise ValueError("missing CLI subtype")
    for key in ("duration_ms", "duration_api_ms", "num_turns", "total_cost_usd"):
        value = payload.get(key)
        if value is not None and (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0
            or (key == "num_turns" and not isinstance(value, int))
        ):
            raise ValueError(f"{key} must be a nonnegative number or absent")
    session = payload.get("session_id")
    if session is not None and not isinstance(session, str):
        raise ValueError("session_id must be a string or absent")
    return ClaudeRuntime(
        payload.get("usage"),
        payload.get("modelUsage"),
        payload.get("duration_ms"),
        payload.get("duration_api_ms"),
        payload.get("num_turns"),
        payload.get("total_cost_usd"),
        session,
        payload["subtype"],
        payload["is_error"],
    )


def _network_used(value: object) -> bool:
    """Check nested provider counters; absent counters do not imply verified zero."""
    if not isinstance(value, Mapping):
        return False
    counters = {
        "web_search_requests",
        "web_fetch_requests",
        "webSearchRequests",
        "webFetchRequests",
    }
    return any(
        (key in counters and isinstance(item, (int, float)) and item > 0) or _network_used(item)
        for key, item in value.items()
    )


def _file_line_stats(path: Path) -> tuple[int, bool]:
    """Count lines and record trailing newline in one streaming pass."""
    line_count = 0
    ends_with_newline = False
    with path.open("rb") as stream:
        for chunk in stream:
            line_count += 1
            ends_with_newline = chunk.endswith(b"\n")
    return line_count, ends_with_newline


def _hits(rows: list, root: Path) -> tuple[tuple[ClaudeHit, ...], tuple[str, ...]]:
    """Scan each referenced file once, keep order, and audit non-fatal normalizations."""
    file_stats: dict[Path, tuple[int, bool]] = {}
    seen: set[tuple[str, str, str, int]] = set()
    hits: list[ClaudeHit] = []
    warnings: list[str] = []
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValueError("hit fields do not match the schema")
        keys = set(row)
        if not _REQUIRED_HIT_KEYS.issubset(keys) or not keys.issubset(_ALLOWED_HIT_KEYS):
            raise ValueError("hit fields do not match the schema")
        if any(not isinstance(row[key], str) for key in ("file", "name", "kind", "why")):
            raise ValueError("hit text fields must be strings")
        kind = row["kind"]
        if kind not in _VALID_KIND_SET:
            raise ValueError("invalid hit kind")
        if not row["why"].strip() or (not row["name"].strip() and kind != "file"):
            raise ValueError("hit needs a declaration name and explanation")
        path = Path(row["file"].replace("\\", "/"))
        if not row["file"] or path.is_absolute() or ".." in path.parts:
            raise ValueError("hit file must be project-relative")
        resolved = (root / path).resolve()
        if not resolved.is_relative_to(root) or not resolved.is_file():
            raise ValueError("hit points outside the project or to a missing file")
        relative = path.as_posix()
        name = row["name"]
        if kind == "file" and name:
            # Normalize mislabeled file hits (e.g. filename/config snippet in name) rather than
            # invalidating the entire query, while retaining an explicit audit warning.
            warnings.append(
                f"hit #{index} ({relative}): cleared non-empty name {name!r} on file hit"
            )
            name = ""
        line = row["line"]
        if isinstance(line, bool) or not isinstance(line, int) or line < 1:
            raise ValueError("line bounds must be positive integers")
        if resolved not in file_stats:
            file_stats[resolved] = _file_line_stats(resolved)
        line_count, ends_with_newline = file_stats[resolved]
        if line > max(line_count, 1):
            raise ValueError("line exceeds source file")
        end_line: int | None = None
        if "end_line" in row and row["end_line"] is not None:
            raw_end = row["end_line"]
            if isinstance(raw_end, bool) or not isinstance(raw_end, int) or raw_end < 1:
                raise ValueError("line bounds must be positive integers")
            if line <= raw_end <= max(line_count, 1):
                end_line = raw_end
            elif raw_end == line_count + 1 and ends_with_newline:
                # Claude's Read tool prints a numbered empty EOF line after a trailing newline.
                end_line = line_count
                warnings.append(
                    f"hit #{index} ({relative}): clamped EOF end_line {raw_end} to {line_count}"
                )
            else:
                warnings.append(
                    f"hit #{index} ({relative}): dropped invalid end_line {raw_end} "
                    f"(start line {line}, file has {line_count} lines)"
                )
        identity = (str(resolved), kind, name, line)
        if identity in seen:
            label = name or "<file>"
            warnings.append(
                f"hit #{index} ({relative}): dropped duplicate element {kind} {label}:{line}"
            )
            continue
        seen.add(identity)
        hits.append(ClaudeHit(len(hits) + 1, relative, name, kind, line, end_line, row["why"]))
    return tuple(hits), tuple(warnings)
