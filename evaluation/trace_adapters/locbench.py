"""Download, preserve and deterministically filter raw LocBench records.

This preparation stage does not rewrite issues or construct retrieval answers.
All model, checkout and evaluation work belongs to later stages.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen

from codesense.lang.paths import accepts_python_path

RAW_SCHEMA_VERSION = "locbench-raw:1"
FILTERED_SCHEMA_VERSION = "locbench-filtered:1"
REJECTED_SCHEMA_VERSION = "locbench-rejected:1"
DEFAULT_DATASET = "czlll/Loc-Bench_V1"
DEFAULT_SPLIT = "test"
DEFAULT_ENDPOINT = "https://datasets-server.huggingface.co/rows"


@dataclass(frozen=True, slots=True)
class LocBenchFilterConfig:
    """Immutable, explicitly injected thresholds for the preparation funnel."""

    categories: tuple[str, ...] = ("Feature Request", "Performance Issue")
    min_prod_files: int = 2
    min_edit_functions: int = 2
    min_prod_dirs: int = 1
    exclude_traceback: bool = True
    exclude_pr_summary: bool = True
    min_problem_chars: int = 150
    max_problem_chars: int = 2500
    exclude_pasted_target_def: bool = True
    allowed_repos: tuple[str, ...] = ()
    max_per_repo: int = 0

    def __post_init__(self) -> None:
        """Reject ambiguous coercions, including bool values used as counts."""
        for field in fields(self):
            value = getattr(self, field.name)
            if field.name in {"categories", "allowed_repos"}:
                if not isinstance(value, (list, tuple)) or any(
                    not isinstance(item, str) or not item.strip() for item in value
                ):
                    raise ValueError(f"{field.name} must contain nonempty strings")
                normalized = tuple(dict.fromkeys(item.strip() for item in value))
                if field.name == "categories" and not normalized:
                    raise ValueError("categories must not be empty")
                object.__setattr__(self, field.name, normalized)
            elif field.name.startswith("exclude_"):
                if type(value) is not bool:
                    raise ValueError(f"{field.name} must be bool")
            elif type(value) is not int or value < 0:
                raise ValueError(f"{field.name} must be a nonnegative integer")
        if self.min_problem_chars > self.max_problem_chars:
            raise ValueError("min_problem_chars must not exceed max_problem_chars")


def _utc_now() -> str:
    """Use an explicit timezone for reproducible provenance timestamps."""
    return datetime.now(timezone.utc).isoformat()


def _atomic_json(path: Path, payload: object) -> None:
    """Publish only complete UTF-8 JSON, preserving old data on write failure."""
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
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _request_page(url: str, *, timeout: float, max_retries: int, opener) -> dict:
    """Retry transient transport failures a bounded number of times."""
    for attempt in range(max_retries + 1):
        try:
            with opener(url, timeout=timeout) as response:
                page = json.load(response)
            if not isinstance(page, dict):
                raise ValueError("LocBench page must be a JSON object")
            return page
        except (URLError, TimeoutError, OSError) as error:
            # Permanent HTTP errors cannot be repaired by retrying this request.
            permanent = isinstance(error, HTTPError) and error.code not in {
                408,
                429,
                500,
                502,
                503,
                504,
            }
            if permanent or attempt == max_retries:
                raise
    raise AssertionError("unreachable retry state")


def download_locbench_raw(
    raw_path: Path,
    *,
    dataset: str = DEFAULT_DATASET,
    config_name: str = "default",
    split: str = DEFAULT_SPLIT,
    endpoint: str = DEFAULT_ENDPOINT,
    page_size: int = 100,
    timeout: float = 30.0,
    max_retries: int = 3,
    overwrite: bool = False,
    opener=None,
) -> Path:
    """Reuse a local raw file or download every page before atomic publication."""
    raw_path = Path(raw_path)
    if raw_path.is_file() and not overwrite:
        return raw_path
    if type(page_size) is not int or page_size <= 0:
        raise ValueError("page_size must be a positive integer")
    if type(max_retries) is not int or max_retries < 0:
        raise ValueError("max_retries must be a nonnegative integer")
    if type(timeout) not in (float, int) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be finite and positive")
    opener = urlopen if opener is None else opener
    rows = []
    total = None
    while True:
        params = urlencode(
            {
                "dataset": dataset,
                "config": config_name,
                "split": split,
                "offset": len(rows),
                "length": page_size,
            }
        )
        separator = "&" if "?" in endpoint else "?"
        page = _request_page(
            f"{endpoint}{separator}{params}",
            timeout=timeout,
            max_retries=max_retries,
            opener=opener,
        )
        page_rows = page.get("rows")
        if not isinstance(page_rows, list):
            raise ValueError("LocBench page is missing a rows list")
        advertised = page.get("num_rows_total")
        if advertised is not None:
            if type(advertised) is not int or advertised < 0:
                raise ValueError("invalid num_rows_total")
            if total is not None and total != advertised:
                raise ValueError("num_rows_total changed during download")
            total = advertised
        for index, item in enumerate(page_rows):
            if not isinstance(item, dict) or not isinstance(item.get("row"), dict):
                raise ValueError(f"invalid page row at index {index}")
            if "row_idx" in item and (
                type(item["row_idx"]) is not int or item["row_idx"] != len(rows)
            ):
                raise ValueError(f"unexpected row_idx at offset {len(rows)}: {item['row_idx']!r}")
            if item.get("truncated_cells"):
                raise ValueError(f"truncated source cells at offset {len(rows)}")
            # Validate before publication, especially when replacing a usable cache.
            rows.append(_validate_record(item["row"], f"record {len(rows)}"))
        if total is not None and len(rows) > total:
            raise ValueError("download exceeds num_rows_total")
        if not page_rows or total is not None and len(rows) == total:
            if total is not None and len(rows) != total:
                raise ValueError("incomplete LocBench pagination")
            break
    _atomic_json(
        raw_path,
        {
            "schema_version": RAW_SCHEMA_VERSION,
            "downloaded_at": _utc_now(),
            "source": {
                "dataset": dataset,
                "config": config_name,
                "split": split,
                "endpoint": endpoint,
                "num_rows": len(rows),
            },
            "rows": rows,
        },
    )
    return raw_path


def _validate_record(record: object, location: str) -> dict[str, object]:
    """Validate only required fields and retain every upstream extension."""
    if not isinstance(record, dict):
        raise ValueError(f"{location}: record must be an object")
    for name in ("instance_id", "repo", "base_commit", "patch", "problem_statement", "category"):
        if not isinstance(record.get(name), str):
            raise ValueError(f"{location}: {name} must be a string")
    functions = record.get("edit_functions")
    if not isinstance(functions, list) or any(not isinstance(item, str) for item in functions):
        raise ValueError(f"{location}: edit_functions must be a list of strings")
    return record


def load_locbench_raw(raw_path: Path) -> tuple[list[dict[str, object]], dict[str, object]]:
    """Load wrapped JSON, a record array or JSONL and hash the original bytes."""
    content = Path(raw_path).read_bytes()
    text = content.decode("utf-8-sig")
    source = {}
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        rows = []
        # JSONL separates records with LF; Unicode separators can be string data.
        for line_number, line in enumerate(text.split("\n"), start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as error:
                raise ValueError(f"line {line_number}: invalid JSON") from error
            rows.append(_validate_record(record, f"line {line_number}"))
    else:
        # One-record JSONL is also valid whole-file JSON; recognize it explicitly.
        if isinstance(payload, dict) and "instance_id" in payload:
            payload = [payload]
        if isinstance(payload, dict):
            metadata = payload.get("source", {})
            if not isinstance(metadata, Mapping):
                raise ValueError("source must be an object")
            source = dict(metadata)
            payload = payload.get("rows", payload.get("cases"))
        if not isinstance(payload, list):
            raise ValueError("raw input must contain a rows/cases array or JSONL records")
        rows = [_validate_record(record, f"record {index}") for index, record in enumerate(payload)]
    source["raw_sha256"] = hashlib.sha256(content).hexdigest()
    return rows, source


def _normalize_path(value: str) -> str:
    """Canonicalize repository-relative separators without resolving on disk."""
    value = value.strip().replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    return PurePosixPath(value).as_posix() if value else ""


def extract_patch_files(patch: str) -> list[str]:
    """Read destination paths once, excluding deleted files and duplicates."""
    paths = {}
    for line in patch.splitlines():
        if not line.startswith("+++ "):
            continue
        value = line[4:].split("\t", 1)[0]
        if value.startswith('"'):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                continue
        if value.startswith("b/"):
            path = _normalize_path(value[2:])
            if path:
                paths[path] = None
    return list(paths)


def is_prod_python_path(path: str) -> bool:
    """Reuse source classification, adding LocBench's auxiliary-file exclusions."""
    normalized = _normalize_path(path)
    relative = PurePosixPath(normalized)
    auxiliary = {
        "docs",
        "doc",
        "examples",
        "example",
        "benchmarks",
        "benchmark",
        "asv_bench",
        ".github",
        "testing",
    }
    return (
        not relative.is_absolute()
        and ".." not in relative.parts
        and not re.match(r"^[A-Za-z]:/", normalized)
        and accepts_python_path(normalized)
        and not auxiliary.intersection(relative.parts[:-1])
        and relative.name != "setup.py"
    )


