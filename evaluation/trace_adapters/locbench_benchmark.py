"""Convert filtered LocBench records into standard evaluation benchmark JSONL.

This stage consumes ``locbench-filtered:1`` output and produces records directly
compatible with both ``scripts/evaluation.py`` and ``scripts/evaluate_claude.py``.
It performs only deterministic text handling and optional checkout grounding.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from evaluation.trace_adapters.locbench import FILTERED_SCHEMA_VERSION, _atomic_json

if TYPE_CHECKING:
    from evaluation.function_grounding import FunctionGrounder

VALID_ISSUE_TYPES = ("clean", "raw")
BENCHMARK_SUMMARY_SCHEMA_VERSION = "locbench-benchmark-summary:1"
DEFAULT_STRATEGY = "locbench_issue"

_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_HEADING_RE = re.compile(r"^\s*(#{1,6})\s+\S")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_PLACEHOLDER_LINE_RE = re.compile(r"^\s*(?:_?\s*no response\s*_?|n/?a|none|-)\s*$", re.IGNORECASE)
_BUG_TITLE_RE = re.compile(r"^\s*(?:\[\s*bug(?:\s+report)?\s*\]|bug\s*:)", re.IGNORECASE)
_TEST_TITLE_RE = re.compile(r"\btest_[A-Za-z0-9_]+\b")
_CPROFILE_HEADER_RE = re.compile(r"\bncalls\b.*\btottime\b.*\bcumtime\b", re.IGNORECASE)
_CPROFILE_FRAME_RE = re.compile(r"\b\S+\.py:\d+\([^)]+\)")


@dataclass(frozen=True, slots=True)
class LocBenchBenchmarkConfig:
    """Immutable, explicitly injected parameters for LocBench benchmark export."""

    issue_type: str = "clean"
    exclude_cprofile: bool = True
    exclude_bug_title: bool = True
    exclude_test_title: bool = False
    exclude_instance_ids: tuple[str, ...] = ()
    include_instance_ids: tuple[str, ...] = ()
    exclude_repos: tuple[str, ...] = ()
    allowed_repos: tuple[str, ...] = ()
    max_per_repo: int = 0
    ground_with_checkout: bool = False
    projects_dir: str | None = None
    manual_project_paths: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        """Validate every injected knob strictly before any I/O happens."""
        if not isinstance(self.issue_type, str) or self.issue_type.strip() not in VALID_ISSUE_TYPES:
            raise ValueError(f"issue_type must be one of {VALID_ISSUE_TYPES}")
        object.__setattr__(self, "issue_type", self.issue_type.strip())

        for field in fields(self):
            value = getattr(self, field.name)
            if field.name in {
                "exclude_instance_ids",
                "include_instance_ids",
                "exclude_repos",
                "allowed_repos",
            }:
                if not isinstance(value, (list, tuple)) or any(
                    not isinstance(item, str) or not item.strip() for item in value
                ):
                    raise ValueError(f"{field.name} must contain nonempty strings")
                normalized = tuple(dict.fromkeys(item.strip() for item in value))
                object.__setattr__(self, field.name, normalized)
            elif field.name in {
                "exclude_cprofile",
                "exclude_bug_title",
                "exclude_test_title",
                "ground_with_checkout",
            }:
                if type(value) is not bool:
                    raise ValueError(f"{field.name} must be bool")
            elif field.name == "max_per_repo":
                if type(value) is not int or value < 0:
                    raise ValueError("max_per_repo must be a nonnegative integer")
            elif field.name == "projects_dir":
                if value is not None and (not isinstance(value, str) or not value.strip()):
                    raise ValueError("projects_dir must be a nonempty path string or None")
                if isinstance(value, str):
                    object.__setattr__(self, "projects_dir", value.strip())
            elif field.name == "manual_project_paths":
                if isinstance(value, Mapping):
                    pairs = tuple(
                        (str(repo).strip(), str(path).strip()) for repo, path in value.items()
                    )
                elif isinstance(value, (list, tuple)):
                    pairs = tuple(value)
                else:
                    raise ValueError("manual_project_paths must be a mapping or sequence of pairs")
                if any(
                    not isinstance(pair, (list, tuple))
                    or len(pair) != 2
                    or not isinstance(pair[0], str)
                    or not isinstance(pair[1], str)
                    or not pair[0].strip()
                    or not pair[1].strip()
                    for pair in pairs
                ):
                    raise ValueError("manual_project_paths entries must be nonempty (repo, path)")
                normalized_pairs = tuple((pair[0].strip(), pair[1].strip()) for pair in pairs)
                object.__setattr__(self, "manual_project_paths", normalized_pairs)

        if self.ground_with_checkout and not self.projects_dir:
            raise ValueError("projects_dir is required when ground_with_checkout is True")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_jsonl(path: Path, records: Sequence[Mapping[str, object]]) -> None:
    """Publish complete UTF-8 JSONL atomically so partial exports never leak."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            for record in records:
                stream.write(json.dumps(record, ensure_ascii=False))
                stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _split_fenced_segments(text: str) -> list[tuple[bool, str]]:
    """Split markdown into (is_code_fence, text) runs in a single linear pass."""
    segments: list[tuple[bool, str]] = []
    buffer: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    for line in text.splitlines(keepends=True):
        match = _FENCE_RE.match(line)
        if not in_fence:
            if match:
                if buffer:
                    segments.append((False, "".join(buffer)))
                    buffer = []
                in_fence = True
                marker = match.group(1)
                fence_char, fence_len = marker[0], len(marker)
                buffer.append(line)
            else:
                buffer.append(line)
        else:
            buffer.append(line)
            if match:
                marker = match.group(1)
                if marker[0] == fence_char and len(marker) >= fence_len:
                    segments.append((True, "".join(buffer)))
                    buffer = []
                    in_fence = False
                    fence_char = ""
                    fence_len = 0

    if buffer:
        segments.append((in_fence, "".join(buffer)))
    return segments


