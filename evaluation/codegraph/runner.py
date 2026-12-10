"""Evaluate one native query per benchmark case with shared retrieval metrics."""

from __future__ import annotations

import hashlib
import json
import platform
import subprocess
from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from codesense.llm.usage import zero_token_usage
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

from .adapter import CodeGraphAdapter
from .index import CodeGraphIndexManager, contained_path
from .models import CodeGraphError, CommandResult, IndexInfo


class CodeGraphRunner:
    """Own one serial run; adapters never read this object's or the script's globals."""

    ROUTE = "codegraph-search"

    def __init__(
        self,
        adapter: CodeGraphAdapter,
        index_manager: CodeGraphIndexManager,
        *,
        limit: int,
        query_limit: int,
        include_test_files: bool,
        rebuild_index: bool,
        metric_cutoffs: Sequence[int] = (),
    ) -> None:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError("SEARCH_LIMIT must be a positive integer")
        if isinstance(query_limit, bool) or not isinstance(query_limit, int) or query_limit < 0:
            raise ValueError("QUERY_LIMIT must be a nonnegative integer")
        self.adapter = adapter
        self.index_manager = index_manager
        self.limit = limit
        self.query_limit = query_limit
        self.include_test_files = include_test_files
        self.rebuild_index = rebuild_index
        self.metric_cutoffs = normalise_metric_cutoffs(metric_cutoffs, limit=limit)
        self._indexes: dict[tuple[str, str], IndexInfo] = {}

    def run(self, benchmark: Path, output_dir: Path, *, report_name: str = "report.json") -> Path:
        """Persist successes, failures and cancellation, with raw command evidence."""
        outputs_root = contained_path(
            self.index_manager.data_root / "outputs", self.index_manager.data_root
        )
        output_dir = output_dir.expanduser().resolve()
        if output_dir != outputs_root:
            output_dir = contained_path(output_dir, outputs_root)
        destination = contained_path(output_dir / report_name, output_dir)
        if destination.parent != output_dir:
            raise ValueError("report_name must be a file name inside the output directory")
        raw_benchmark = benchmark.read_bytes()
        records = _records(raw_benchmark)
        if self.query_limit:
            records = records[: self.query_limit]
        ids = [record.get("query_id") for record in records]
        if any(not isinstance(value, str) or not value.strip() for value in ids):
            raise ValueError("every record needs a nonempty query_id")
        if len(ids) != len(set(ids)):
            raise ValueError("query_id must be unique within the selected benchmark")
        output_dir.mkdir(parents=True, exist_ok=True)
        cases: list[dict] = []
        state = "completed"
        self._indexes = {}
        # A missing executable/version is run-wide, but still yields inspectable cases.
        tool_error = None
        try:
            self.index_manager.check_version()
        except CodeGraphError as error:
            tool_error = error
        try:
            for number, record in enumerate(records, 1):
                case, cancelled = self._evaluate(record, output_dir, number, tool_error)
                cases.append(case)
                evaluation = case["evaluation"]
                route = evaluation["routes"].get(self.ROUTE, {})
                status = (
                    "skipped" if evaluation["skipped"] else route.get("error_kind", "completed")
                )
                print(f"[{number}/{len(records)}] {record['query_id']}: {status}")
                if cancelled:
                    state = "cancelled"
                    break
        except KeyboardInterrupt:
            state = "cancelled"
        coverage = trace_coverage(cases, [self.ROUTE], include_test_files=self.include_test_files)
        summary = summarize(cases, [self.ROUTE], trace_coverage=coverage)
        values = summary[self.ROUTE]
        values["skipped"] = sum(case["evaluation"]["skipped"] for case in cases)
        values["zero_hits"] = sum(
            "metrics" in result and not result["hits"]
            for case in cases
            for result in case["evaluation"]["routes"].values()
        )
        config = {
            "routes": [self.ROUTE],
            "search_limit": self.limit,
            "metric_cutoffs": list(self.metric_cutoffs),
            "query_limit": self.query_limit,
            "include_test_files": self.include_test_files,
            "rebuild_index": self.rebuild_index,
            "codegraph_bin": self.adapter.executable,
            "codegraph_version": self.index_manager.expected_version,
            "query_timeout": self.adapter.query_timeout,
            "index_timeout": self.adapter.index_timeout,
            "projects_dir": str(self.index_manager.projects_dir),
            "output_dir": str(output_dir),
            "latency_scope": "cli_command",
        }
        report = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "run_status": state,
            "benchmark": str(benchmark.resolve()),
            "benchmark_sha256": hashlib.sha256(raw_benchmark).hexdigest(),
            "sample_ids": ids,
            "config": config,
            "environment": _environment(),
            "summary": summary,
            "trace_coverage": coverage,
            "cases": cases,
            "indexes": [
                {**asdict(info), "root": str(info.root), "index_dir": str(info.index_dir)}
                for info in self._indexes.values()
            ],
        }
        temporary = contained_path(destination.with_suffix(".tmp"), output_dir)
        temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(destination)
        return destination

    def _evaluate(
        self,
        record: dict,
        output: Path,
        number: int,
        tool_error: CodeGraphError | None,
    ) -> tuple[dict, bool]:
        """Preparation costs never flow into a query's search_elapsed field."""
        repo = record.get("repo")
        commit = record.get("base_commit")
        query = record.get("query")
        evaluation = {
            "query": query.strip() if isinstance(query, str) else "",
            "answer": record.get("answer", []),
            # Match the existing evaluator's handling of optional gold arrays.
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
        try:
            if not all(isinstance(value, str) and value.strip() for value in (repo, commit, query)):
                raise CodeGraphError("input_error", "repo, base_commit and query are required")
            answers = evaluation["answer"]
            if not isinstance(answers, list) or any(not isinstance(item, dict) for item in answers):
                raise CodeGraphError("input_error", "answer must be an array of locations")
            usable = scoreable_locations(answers, include_test_files=self.include_test_files)
            if not usable:
                evaluation.update(skipped=True, skip_reason="no production-code gold")
                return case, False
            if tool_error:
                raise tool_error
            info = self.index_manager.prepare(
                repo.strip(), commit.strip(), rebuild=self.rebuild_index
            )
            self._indexes[(info.repo, info.base_commit)] = info
            case["base_commit"] = info.base_commit
            problems = gold_problems(record, info.root)
            if problems:
                evaluation["gold_problems"] = problems
            if primary_gold_invalid(usable, problems):
                evaluation.update(skipped=True, skip_reason="invalid gold path")
                return case, False
            phase = "search"
            result = self.adapter.search(info.root, query, self.limit)
            raw = _save_command(output, number, result.command)
            metrics, labels = score_query(
                result.hits,
                answers,
                evaluation["candidate_answers"],
                trace_answers=evaluation["trace_answer"],
                include_test_files=self.include_test_files,
                metric_cutoffs=self.metric_cutoffs,
            )
            elapsed = result.search_elapsed
            evaluation["routes"][self.ROUTE] = {
                "actual_route": self.ROUTE,
                "route_fidelity": True,
                "script": "",
                "search_elapsed": elapsed,
                "elapsed": elapsed,
                "wall_elapsed": elapsed,
                "latency_scope": "cli_command",
                "runtime": {
                    "model_requested": None,
                    "usage_available": True,
                    "search_elapsed_ms": elapsed * 1000,
                    "token_usage": zero_token_usage().to_dict(),
                },
                "raw": raw,
                "metrics": metrics,
                "retrieval_stats": retrieval_stats(result.hits, requested_limit=self.limit),
                "notes": [result.command.stderr.decode("utf-8", errors="replace")]
                if result.command.stderr
                else [],
                "hits": [
                    {**asdict(hit), "label": label}
                    for hit, label in zip(result.hits, labels, strict=True)
                ],
            }
            return case, False
        except CodeGraphError as error:
            elapsed = error.command.elapsed if phase == "search" and error.command else None
            evaluation["routes"][self.ROUTE] = {
                "error": str(error),
                "error_kind": error.kind,
                "phase": phase,
                "route_fidelity": False,
                "search_elapsed": elapsed,
                "elapsed": elapsed,
                "wall_elapsed": elapsed,
                "latency_scope": "cli_command",
                "hits": [],
                "raw": _save_command(output, number, error.command) if error.command else {},
            }
            return case, error.kind == "cancelled"


def _records(raw: bytes) -> list[dict]:
    """Load all selected identities before a command can run."""
    records = []
    for number, line in enumerate(raw.decode("utf-8").splitlines(), 1):
        if not line.strip():
            continue
        record = json.loads(line)
        if not isinstance(record, dict):
            raise ValueError(f"benchmark line {number} must be an object")
        records.append(record)
    return records


def _save_command(output: Path, number: int, command: CommandResult) -> dict[str, str]:
    """Write raw bytes only after the native command timer has stopped."""
    raw_dir = contained_path(output / "raw", output)
    raw_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{number:06d}"
    references = {}
    for label, data in (("stdout", command.stdout), ("stderr", command.stderr)):
        path = contained_path(raw_dir / f"{stem}.{label}.bin", raw_dir)
        path.write_bytes(data)
        references[label] = path.relative_to(output).as_posix()
    metadata = contained_path(raw_dir / f"{stem}.command.json", raw_dir)
    metadata.write_text(
        json.dumps(
            {"argv": command.argv, "returncode": command.returncode, "elapsed": command.elapsed},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    references["command"] = metadata.relative_to(output).as_posix()
    return references


def _environment() -> dict:
    """Capture the harness revision and dirty state without altering Git."""
    root = Path(__file__).resolve().parents[2]
    info = {"python": platform.python_version(), "platform": platform.platform()}
    try:
        info["commit"] = subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        info["dirty"] = bool(
            subprocess.check_output(
                ["git", "-C", str(root), "status", "--porcelain"],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()
        )
    except (OSError, subprocess.SubprocessError):
        info["commit"] = None
    return info