def extract_prod_functions(raw_functions: Sequence[object], prod_files: set[str]) -> list[str]:
    """Keep distinct path-qualified symbols belonging to changed production files."""
    functions = {}
    for item in raw_functions:
        if not isinstance(item, str):
            continue
        path, separator, symbol = item.partition(":")
        path, symbol = _normalize_path(path), symbol.strip()
        if separator and path in prod_files and symbol:
            functions[f"{path}:{symbol}"] = None
    return list(functions)


def _fenced_code(text: str) -> tuple[bool, str]:
    """Collect Markdown fenced code in one pass, including unclosed fences."""
    marker = ""
    width = 0
    found = False
    code = []
    for line in text.splitlines():
        fence = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if not marker:
            if fence:
                found = True
                marker, width = fence[1][0], len(fence[1])
        elif fence and fence[1][0] == marker and len(fence[1]) >= width and not fence[2].strip():
            marker = ""
        else:
            code.append(line)
    return found, "\n".join(code)


def _derive(row: dict[str, object]) -> tuple[dict, set[str], set[str]]:
    """Compute patch facts once; share them between hard rules and diagnostics."""
    patch_files = extract_patch_files(row["patch"])
    prod_files = [path for path in patch_files if is_prod_python_path(path)]
    prod_set = set(prod_files)
    functions = extract_prod_functions(row["edit_functions"], prod_set)
    added = row.get("added_functions", [])
    added = extract_prod_functions(added, prod_set) if isinstance(added, (list, tuple)) else []
    problem = row["problem_statement"].strip()
    has_fence, code = _fenced_code(problem)
    names = {name.rsplit(":", 1)[-1].rsplit(".", 1)[-1] for name in functions}
    definitions = set(re.findall(r"\bdef\s+([A-Za-z_]\w*)\b", code))
    generic_stems = {"init", "__init__", "main", "base", "utils", "core", "api", "views", "models"}
    stems = {PurePosixPath(path).stem.lower() for path in prod_files}
    lowered = problem.lower()
    generic_names = {
        "__init__",
        "__str__",
        "__repr__",
        "__iter__",
        "setup",
        "update",
        "parse",
        "render",
        "validate",
        "handle",
    }
    # A single token scan avoids re-scanning long issues once for every symbol.
    words = set(re.findall(r"\b\w+\b", problem))
    diagnostics = {
        "problem_char_count": len(problem),
        "has_code_fence": has_fence,
        "has_file_stem_overlap": any(
            len(stem) >= 4 and stem not in generic_stems and stem in lowered for stem in stems
        ),
        "leaked_symbol_names": sorted(
            name for name in names & words if len(name) >= 5 and name not in generic_names
        ),
    }
    derived = {
        "prod_py_files": prod_files,
        "non_prod_patch_files": [path for path in patch_files if path not in prod_set],
        "prod_dir_count": len({str(PurePosixPath(path).parent) for path in prod_files}),
        "prod_edit_functions": functions,
        "prod_added_functions": added,
        "diagnostics": diagnostics,
    }
    return derived, names, definitions


