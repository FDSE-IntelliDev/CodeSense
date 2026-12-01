"""Adapt successful SWE-TaskFlow single-prompt runs to the trace mining contract."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from itertools import zip_longest
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from evaluation.models import CodeLocation, ToolCall, TraceCase, TraceEvent
from evaluation.trace_search import has_early_source_search, is_production_source

__all__ = ["iter_prepared_taskflow_cases", "iter_taskflow_cases", "prepare_taskflow_traces"]

_PREPARED_FORMAT = "taskflow-trace-case-v1"

_PRO_COLUMNS = ("instance_id", "repo", "repo_language", "base_commit", "patch")
_PROMPT_COLUMNS = ("instance_id", "record_sha256", "phase_order_config")
_TRACE_COLUMNS = (
    "condition",
    "model",
    "run",
    "instance_id",
    "task_record_sha256",
    "status",
    "reward",
    "resolved",
    "exit_status",
    "submission",
    "messages",
    "trial_name",
)
_REQUIRED_REVISIONS = {"traces", "prompts", "pro_v1"}
_FULL_COMMIT = re.compile(r"[0-9a-fA-F]{40}")
_PROMPT_MARKERS = re.compile(r"\A(?:<[a-z_]+>[^\n]*</[a-z_]+>\r?\n)+\s*")
_HARNESS_FOOTER = re.compile(r"^Issue phase for this user message\.", re.MULTILINE)
_JSON_DECODER = json.JSONDecoder()


class _SkipRun(ValueError):
    """A row failed an eligibility check and can be counted independently."""


class _IssueIndex:
    def __init__(self, rows: Iterator[dict[str, Any]], name: str) -> None:
        self.name = name
        self.exact: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.folded: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            if instance_id := _text(row.get("instance_id")):
                self.exact[instance_id].append(row)
                self.folded[instance_id.casefold()].append(row)

    def unique(self, instance_id: str) -> dict[str, Any]:
        """Prefer the exact key, then accept a unique case-insensitive match."""
        matches = self.exact.get(instance_id) or self.folded.get(instance_id.casefold(), ())
        if not matches:
            raise _SkipRun(f"missing_{self.name}_instance_id")
        if len(matches) != 1:
            raise _SkipRun(f"ambiguous_{self.name}_instance_id")
        return matches[0]


def iter_taskflow_cases(
    trace_paths: Sequence[Path],
    *,
    pro_v1_path: Path,
    prompts_path: Path,
    source_revisions: Mapping[str, str],
    skip_reasons: Counter[str],
) -> Iterator[TraceCase]:
    """Join source rows and choose the first usable run per distinct Python issue."""
    if not trace_paths:
        raise ValueError("at least one TaskFlow trace shard is required")
    if any(not _text(source_revisions.get(key)) for key in _REQUIRED_REVISIONS):
        raise ValueError("TaskFlow requires trace, prompts and Pro v1 revisions")
    issues = _IssueIndex(_parquet_rows(pro_v1_path, _PRO_COLUMNS), "pro")
    prompts = _IssueIndex(_parquet_rows(prompts_path, _PROMPT_COLUMNS), "prompt")
    selected: dict[str, tuple[tuple[int, str], TraceCase]] = {}

    for path in trace_paths:
        for row in _parquet_rows(path, _TRACE_COLUMNS):
            try:
                case, rank = _prepare_run(row, issues, prompts, source_revisions)
            except _SkipRun as exc:
                skip_reasons[str(exc)] += 1
                continue
            old = selected.get(case.instance_id)
            if old is not None:
                skip_reasons["duplicate_success"] += 1
            if old is None or rank < old[0]:
                selected[case.instance_id] = rank, case

    # Round-robin by repository so even a small limit exercises more than one corpus.
    buckets: dict[str, list[TraceCase]] = defaultdict(list)
    for instance_id in sorted(selected):
        case = selected[instance_id][1]
        buckets[case.repo].append(case)
    for cases in zip_longest(*(buckets[repo] for repo in sorted(buckets))):
        yield from (case for case in cases if case is not None)


def prepare_taskflow_traces(
    trace_paths: Sequence[Path],
    *,
    pro_v1_path: Path,
    prompts_path: Path,
    source_revisions: Mapping[str, str],
    output_path: Path,
) -> dict[str, object]:
    """Publish joined cases as a standalone JSONL after preparation succeeds."""
    inputs = (*trace_paths, pro_v1_path, prompts_path)
    if output_path.resolve() in {path.resolve() for path in inputs}:
        raise ValueError("prepared output must differ from the Parquet inputs")

    skipped: Counter[str] = Counter()
    cases = iter_taskflow_cases(
        trace_paths,
        pro_v1_path=pro_v1_path,
        prompts_path=prompts_path,
        source_revisions=source_revisions,
        skip_reasons=skipped,
    )
    written = 0
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=output_path.parent, delete=False
    ) as output:
        staged = Path(output.name)
        try:
            for case in cases:
                record = {"format": _PREPARED_FORMAT, **case.to_dict()}
                output.write(json.dumps(record, ensure_ascii=False) + "\n")
                written += 1
            output.close()
            staged.replace(output_path)
        finally:
            staged.unlink(missing_ok=True)
    return {"prepared_cases": written, "input_skipped": dict(skipped)}


def iter_prepared_taskflow_cases(path: Path) -> Iterator[TraceCase]:
    """Load prejoined cases without reading the source Parquet tables."""
    with path.open(encoding="utf-8") as source:
        for line_number, line in enumerate(source, start=1):
            if not line.strip():
                continue
            try:
                yield _decode_prepared_case(json.loads(line))
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"{path}:{line_number}: {exc}") from exc


def _decode_prepared_case(record: object) -> TraceCase:
    """Restore native trace objects and enforce the baseline contract."""
    if not isinstance(record, dict) or record.get("format") != _PREPARED_FORMAT:
        raise ValueError("expected a prepared TaskFlow trace case; run prepare_taskflow_traces.py")
    for key in ("repo", "instance_id", "trajectory_id", "issue_statement"):
        if not _text(record.get(key)):
            raise ValueError(f"missing {key}")
    if record.get("language") != "python":
        raise ValueError("expected a Python trace case")
    if not _FULL_COMMIT.fullmatch(_text(record.get("base_commit"))):
        raise ValueError("base_commit must be a full Git commit hash")
    if not isinstance(record.get("raw"), dict):
        raise ValueError("missing trace metadata")

    events = tuple(
        TraceEvent(
            **{**event, "tool_calls": tuple(ToolCall(**call) for call in event["tool_calls"])}
        )
        for event in record["events"]
    )
    answer = tuple(
        CodeLocation(row["file"], tuple(row["functions"]), tuple(row["classes"]))
        for row in record["answer"]
    )
    fields = dict(record)
    del fields["format"]
    fields.update(events=events, answer=answer)
    return TraceCase(**fields)


def _parquet_rows(path: Path, columns: Sequence[str]) -> Iterator[dict[str, Any]]:
    """Project only the needed columns and release each Arrow batch after use."""
    import pyarrow.parquet as pq

    with pq.ParquetFile(path) as parquet:
        missing = set(columns).difference(parquet.schema_arrow.names)
        if missing:
            raise ValueError(f"{path.name} is missing columns: {', '.join(sorted(missing))}")
        for batch in parquet.iter_batches(columns=list(columns), batch_size=32):
            yield from batch.to_pylist()


def _prepare_run(
    row: dict[str, Any],
    issues: _IssueIndex,
    prompts: _IssueIndex,
    revisions: Mapping[str, str],
) -> tuple[TraceCase, tuple[int, str]]:
    if row["condition"] != "single_prompt" or row["model"] != "terra":
        raise _SkipRun("wrong_condition_or_model")
    if (
        row["status"] != "successful"
        or row["resolved"] is not True
        or type(row["reward"]) not in {int, float}
        or row["reward"] != 1
    ):
        raise _SkipRun("unsuccessful_run")

    trace_id = _text(row["instance_id"])
    issue = issues.unique(trace_id)
    if _text(issue["repo_language"]).lower() != "python":
        raise _SkipRun("non_python")
    base_commit = _text(issue["base_commit"])
    if not _FULL_COMMIT.fullmatch(base_commit):
        raise _SkipRun("missing_base_commit" if not base_commit else "invalid_base_commit")
    repo = _text(issue["repo"])
    if not repo:
        raise _SkipRun("missing_repo")
    prompt = prompts.unique(trace_id)
    digest = _text(row["task_record_sha256"])
    if not digest or digest != prompt["record_sha256"]:
        raise _SkipRun("prompt_hash_mismatch")
    if prompt["phase_order_config"] not in {"single-prompt", "single_prompt"}:
        raise _SkipRun("prompt_condition_mismatch")
    run, trial = row["run"], _text(row["trial_name"])
    if type(run) is not int or run < 1:
        raise _SkipRun("invalid_run")

    statement, events, origins, exit_fields = _normalize_messages(row["messages"])
    reference_patch = _text(issue["patch"])
    answer = _reference_files(reference_patch)
    instance_id = issue["instance_id"]
    case = TraceCase(
        repo=repo,
        language="python",
        instance_id=instance_id,
        trajectory_id=f"taskflow:terra:{run}:{trace_id}",
        issue_statement=statement,
        base_commit=base_commit,
        events=tuple(events),
        answer=answer,
        raw={
            "workspace_root": "/app",
            "reference_patch": reference_patch,
            "submission": row["submission"]
            if row["submission"] is not None
            else exit_fields.get("submission"),
            "exit_status": _text(row["exit_status"]) or _text(exit_fields.get("exit_status")),
            "event_message_indices": origins,
            "provenance": {
                "source": "taskflow",
                "source_revisions": dict(revisions),
                "trace_instance_id": trace_id,
                "prompt_instance_id": prompt["instance_id"],
                "task_record_sha256": digest,
                "condition": row["condition"],
                "model": row["model"],
                "run": run,
                "trial_name": trial,
                "event_message_indices": origins,
            },
        },
        gold_error=None if answer else "no_production_python_reference_file",
    )
    if not has_early_source_search(case):
        raise _SkipRun("no_early_search")
    return case, (run, trial)


def _normalize_messages(
    value: object,
) -> tuple[str, list[TraceEvent], list[int], Mapping[str, Any]]:
    """Keep visible Responses text and preserve original message positions for auditing."""
    try:
        messages = json.loads(value) if isinstance(value, str) else value
    except (ValueError, TypeError) as exc:
        raise _SkipRun("invalid_messages") from exc
    if not isinstance(messages, list):
        raise _SkipRun("invalid_messages")
    events: list[TraceEvent] = []
    origins: list[int] = []
    statement = ""
    exit_fields: Mapping[str, Any] = {}
    for position, message in enumerate(messages):
        if not isinstance(message, Mapping):
            raise _SkipRun("invalid_messages")
        content = message.get("content")
        role = message.get("role")
        if role == "user" and _text(content).startswith(
            "<prompt_kind>issue_resolution</prompt_kind>"
        ):
            if statement:
                raise _SkipRun("multiple_issue_messages")
            statement = _issue_text(_text(content))
            events.append(TraceEvent(len(events), "user", statement))
        elif message.get("type") == "function_call_output":
            extra = _extra_fields(message)
            result = extra.get("raw_output")
            if not isinstance(result, str):
                result = _text(message.get("output"))
            if type(extra.get("returncode")) is int and extra["returncode"] != 0:
                result = f"Exit code: {extra['returncode']}\n{result}"
            events.append(
                TraceEvent(
                    len(events),
                    "tool",
                    "",
                    tool_output=result,
                    tool_call_id=_text(message.get("call_id")) or None,
                )
            )
        elif role == "exit":
            exit_fields = _extra_fields(message)
            events.append(TraceEvent(len(events), "exit", _text(exit_fields.get("exit_status"))))
        elif isinstance(output := message.get("output"), list):
            events.extend(_response_events(output, len(events)))
        origins.extend([position] * (len(events) - len(origins)))
    if not statement:
        raise _SkipRun("missing_issue_message")
    return statement, events, origins, exit_fields


def _extra_fields(message: Mapping[str, Any]) -> Mapping[str, Any]:
    value = message.get("extra")
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise _SkipRun("invalid_messages")
    return value


def _response_events(output: list[Any], index: int) -> tuple[TraceEvent, ...]:
    """Preserve parallel calls in one turn and expose commentary preceding those calls."""
    before = []
    after = []
    calls = []
    final_text = []
    for item in output:
        if not isinstance(item, Mapping):
            continue
        if item.get("type") == "function_call":
            arguments = item.get("arguments")
            name = _text(item.get("name"))
            if name and isinstance(arguments, (str, Mapping)):
                calls.append(
                    ToolCall(
                        _text(item.get("call_id")) or None,
                        name,
                        arguments if isinstance(arguments, str) else json.dumps(dict(arguments)),
                    )
                )
        elif item.get("type") == "message" and item.get("role") == "assistant":
            text = _visible_text(item.get("content"))
            if text:
                if item.get("phase") == "final":
                    final_text.append(text)
                else:
                    (after if calls else before).append(text)
    text = "\n".join(before)
    if not calls and final_text:
        summary = "\n".join(final_text)
        if not summary.startswith(("diff --git ", "--- a/", "```diff", "```patch")) and (
            "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT" not in summary
        ):
            return (TraceEvent(index, "assistant", "", "finish", json.dumps({"message": summary})),)
    if calls:
        # The trace stores output items in order, so prose before the first call
        # can be shown without exposing the command or its results.
        prelude = (TraceEvent(index, "assistant", text),) if text else ()
        return (
            *prelude,
            TraceEvent(
                index + len(prelude), "assistant", "\n".join(after), tool_calls=tuple(calls)
            ),
        )
    return (TraceEvent(index, "assistant", text),) if text else ()


def _visible_text(content: object) -> str:
    if not isinstance(content, list):
        return _text(content)
    return "\n".join(
        _text(part.get("text"))
        for part in content
        if isinstance(part, Mapping)
        and part.get("type") == "output_text"
        and _text(part.get("text"))
    )


def _issue_text(content: str) -> str:
    """Extract the actual issue sections and decode the dataset's quoted strings."""
    payload = _PROMPT_MARKERS.sub("", content)
    payload = _HARNESS_FOOTER.split(payload, maxsplit=1)[0].strip()
    if not payload.startswith('"'):
        return payload
    sections = re.split(r"\n\n(## (?:Requirements|Interface))\n\n", payload)
    for index in range(0, len(sections), 2):
        field = sections[index].strip()
        try:
            decoded = _JSON_DECODER.decode(field)
        except ValueError:
            continue
        if isinstance(decoded, str):
            sections[index] = decoded.strip()
    return "\n\n".join(sections).strip()


def _reference_files(patch: str) -> tuple[CodeLocation, ...]:
    """Use the old-side production paths touched by the reference diff."""
    files: dict[str, None] = {}
    for section in re.split(r"(?m)(?=^diff --git )", patch):
        if not section.startswith("diff --git "):
            continue
        header = section.split("\n@@", 1)[0]
        old = re.search(r"^(?:--- a/|rename from )(.+)$", header, re.MULTILINE)
        if old and is_production_source(old[1], "python"):
            files.setdefault(old[1], None)
    return tuple(CodeLocation(file, ()) for file in files)


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""