def _drop_placeholder_heading_sections(text: str) -> str:
    """Drop markdown heading blocks whose body only contains template placeholders."""
    lines = text.splitlines()
    # Precompute fenced status per line once so heading scans stay O(N).
    in_fence_line: list[bool] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in lines:
        match = _FENCE_RE.match(line)
        if not in_fence:
            if match:
                in_fence = True
                marker = match.group(1)
                fence_char, fence_len = marker[0], len(marker)
                in_fence_line.append(True)
            else:
                in_fence_line.append(False)
        else:
            in_fence_line.append(True)
            if match:
                marker = match.group(1)
                if marker[0] == fence_char and len(marker) >= fence_len:
                    in_fence = False
                    fence_char = ""
                    fence_len = 0

    output: list[str] = []
    index = 0
    total = len(lines)
    while index < total:
        if not in_fence_line[index] and _HEADING_RE.match(lines[index]):
            scan = index + 1
            non_empty: list[str] = []
            while scan < total and (in_fence_line[scan] or not _HEADING_RE.match(lines[scan])):
                if lines[scan].strip():
                    non_empty.append(lines[scan])
                scan += 1
            # Only drop sections that explicitly carry placeholder text (e.g.
            # "_No response_"), preserving valid parent headings above subheadings.
            if non_empty and all(_PLACEHOLDER_LINE_RE.match(item) for item in non_empty):
                index = scan
                continue
        output.append(lines[index])
        index += 1
    return "\n".join(output)