def _is_pr_summary(problem: str) -> bool:
    """Recognize explicit PR markers rather than ordinary words starting with PR."""
    first_line = problem.split("\n", 1)[0]
    return bool(
        re.search(r"^(?:\[(?:MRG|WIP|PR)\]|(?:MRG|WIP|PR)\b)", first_line, re.I)
        or re.search(
            r"####\s*What does this implement/fix\?|####\s*Reference Issue|"
            r"(?:Fixes|Closes)\s+#\d+",
            problem,
            re.I,
        )
    )


def filter_locbench_records(
    rows: Sequence[dict[str, object]], config: LocBenchFilterConfig
) -> dict:
    """Return cases, lightweight rejections and a conserving first-failure funnel.

    Each row's derived facts are computed once. Directory failures belong to the
    production-file funnel stage but retain their own rejection reason. Repository
    caps use stable instance-id order, independent of the input's ordering.
    """
    stages = [
        "category",
        "min_prod_files",
        "min_edit_functions",
        "exclude_traceback",
        "exclude_pr_summary",
        "problem_length",
        "exclude_pasted_target_def",
    ]
    if config.allowed_repos:
        stages.append("allowed_repos")
    if config.max_per_repo:
        stages.append("max_per_repo")
    remaining = [0] * len(stages)
    reasons = Counter()
    repo_counts = Counter()
    category_counts = Counter()
    categories, allowed = set(config.categories), set(config.allowed_repos)
    cases, rejected = [], []
    ordered = sorted(rows, key=lambda row: row["instance_id"]) if config.max_per_repo else rows
    for row in ordered:
        derived, names, definitions = _derive(row)
        problem = row["problem_statement"].strip()
        prod_count = len(derived["prod_py_files"])
        function_count = len(derived["prod_edit_functions"])
        # Each position corresponds to one funnel stage; None means pass.
        failures = [
            "category" if row["category"] not in categories else None,
            "min_prod_files"
            if prod_count < config.min_prod_files
            else "min_prod_dirs"
            if derived["prod_dir_count"] < config.min_prod_dirs
            else None,
            "min_edit_functions" if function_count < config.min_edit_functions else None,
            "exclude_traceback"
            if config.exclude_traceback
            and re.search(r'Traceback \(most recent call last\)|File "[^"]+", line \d+', problem)
            else None,
            "exclude_pr_summary" if config.exclude_pr_summary and _is_pr_summary(problem) else None,
            "problem_length"
            if not config.min_problem_chars <= len(problem) <= config.max_problem_chars
            else None,
            "exclude_pasted_target_def"
            if config.exclude_pasted_target_def
            and any(len(name) >= 4 for name in names & definitions)
            else None,
        ]
        if config.allowed_repos:
            failures.append("allowed_repos" if row["repo"] not in allowed else None)
        if config.max_per_repo:
            failures.append(
                "max_per_repo" if repo_counts[row["repo"]] >= config.max_per_repo else None
            )
        reason = None
        for index, failure in enumerate(failures):
            if failure:
                reason = failure
                break
            remaining[index] += 1
        if reason:
            reasons[reason] += 1
            rejected.append(
                {
                    "instance_id": row["instance_id"],
                    "repo": row["repo"],
                    "category": row["category"],
                    "rejected_by": reason,
                    "prod_py_files_count": prod_count,
                    "prod_edit_functions_count": function_count,
                    "problem_char_count": len(problem),
                }
            )
        else:
            repo_counts[row["repo"]] += 1
            category_counts[row["category"]] += 1
            case = {
                key: row[key]
                for key in ("instance_id", "repo", "base_commit", "category", "problem_statement")
            }
            cases.append(case | {"raw": row, "derived": derived})
    summary = {
        "total_raw_rows": len(rows),
        "kept_count": len(cases),
        "rejected_count": len(rejected),
        "unique_repos": len(repo_counts),
        "category_counts": dict(sorted(category_counts.items())),
        "repo_counts": dict(sorted(repo_counts.items())),
        "funnel": [{"stage": "raw_total", "remaining": len(rows)}]
        + [
            {"stage": stage, "remaining": count}
            for stage, count in zip(stages, remaining, strict=True)
        ],
        "rejection_reasons": dict(sorted(reasons.items())),
    }
    return {"cases": cases, "rejected": rejected, "summary": summary}


