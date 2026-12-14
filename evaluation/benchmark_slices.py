"""Strict LocBench joins and reusable quality cohorts."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path

from evaluation.retrieval_metrics import _path
from evaluation.retrieval_report import summarize, trace_coverage

SLICE_NAMES = (
    "overall",
    "no_symbol_overlap",
    "cross_directory",
    "no_symbol_overlap_and_cross_directory",
)


class BenchmarkMismatchError(ValueError):
    """A query cannot be paired safely."""


def index_rows(rows):
    indexed = {}
    for row in rows:
        key = row.get("query_id")
        if not isinstance(key, str) or not key.strip() or key in indexed:
            raise BenchmarkMismatchError(f"missing or duplicate query_id: {key!r}")
        indexed[key] = row
    return indexed


def load_benchmark_records(benchmark_path: Path):
    raw = benchmark_path.read_bytes()
    return index_rows(
        json.loads(line) for line in raw.splitlines() if line.strip()
    ), hashlib.sha256(raw).hexdigest()


def canonical_answer(locations: Sequence[Mapping[str, object]]):
    return tuple(
        sorted(
            {
                (
                    _path(row["file"]),
                    tuple(sorted(set(row.get("functions", ())))),
                    tuple(sorted(set(row.get("classes", ())))),
                )
                for row in locations
            }
        )
    )


def verify_case_matches_benchmark(case, benchmark_record):
    """The same query ID may occur in both raw and cleaned exports."""
    for key in ("query_id", "repo", "base_commit", "query", "answer"):
        row = case["evaluation"] if key in ("query", "answer") else case
        try:
            left, right = row[key], benchmark_record[key]
            if key == "query":
                left, right = left.strip(), right.strip()
            if key == "answer":
                left, right = canonical_answer(left), canonical_answer(right)
        except (KeyError, AttributeError, TypeError) as exc:
            raise BenchmarkMismatchError(f"{case.get('query_id')}: invalid {key}") from exc
        if left != right:
            raise BenchmarkMismatchError(f"{case.get('query_id')}: mismatched {key}")


def classify_benchmark_slices(records_by_id):
    result = {"overall": set(records_by_id)}
    for key, row in records_by_id.items():
        p = row.get("provenance") or {}
        diag = p.get("diagnostics") or {}
        if "leaked_symbol_names" not in diag or "prod_dir_count" not in p:
            continue
        no_overlap = not diag["leaked_symbol_names"]
        cross = (p["prod_dir_count"] or 0) >= 2
        for name, include in zip(
            SLICE_NAMES[1:], (no_overlap, cross, no_overlap and cross), strict=True
        ):
            bucket = result.setdefault(name, set())
            if include:
                bucket.add(key)
    return result


def summarize_slices(cases, routes, slices, *, include_test_files, cohort_query_ids=None):
    result = {}
    for name, ids in slices.items():
        selected = ids if cohort_query_ids is None else ids & cohort_query_ids
        rows = [c for c in cases if c["query_id"] in selected]
        coverage = trace_coverage(rows, routes, include_test_files=include_test_files)
        result[name] = {
            "query_count": len(rows),
            "routes": summarize(rows, routes, trace_coverage=coverage),
        }
    return result


def completed_ids(report):
    """Require success on every requested route to enter paired comparisons."""
    routes = report["config"]["routes"]
    return {
        c["query_id"]
        for c in report["cases"]
        if not c["evaluation"].get("skipped")
        and routes
        and all("metrics" in c["evaluation"]["routes"].get(r, {}) for r in routes)
    }
