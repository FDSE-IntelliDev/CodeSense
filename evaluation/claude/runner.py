"""Evaluate independent agent searches using the shared retrieval scoring contract."""

from __future__ import annotations

import hashlib
import io
import json
import platform
import shutil
import uuid
from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from codesense.llm.usage import normalize_anthropic_usage
from evaluation.hit_identity import PythonHitIdentityResolver
from evaluation.retrieval_metrics import (
    gold_problems,
    mapping_records,
    normalise_metric_cutoffs,
    primary_gold_invalid,
    retrieval_stats,
    score_query,
    scoreable_locations,
)
from evaluation.retrieval_report import summarize, trace_coverage

from .adapter import ClaudeAdapter
from .invocation import DISALLOWED_TOOLS
from .models import ClaudeError, ClaudeRuntime, CommandResult, SnapshotInfo
from .projects import ClaudeProjectManager, contained_path
from .protocol import PROMPT_VERSION, build_hit_schema, validate_limit


class ClaudeRunner:
    """Serialize one run, separating source preparation, agent cost and scoring."""

    ROUTE = "claude-search"

    def __init__(
        self,
        adapter: ClaudeAdapter,
        projects: ClaudeProjectManager,
        *,
        limit: int,
        query_limit: int,
        include_test_files: bool,
        metric_cutoffs: Sequence[int] = (),
    ) -> None:
        validate_limit(limit)
        if isinstance(query_limit, bool) or not isinstance(query_limit, int) or query_limit < 0:
            raise ValueError("query_limit must be a nonnegative integer")
        if not isinstance(include_test_files, bool):
            raise ValueError("include_test_files must be a boolean")
        if projects.include_test_files != include_test_files:
            raise ValueError("projects.include_test_files must match runner include_test_files")
        if projects.data_root / ".runtime" != adapter.invocation.runtime_root:
            raise ValueError("runtime must use the dedicated baseline .runtime directory")
        self.adapter, self.projects = adapter, projects
        self.limit, self.query_limit = limit, query_limit
        self.include_test_files = include_test_files
        self.metric_cutoffs = normalise_metric_cutoffs(metric_cutoffs, limit=limit)
        self._snapshots: dict[tuple[str, str], SnapshotInfo] = {}

    def run(self, benchmark: Path, output: Path) -> Path:
        """Publish raw evidence first, then atomically publish the report referencing it."""
        output = contained_path(output, self.projects.data_root / "outputs")
        if output.suffix != ".json":
            raise ValueError("output must be a JSON report")
        raw_input = benchmark.read_bytes()
        records = _records(raw_input)
        records = records[: self.query_limit] if self.query_limit else records
        ids = [row.get("query_id") for row in records]
        if any(not isinstance(value, str) or not value.strip() for value in ids) or len(ids) != len(
            set(ids)
        ):
            raise ValueError("selected query_id values must be nonempty and unique")
        output.parent.mkdir(parents=True, exist_ok=True)
        generation = uuid.uuid4().hex
        raw_base = contained_path(output.parent / "raw" / output.stem, output.parent)
        raw_base.mkdir(parents=True, exist_ok=True)
        raw = contained_path(raw_base / generation, raw_base)
        raw.mkdir()
        previous = _previous_generation(output, raw_base)
        self.projects.reset_run_cache()
        self._snapshots = {}
        self._resolvers = {}
        cases: list[dict] = []
        state = "completed"
        tool_error = None
        try:
            self.adapter.check_version()
        except ClaudeError as error:
            tool_error = error
        try:
            for number, record in enumerate(records, 1):
                case, cancelled = self._evaluate(record, raw, output.parent, number, tool_error)
                cases.append(case)
                result = case["evaluation"]["routes"].get(self.ROUTE, {})
                status = (
                    "skipped"
                    if case["evaluation"]["skipped"]
                    else result.get("error_kind", "completed")
                )
                print(f"[{number}/{len(records)}] {record['query_id']}: {status}")
                if cancelled:
                    state = "cancelled"
                    break
        except KeyboardInterrupt:
            state = "cancelled"
        coverage = trace_coverage(cases, [self.ROUTE], include_test_files=self.include_test_files)
        summary = summarize(cases, [self.ROUTE], trace_coverage=coverage)
        summary[self.ROUTE].update(
            skipped=sum(case["evaluation"]["skipped"] for case in cases),
            zero_hits=sum(
                "metrics" in result and not result["hits"]
                for case in cases
                for result in case["evaluation"]["routes"].values()
            ),
        )
        report = {
            "baseline": self.ROUTE,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "run_status": state,
            "benchmark": str(benchmark.resolve()),
            "benchmark_sha256": hashlib.sha256(raw_input).hexdigest(),
            "sample_ids": ids,
            "requested_sample_ids": ids,
            "processed_sample_ids": [case["query_id"] for case in cases],
            "raw_generation": str(raw.relative_to(output.parent)),
            "config": self._config(output),
            "environment": {"python": platform.python_version(), "platform": platform.platform()},
            "cases": cases,
            "summary": summary,
            "trace_coverage": coverage,
            "snapshots": [
                {**asdict(info), "root": str(info.root)} for info in self._snapshots.values()
            ],
        }
        temporary = contained_path(
            output.with_name(f".{output.name}.{generation}.tmp"), output.parent
        )
        temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(output)
        # Remove only a prior generation explicitly owned by this exact report.
        if previous and previous != raw:
            shutil.rmtree(previous, ignore_errors=True)
        return output

    def _config(self, output: Path) -> dict:
        """Never serialize the key or the child process environment."""
        invocation = self.adapter.invocation
        schema = json.dumps(build_hit_schema(limit=self.limit), sort_keys=True).encode()
        return {
            "routes": [self.ROUTE],
            "model": invocation.model,
            "base_url": invocation.base_url,
            "claude_bin": invocation.executable,
            "claude_version": self.adapter.expected_version,
            "search_limit": self.limit,
            "metric_cutoffs": list(self.metric_cutoffs),
            "query_limit": self.query_limit,
            "include_test_files": self.include_test_files,
            "source_scope_policy": self.projects.source_scope_policy,
            "query_timeout": self.adapter.query_timeout,
            "prepare_timeout": self.projects.prepare_timeout,
            "lock_timeout": self.projects.lock_timeout,
            "max_turns": invocation.max_turns,
            "projects_dir": str(self.projects.projects_dir),
            "output": str(output),
            "disallowed_tools": DISALLOWED_TOOLS,
            "restricted": True,
            "auto_memory_enabled": False,
            "session_persistence": invocation.save_agent_trace,
            "save_agent_trace": invocation.save_agent_trace,
            "tool_manifest": None,
            "toolset_verified": False,
            "prompt_version": PROMPT_VERSION,
            "schema_sha256": hashlib.sha256(schema).hexdigest(),
            "latency_scope": "agent_cli_command",
        }

    def _evaluate(
        self, record: dict, raw: Path, output_dir: Path, number: int, tool_error: ClaudeError | None
    ) -> tuple[dict, bool]:
        """Only successfully validated hits are sent to public scoring functions."""
        query = record.get("query")
        evaluation = {
            "query": query.strip() if isinstance(query, str) else "",
            "answer": record.get("answer", []),
            "trace_answer": list(mapping_records(record.get("trace_answer"))),
            "candidate_answers": list(mapping_records(record.get("candidate_answers"))),
            "source_event_indices": record.get("source_event_indices", []),
            "skipped": False,
            "routes": {},
        }
        case = {
            key: record.get(key)
            for key in ("query_id", "repo", "base_commit", "instance_id", "trajectory_id")
        }
        case["evaluation"] = evaluation
        phase = "prepare"
        info = None
        result = None
        try:
            if any(
                not isinstance(record.get(key), str) or not record[key].strip()
                for key in ("repo", "base_commit", "query")
            ):
                raise ClaudeError("input_error", "repo, base_commit and query are required")
            answers = evaluation["answer"]
            if not isinstance(answers, list) or any(not isinstance(item, dict) for item in answers):
                raise ClaudeError("input_error", "answer must be an array of locations")
            usable = scoreable_locations(answers, include_test_files=self.include_test_files)
            if not usable:
                evaluation.update(skipped=True, skip_reason="no production-code gold")
                return case, False
            if tool_error:
                raise tool_error
            info = self.projects.prepare(record["repo"].strip(), record["base_commit"].strip())
            self._snapshots.setdefault((info.repo, info.base_commit), info)
            case["base_commit"] = info.base_commit
            problems = gold_problems(record, info.root)
            if problems:
                evaluation["gold_problems"] = problems
            if primary_gold_invalid(usable, problems):
                evaluation.update(skipped=True, skip_reason="invalid gold path")
                return case, False
            phase = "search"
            result = self.adapter.search(info.root, evaluation["query"], self.limit)
            # Project preparation already checked the read-only snapshot inventory.
            key = (info.repo, info.base_commit)
            if key not in self._resolvers:
                self._resolvers[key] = PythonHitIdentityResolver(
                    info.root, expected_commit=info.base_commit, source_mode="verified_snapshot"
                )
            resolved = self._resolvers[key].resolve_hits([asdict(h) for h in result.hits])
            metrics, labels = score_query(
                resolved.hits,
                answers,
                evaluation["candidate_answers"],
                trace_answers=evaluation["trace_answer"],
                include_test_files=self.include_test_files,
                metric_cutoffs=self.metric_cutoffs,
            )
            elapsed = result.search_elapsed
            raw_files, trace = _save_command(raw, output_dir, number, result.command)
            notes = (
                [result.command.stderr.decode("utf-8", errors="replace")]
                if result.command.stderr
                else []
            )
            notes.extend(result.protocol_warnings)
            evaluation["routes"][self.ROUTE] = {
                "actual_route": self.ROUTE,
                "route_fidelity": True,
                "script": "",
                "search_elapsed": elapsed,
                "elapsed": elapsed,
                "wall_elapsed": elapsed,
                "latency_scope": "agent_cli_command",
                "raw": raw_files,
                "agent_trace": trace,
                "runtime": _runtime(
                    result.runtime,
                    elapsed,
                    self.adapter.invocation.model,
                    info.prepare_elapsed + result.runtime_prepare_elapsed,
                    command=result.command,
                ),
                "prompt_version": result.prompt_version,
                "prompt_sha256": result.prompt_sha256,
                "metrics": metrics,
                "identity_resolution_stats": resolved.stats,
                "retrieval_stats": retrieval_stats(resolved.hits, requested_limit=self.limit),
                "hits": [
                    {**hit, "label": label}
                    for hit, label in zip(resolved.hits, labels, strict=True)
                ],
                "protocol_warnings": list(result.protocol_warnings),
                "notes": notes,
            }
            return case, False
        except (OSError, ValueError) as error:
            failure = ClaudeError(
                "input_error" if phase == "prepare" else "protocol_error",
                f"{phase} failed: {type(error).__name__}",
                command=result.command if result is not None else None,
                runtime=result.runtime if result is not None else None,
            )
        except ClaudeError as error:
            failure = error
        except KeyboardInterrupt:
            failure = ClaudeError(
                "cancelled",
                f"{phase} cancelled",
                command=result.command if result is not None else None,
                runtime=result.runtime if result is not None else None,
            )
        elapsed = failure.command.elapsed if phase == "search" and failure.command else None
        try:
            raw_files, trace = (
                _save_command(raw, output_dir, number, failure.command)
                if failure.command
                else ({}, _trace_metadata(None, {}))
            )
        except (OSError, ValueError) as error:
            # A persistent artifact failure must not discard the in-memory bill.
            raw_files, trace = {}, _trace_metadata(failure.command, {})
            trace.update(
                status="unavailable", error=f"cannot archive command: {type(error).__name__}"
            )
        evaluation["routes"][self.ROUTE] = {
            "error": str(failure),
            "error_kind": failure.kind,
            "phase": phase,
            "route_fidelity": False,
            "search_elapsed": elapsed,
            "elapsed": elapsed,
            "wall_elapsed": elapsed,
            "latency_scope": "agent_cli_command",
            "hits": [],
            "raw": raw_files,
            "agent_trace": trace,
            "runtime": _runtime(
                failure.runtime,
                elapsed,
                self.adapter.invocation.model,
                info.prepare_elapsed if info else None,
                command=failure.command,
            ),
        }
        return case, failure.kind == "cancelled"


