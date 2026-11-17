"""Build a search-only prompt and validate structured answers independently of gold."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from pathlib import Path

from .models import ClaudeError, ClaudeHit, ClaudeRuntime, CommandResult

PROMPT_VERSION = "claude-search-v1"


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
        "file path, the exact declaration name, kind (function/method/class/file), inclusive "
        "one-based line/end_line, and a concise relevance explanation (why). "
        "For file-only hits use an empty name. Do not invent scores, token usage or time.\n\n"
        f"Query:\n{query.strip()}"
    )


def build_hit_schema(*, limit: int) -> dict[str, object]:
    """Only answers are generated; timing and usage come from the CLI envelope."""
    validate_limit(limit)
    properties = {
        "file": {"type": "string", "minLength": 1},
        "name": {"type": "string"},
        "kind": {"type": "string", "enum": ["function", "method", "class", "file"]},
        "line": {"type": "integer", "minimum": 1},
        "end_line": {"type": "integer", "minimum": 1},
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
    """An invalid row invalidates the query; never silently repair or drop rows."""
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
        hits = _hits(rows, root.resolve())
        return hits, runtime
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


def _hits(rows: list, root: Path) -> tuple[ClaudeHit, ...]:
    """Scan each referenced file once and retain the original element order."""
    required = {"file", "name", "kind", "line", "end_line", "why"}
    counts: dict[Path, int] = {}
    seen: set[tuple] = set()
    hits = []
    for rank, row in enumerate(rows, 1):
        if not isinstance(row, dict) or set(row) != required:
            raise ValueError("hit fields do not match the schema")
        if any(not isinstance(row[key], str) for key in ("file", "name", "kind", "why")):
            raise ValueError("hit text fields must be strings")
        kind = row["kind"]
        if kind not in {"function", "method", "class", "file"}:
            raise ValueError("invalid hit kind")
        if not row["why"].strip() or (not row["name"].strip() and kind != "file"):
            raise ValueError("hit needs a declaration name and explanation")
        if kind == "file" and row["name"]:
            raise ValueError("file hits must have an empty name")
        path = Path(row["file"].replace("\\", "/"))
        if not row["file"] or path.is_absolute() or ".." in path.parts:
            raise ValueError("hit file must be project-relative")
        resolved = (root / path).resolve()
        if not resolved.is_relative_to(root) or not resolved.is_file():
            raise ValueError("hit points outside the project or to a missing file")
        for key in ("line", "end_line"):
            if isinstance(row[key], bool) or not isinstance(row[key], int) or row[key] < 1:
                raise ValueError("line bounds must be positive integers")
        if resolved not in counts:
            with resolved.open("rb") as stream:
                counts[resolved] = sum(1 for _ in stream)
        if not row["line"] <= row["end_line"] <= counts[resolved]:
            raise ValueError("line bounds exceed source file")
        relative = path.as_posix()
        identity = (str(resolved), kind, row["name"], row["line"], row["end_line"])
        if identity in seen:
            raise ValueError("duplicate code element")
        seen.add(identity)
        hits.append(
            ClaudeHit(rank, relative, row["name"], kind, row["line"], row["end_line"], row["why"])
        )
    return tuple(hits)