def prepare_locbench_dataset(
    *,
    raw_path: Path,
    output_path: Path,
    filter_config: LocBenchFilterConfig,
    rejected_output_path: Path | None = None,
    dataset: str = DEFAULT_DATASET,
    config_name: str = "default",
    split: str = DEFAULT_SPLIT,
    endpoint: str = DEFAULT_ENDPOINT,
    page_size: int = 100,
    timeout: float = 30.0,
    max_retries: int = 3,
    overwrite_raw: bool = False,
    opener=None,
) -> dict[str, object]:
    """Prepare filtered raw records with provenance and an optional rejection audit."""
    raw_path, output_path = Path(raw_path), Path(output_path)
    rejected_output_path = Path(rejected_output_path) if rejected_output_path is not None else None
    paths = [raw_path, output_path]
    if rejected_output_path is not None:
        paths.append(rejected_output_path)
    if len({path.resolve() for path in paths}) != len(paths):
        raise ValueError("raw, filtered and rejected paths must be distinct")
    download_locbench_raw(
        raw_path,
        dataset=dataset,
        config_name=config_name,
        split=split,
        endpoint=endpoint,
        page_size=page_size,
        timeout=timeout,
        max_retries=max_retries,
        overwrite=overwrite_raw,
        opener=opener,
    )
    rows, metadata = load_locbench_raw(raw_path)
    result = filter_locbench_records(rows, filter_config)
    # Existing source metadata is authoritative when consuming a local export.
    source = {
        "dataset": dataset,
        "config": config_name,
        "split": split,
        "endpoint": endpoint,
        **metadata,
        "raw_path": str(raw_path),
        "total_raw_rows": len(rows),
    }
    parameters = asdict(filter_config)
    _atomic_json(
        output_path,
        {
            "schema_version": FILTERED_SCHEMA_VERSION,
            "generated_at": _utc_now(),
            "source": source,
            "filter_config": parameters,
            "summary": result["summary"],
            "cases": result["cases"],
        },
    )
    if rejected_output_path is not None:
        _atomic_json(
            rejected_output_path,
            {
                "schema_version": REJECTED_SCHEMA_VERSION,
                "source": source,
                "filter_config": parameters,
                "rejected_count": len(result["rejected"]),
                "rejected": result["rejected"],
            },
        )
    return result["summary"]