def _runtime(
    value: ClaudeRuntime | None,
    elapsed: float | None,
    model: str,
    prepare: float | None,
    *,
    command: CommandResult | None = None,
) -> dict:
    """Runtime telemetry is independent of the model-generated structured answer."""
    result = (
        asdict(value)
        if value
        else {
            "usage": None,
            "model_usage": None,
            "duration_ms": None,
            "duration_api_ms": None,
            "num_turns": None,
            "cli_cost_usd_estimate": None,
            "session_id": None,
            "cli_subtype": None,
            "cli_is_error": None,
        }
    )
    result.update(
        model_requested=model,
        model_verified=bool(value and value.model_usage),
        search_elapsed_ms=elapsed * 1000 if elapsed is not None else None,
        prepare_elapsed_ms=prepare * 1000 if prepare is not None else None,
    )
    calls = _count_session_api_calls(command)
    if calls is None and value is not None:
        calls = value.num_turns
    token_usage = (
        normalize_anthropic_usage(value.usage if value else None, calls=calls)
        if value is not None or calls is not None
        else None
    )
    # Raw envelope presence alone does not prove that its required buckets exist.
    result["usage_available"] = bool(token_usage and token_usage.usage_available)
    result["token_usage"] = token_usage.to_dict() if token_usage is not None else None
    return result