def clean_issue_statement(text: str) -> str:
    """Deterministically remove GitHub issue template noise without rewriting prose."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    # 1. Strip HTML comments outside fenced code blocks.
    parts = [
        segment if is_fence else _HTML_COMMENT_RE.sub("", segment)
        for is_fence, segment in _split_fenced_segments(normalized)
    ]
    without_comments = "".join(parts)
    # 2. Remove empty placeholder sections such as "### Diagnostics\n\n_No response_".
    without_placeholders = _drop_placeholder_heading_sections(without_comments)
    # 3. Collapse runs of 3+ blank lines outside code blocks while keeping code intact.
    collapsed_parts = [
        segment if is_fence else re.sub(r"\n{3,}", "\n\n", segment)
        for is_fence, segment in _split_fenced_segments(without_placeholders)
    ]
    cleaned = "".join(collapsed_parts).strip()
    return cleaned or normalized.strip()


def _has_cprofile_dump(problem: str) -> bool:
    """Detect cProfile tables that leak file paths and function names."""
    return bool(_CPROFILE_HEADER_RE.search(problem) and _CPROFILE_FRAME_RE.search(problem))


def _first_nonempty_line(text: str) -> str:
    for line in text.replace("\r\n", "\n").splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def _has_bug_title(problem: str) -> bool:
    return bool(_BUG_TITLE_RE.match(_first_nonempty_line(problem)))


def _has_test_title(problem: str) -> bool:
    return bool(_TEST_TITLE_RE.search(_first_nonempty_line(problem)))


def load_locbench_filtered(
    filtered_path: Path,
) -> tuple[list[dict[str, object]], dict[str, object]]:
    """Read and validate a ``locbench-filtered:1`` artifact from disk."""
    filtered_path = Path(filtered_path)
    raw_bytes = filtered_path.read_bytes()
    payload = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("filtered LocBench payload must be a JSON object")
    schema_version = payload.get("schema_version")
    if schema_version != FILTERED_SCHEMA_VERSION:
        raise ValueError(
            f"expected filtered schema_version {FILTERED_SCHEMA_VERSION!r}, got {schema_version!r}"
        )
    cases = payload.get("cases")
    if not isinstance(cases, list):
        raise ValueError("filtered LocBench payload must contain a cases list")
    required = ("instance_id", "repo", "base_commit", "category", "problem_statement", "derived")
    for index, case in enumerate(cases):
        if not isinstance(case, dict):
            raise ValueError(f"filtered case {index} must be a JSON object")
        missing = [key for key in required if key not in case]
        if missing:
            raise ValueError(f"filtered case {index} missing required keys: {missing}")
        derived = case["derived"]
        if not isinstance(derived, Mapping) or "prod_py_files" not in derived:
            raise ValueError(f"filtered case {index} missing derived.prod_py_files")
    metadata = {
        "filtered_path": str(filtered_path),
        "filtered_sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "filtered_schema_version": schema_version,
        "source": payload.get("source") if isinstance(payload.get("source"), Mapping) else {},
    }
    return cases, metadata


def _normalize_path(path: str) -> str:
    return path.strip().replace("\\", "/").removeprefix("./")


def _build_answer_locations(
    prod_py_files: Sequence[str],
    prod_edit_functions: Sequence[str],
    *,
    grounder: FunctionGrounder | None = None,
) -> list[dict[str, object]]:
    """Map filtered production files and qualified edit functions to answer entries."""
    ordered_files = list(dict.fromkeys(_normalize_path(file) for file in prod_py_files if file))
    file_set = set(ordered_files)
    functions_by_file: dict[str, list[str]] = {file: [] for file in ordered_files}

    for entry in prod_edit_functions:
        if ":" not in entry:
            raise ValueError(f"prod_edit_functions entry missing file prefix: {entry!r}")
        raw_file, raw_fn = entry.split(":", 1)
        file = _normalize_path(raw_file)
        fn = raw_fn.strip()
        if file not in file_set:
            raise ValueError(f"prod_edit_functions references unlisted file: {file!r}")
        if fn and fn not in functions_by_file[file]:
            functions_by_file[file].append(fn)

    locations: list[dict[str, object]] = []
    for file in ordered_files:
        fns = functions_by_file[file]
        location: dict[str, object] = {
            "file": file,
            "functions": fns,
            "classes": [],
        }
        if grounder is not None:
            file_exists = grounder.file_exists(file)
            existing = set(grounder.existing_functions(file, fns)) if file_exists and fns else set()
            location["file_exist"] = file_exists
            location["function_exist"] = {fn: fn in existing for fn in fns}
            location["class_exist"] = {}
        locations.append(location)
    return locations


def build_locbench_benchmark_records(
    cases: Sequence[Mapping[str, object]],
    config: LocBenchBenchmarkConfig,
    *,
    source_metadata: Mapping[str, object] | None = None,
    repo_resolver: Callable[[str, str | None, Path, Mapping[str, str]], Path] | None = None,
) -> dict[str, object]:
    """Apply second-stage curation and emit standard benchmark records plus audit summary."""
    stages: list[str] = []
    if config.include_instance_ids:
        stages.append("include_instance_ids")
    if config.exclude_instance_ids:
        stages.append("exclude_instance_ids")
    if config.exclude_repos:
        stages.append("exclude_repos")
    if config.allowed_repos:
        stages.append("allowed_repos")
    if config.exclude_cprofile:
        stages.append("exclude_cprofile")
    if config.exclude_bug_title:
        stages.append("exclude_bug_title")
    if config.exclude_test_title:
        stages.append("exclude_test_title")
    if config.max_per_repo:
        stages.append("max_per_repo")

    remaining = [0] * len(stages)
    drop_reasons = Counter()
    repo_counts = Counter()
    category_counts = Counter()

    include_ids = set(config.include_instance_ids)
    exclude_ids = set(config.exclude_instance_ids)
    exclude_repos = set(config.exclude_repos)
    allowed_repos = set(config.allowed_repos)

    ordered = (
        sorted(cases, key=lambda item: str(item["instance_id"])) if config.max_per_repo else cases
    )
    resolver = repo_resolver
    grounder_cls = None
    if config.ground_with_checkout:
        from evaluation.function_grounding import FunctionGrounder

        grounder_cls = FunctionGrounder
        if resolver is None:
            from evaluation.repo_cache import resolve_repo

            resolver = resolve_repo
    manual_paths = dict(config.manual_project_paths)
    grounders: dict[tuple[str, str], FunctionGrounder | None] = {}
    grounding_errors: dict[str, str] = {}
    missing_gold_files = 0
    missing_gold_functions = 0

    records: list[dict[str, object]] = []
    dropped: list[dict[str, object]] = []
    zero_overlap_count = 0
    cleaned_modified_count = 0
    total_gold_files = 0
    total_gold_functions = 0

    meta = source_metadata or {}
    source_block = meta.get("source") if isinstance(meta.get("source"), Mapping) else {}
    source_dataset = str(source_block.get("dataset") or "czlll/Loc-Bench_V1")

    for case in ordered:
        instance_id = str(case["instance_id"]).strip()
        repo = str(case["repo"]).strip()
        base_commit = str(case["base_commit"]).strip()
        category = str(case["category"]).strip()
        problem_statement = str(case["problem_statement"])
        derived = case["derived"]
        assert isinstance(derived, Mapping)

        # Evaluate each configured stage in order; None means pass.
        failures: list[str | None] = []
        if config.include_instance_ids:
            failures.append(None if instance_id in include_ids else "include_instance_ids")
        if config.exclude_instance_ids:
            failures.append("exclude_instance_ids" if instance_id in exclude_ids else None)
        if config.exclude_repos:
            failures.append("exclude_repos" if repo in exclude_repos else None)
        if config.allowed_repos:
            failures.append(None if repo in allowed_repos else "allowed_repos")
        if config.exclude_cprofile:
            failures.append("exclude_cprofile" if _has_cprofile_dump(problem_statement) else None)
        if config.exclude_bug_title:
            failures.append("exclude_bug_title" if _has_bug_title(problem_statement) else None)
        if config.exclude_test_title:
            failures.append("exclude_test_title" if _has_test_title(problem_statement) else None)
        if config.max_per_repo:
            failures.append("max_per_repo" if repo_counts[repo] >= config.max_per_repo else None)

        reason = None
        for idx, failure in enumerate(failures):
            if failure is not None:
                reason = failure
                break
            remaining[idx] += 1

        if reason is not None:
            drop_reasons[reason] += 1
            dropped.append(
                {
                    "instance_id": instance_id,
                    "repo": repo,
                    "category": category,
                    "dropped_by": reason,
                }
            )
            continue

        raw_query = problem_statement.strip()
        query = (
            clean_issue_statement(problem_statement) if config.issue_type == "clean" else raw_query
        )
        cleaned_changed = query != raw_query
        if cleaned_changed:
            cleaned_modified_count += 1

        grounder: FunctionGrounder | None = None
        if config.ground_with_checkout:
            key = (repo, base_commit)
            if key not in grounders:
                try:
                    assert config.projects_dir is not None
                    assert resolver is not None and grounder_cls is not None
                    root = resolver(
                        repo,
                        base_commit,
                        Path(config.projects_dir).expanduser(),
                        manual_paths,
                    )
                    grounders[key] = grounder_cls(root, language="python")
                except Exception as exc:  # noqa: BLE001 -- report checkout failures in audit
                    grounders[key] = None
                    grounding_errors[f"{repo}@{base_commit}"] = f"{type(exc).__name__}: {exc}"
            grounder = grounders[key]

        prod_py_files = [str(item) for item in derived.get("prod_py_files", ())]
        prod_edit_functions = [str(item) for item in derived.get("prod_edit_functions", ())]
        prod_added_functions = [str(item) for item in derived.get("prod_added_functions", ())]
        diagnostics = (
            dict(derived["diagnostics"]) if isinstance(derived.get("diagnostics"), Mapping) else {}
        )

        answer = _build_answer_locations(prod_py_files, prod_edit_functions, grounder=grounder)
        if grounder is not None:
            for loc in answer:
                if loc.get("file_exist") is False:
                    missing_gold_files += 1
                fn_exist = loc.get("function_exist")
                if isinstance(fn_exist, Mapping):
                    missing_gold_functions += sum(1 for ok in fn_exist.values() if ok is False)

        total_gold_files += len(answer)
        total_gold_functions += sum(len(loc["functions"]) for loc in answer)
        if not diagnostics.get("has_file_stem_overlap") and not diagnostics.get(
            "leaked_symbol_names"
        ):
            zero_overlap_count += 1

        repo_counts[repo] += 1
        category_counts[category] += 1

        query_id = f"locbench:{instance_id}"
        records.append(
            {
                "query_id": query_id,
                "repo": repo,
                "base_commit": base_commit,
                "instance_id": instance_id,
                "trajectory_id": query_id,
                "issue_statement": problem_statement,
                "query": query,
                "answer": answer,
                "trace_answer": [],
                "candidate_answers": [],
                "source_event_indices": [],
                "strategy": DEFAULT_STRATEGY,
                "provenance": {
                    "source_dataset": source_dataset,
                    "filtered_schema_version": meta.get(
                        "filtered_schema_version", FILTERED_SCHEMA_VERSION
                    ),
                    "filtered_sha256": meta.get("filtered_sha256"),
                    "category": category,
                    "issue_type": config.issue_type,
                    "cleaned_changed": cleaned_changed,
                    "prod_dir_count": derived.get("prod_dir_count"),
                    "prod_added_functions": prod_added_functions,
                    "diagnostics": diagnostics,
                },
            }
        )

    summary: dict[str, object] = {
        "schema_version": BENCHMARK_SUMMARY_SCHEMA_VERSION,
        "generated_at": _utc_now(),
        "issue_type": config.issue_type,
        "total_input_cases": len(cases),
        "kept_count": len(records),
        "dropped_count": len(dropped),
        "unique_repos": len(repo_counts),
        "category_counts": dict(sorted(category_counts.items())),
        "repo_counts": dict(sorted(repo_counts.items())),
        "zero_overlap_count": zero_overlap_count,
        "cleaned_modified_count": cleaned_modified_count,
        "total_gold_files": total_gold_files,
        "total_gold_functions": total_gold_functions,
        "funnel": [{"stage": "filtered_input", "remaining": len(cases)}]
        + [
            {"stage": stage, "remaining": count}
            for stage, count in zip(stages, remaining, strict=True)
        ],
        "drop_reasons": dict(sorted(drop_reasons.items())),
        "kept_instance_ids": [str(record["instance_id"]) for record in records],
    }
    if config.ground_with_checkout:
        summary["grounding"] = {
            "enabled": True,
            "missing_gold_files": missing_gold_files,
            "missing_gold_functions": missing_gold_functions,
            "checkout_errors": grounding_errors,
        }
    return {"records": records, "dropped": dropped, "summary": summary}


def build_locbench_benchmark(
    *,
    filtered_path: Path,
    output_path: Path,
    config: LocBenchBenchmarkConfig,
    summary_output_path: Path | None = None,
    repo_resolver: Callable[[str, str | None, Path, Mapping[str, str]], Path] | None = None,
) -> dict[str, object]:
    """Read filtered LocBench JSON and publish benchmark JSONL + optional summary JSON."""
    filtered_path, output_path = Path(filtered_path), Path(output_path)
    summary_path = Path(summary_output_path) if summary_output_path is not None else None
    paths = [filtered_path, output_path]
    if summary_path is not None:
        paths.append(summary_path)
    if len({path.resolve() for path in paths}) != len(paths):
        raise ValueError("filtered, output and summary paths must be distinct")

    cases, metadata = load_locbench_filtered(filtered_path)
    result = build_locbench_benchmark_records(
        cases,
        config,
        source_metadata=metadata,
        repo_resolver=repo_resolver,
    )
    _atomic_jsonl(output_path, result["records"])
    summary = dict(result["summary"])
    summary["output_path"] = str(output_path)
    summary["source"] = metadata
    summary["config"] = asdict(config)
    if summary_path is not None:
        _atomic_json(
            summary_path,
            {
                **summary,
                "dropped": result["dropped"],
            },
        )
    return summary