def _count_session_api_calls(command: CommandResult | None) -> int | None:
    """Count unique API message IDs once; partial/malformed traces are unknown."""
    if not command or not command.agent_trace or command.agent_trace.transcript is None:
        return None
    found = set()
    try:
        for line in io.BytesIO(command.agent_trace.transcript):
            if not line.strip():
                continue
            row = json.loads(line)
            message = row.get("message") if isinstance(row, dict) else None
            if isinstance(message, dict) and isinstance(message.get("usage"), dict):
                identity = message.get("id")
                if not isinstance(identity, str) or not identity:
                    return None
                found.add(identity)
    except (ValueError, UnicodeError, TypeError):
        return None
    return len(found) if found else None


def _trace_metadata(command: CommandResult | None, references: dict) -> dict:
    """Distinguish disabled/missing traces from queries that never started a session."""
    trace = command.agent_trace if command else None
    return {
        "status": trace.status if trace else "not_started",
        "session_id": trace.session_id if trace else None,
        "path": references.get("session"),
        "error": trace.error if trace else None,
    }


def _save_command(
    raw: Path, output_dir: Path, number: int, command: CommandResult
) -> tuple[dict, dict]:
    """Write captured bytes after command timing, without any environment or credentials."""
    references = {}
    for label, content in (("stdout", command.stdout), ("stderr", command.stderr)):
        path = raw / f"{number:06d}.{label}.bin"
        path.write_bytes(content)
        references[label] = path.relative_to(output_dir).as_posix()
    trace = _trace_metadata(command, references)
    if command.agent_trace and command.agent_trace.transcript is not None:
        path = raw / f"{number:06d}.session.jsonl"
        try:
            path.write_bytes(command.agent_trace.transcript)
        except OSError as error:
            # Optional transcript IO must not replace valid hits or hide the original CLI error.
            trace.update(status="unavailable", error=f"cannot archive session: {error}")
        else:
            references["session"] = path.relative_to(output_dir).as_posix()
            trace["path"] = references["session"]
    path = raw / f"{number:06d}.command.json"
    path.write_text(
        json.dumps(
            {
                "argv": command.argv,
                "returncode": command.returncode,
                "elapsed": command.elapsed,
                "agent_trace": trace,
            }
        ),
        encoding="utf-8",
    )
    references["command"] = path.relative_to(output_dir).as_posix()
    return references, trace


def _records(raw: bytes) -> list[dict]:
    """Read complete sample identities before preparing any project."""
    records = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()]
    if any(not isinstance(row, dict) for row in records):
        raise ValueError("benchmark must contain JSON objects")
    return records


def _previous_generation(output: Path, raw_base: Path) -> Path | None:
    """Only garbage-collect a prior generation certified by our own report format."""
    if not output.is_file():
        return None
    try:
        previous = json.loads(output.read_text())
        if previous.get("baseline") != "claude-search":
            return None
        path = contained_path(output.parent / previous["raw_generation"], raw_base)
        if path.parent != raw_base or len(path.name) != 32:
            return None
        int(path.name, 16)
        return path
    except (ValueError, OSError, KeyError, TypeError, AttributeError):
        return None
