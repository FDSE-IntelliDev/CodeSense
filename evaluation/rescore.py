"""Rescore saved rankings, preserving evidence and execution telemetry."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Literal

from evaluation.benchmark_slices import (
    classify_benchmark_slices,
    completed_ids,
    index_rows,
    load_benchmark_records,
    summarize_slices,
    verify_case_matches_benchmark,
)
from evaluation.hit_identity import (
    PythonHitIdentityResolver,
    RevisionMismatchError,
    resolve_hit_identities,
)
from evaluation.retrieval_metrics import score_query, search_retrieval_stats
from evaluation.retrieval_report import summarize, trace_coverage


@dataclass(frozen=True, slots=True)
class RescoreConfig:
    projects_dirs: tuple[Path, ...]
    benchmark_path: Path | None = None
    filter_to_benchmark: bool = True
    resolve_python_identities: bool = True
    cohort_query_ids: tuple[str, ...] = ()
    source_mode: Literal["git_blob", "git_worktree"] = "git_blob"


def write_json(path, report):
    """Publish complete JSON using a same-filesystem atomic rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, delete=False, mode="w", encoding="utf-8"
    ) as stream:
        tmp = Path(stream.name)
        try:
            json.dump(report, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def _resolver(repo, commit, config):
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or not re.fullmatch(
        "[a-fA-F0-9]{40}|[a-fA-F0-9]{64}", commit
    ):
        raise RevisionMismatchError(f"Invalid revision {repo}@{commit}")
    name = repo.replace("/", "__") + "__" + commit.lower()
    for folder in config.projects_dirs:
        root = folder / name
        if (root / ".git").exists() and root.resolve().is_relative_to(folder.resolve()):
            return PythonHitIdentityResolver(
                root, expected_commit=commit, source_mode=config.source_mode
            )
    # Offline snapshots must be paired with the already published manifest.
    for folder in config.projects_dirs:
        for suffix in ("__prod", ""):
            root = folder / (name + suffix)
            manifest = folder.parent / ".metadata"
            if folder.name == ".aligned_sources":
                manifest = manifest / "aligned"
            manifest = manifest / (root.name + ".json")
            if (
                not root.is_dir()
                or not manifest.is_file()
                or not root.resolve().is_relative_to(folder.resolve())
            ):
                continue
            data = json.loads(manifest.read_bytes())
            if data.get("repo") != repo or data.get("base_commit") != commit:
                raise RevisionMismatchError(str(manifest))
            if data.get("source_scope") == "aligned":
                return PythonHitIdentityResolver(
                    root,
                    expected_commit=commit,
                    source_mode="verified_snapshot",
                    snapshot_manifest=manifest,
                )
            from evaluation.claude.projects import _inventory

            if data.get("schema_version") == 3 and data.get("files") == _inventory(
                root, check_readonly=True
            ):
                return PythonHitIdentityResolver(
                    root, expected_commit=commit, source_mode="verified_snapshot"
                )
    raise RevisionMismatchError(f"No verified source for {name}")


def _reanchor(row, key, origin, dest):
    value = row.get(key)
    if isinstance(value, str) and value and not Path(value).is_absolute():
        row[key] = os.path.relpath(origin / value, dest)


def _delta(before, after):
    return {
        k: after[k] - before[k] if before.get(k) is not None and after.get(k) is not None else None
        for k in (
            "file_recall",
            "file_mrr",
            "file_f1",
            "function_recall",
            "function_mrr",
            "function_f1",
        )
    }


def _cached_resolver(cache, key, config):
    if key not in cache:
        cache[key] = _resolver(*key, config)
    return cache[key]


def _rescore_result(result, evaluation, resolver, config, stats):
    """Recompute labels and metrics from exactly the same ordered hit sequence."""
    hits = result["hits"]
    if resolver:
        batch = resolve_hit_identities(hits, resolver)
        hits = batch.hits
        result["identity_resolution_stats"] = batch.stats
        stats.update(batch.stats)
    metrics, labels = score_query(
        hits,
        evaluation["answer"],
        evaluation.get("candidate_answers", []),
        trace_answers=evaluation.get("trace_answer", []),
        include_test_files=config.get("include_test_files", False),
        metric_cutoffs=config.get("metric_cutoffs", ()),
    )
    before = result["metrics"]
    added = [
        item
        for item in metrics["matched_functions"]
        if item not in before.get("matched_functions", [])
    ]
    stats["new_matched_functions"] += len(added)
    stats["queries_with_new_matches"] += bool(added)
    result.update(
        metrics=metrics,
        hits=[{**h, "label": label} for h, label in zip(hits, labels, strict=True)],
        rescore_delta=_delta(before, metrics),
    )
    result["retrieval_stats"] = {
        **result.get("retrieval_stats", {}),
        **search_retrieval_stats(result, requested_limit=config.get("search_limit", 20)),
    }


def _process(report_path, output_path, config, cohort, cache):
    source = report_path.read_bytes()
    doc = json.loads(source)
    cases = index_rows(doc["cases"])
    cfg = doc["config"]
    routes = cfg["routes"]
    include = cfg.get("include_test_files", False)
    audit = {
        "source_report": str(report_path),
        "source_report_sha256": hashlib.sha256(source).hexdigest(),
        "original_report_dir": str(report_path.parent),
        "original_sample_count": len(cases),
        "filtered_out_query_ids": [],
        "original_benchmark": doc.get("benchmark"),
        "original_benchmark_sha256": doc.get("benchmark_sha256"),
    }
    records = {}
    if config.benchmark_path:
        records, digest = load_benchmark_records(config.benchmark_path)
        for key in list(cases):
            if key in records:
                verify_case_matches_benchmark(cases[key], records[key])
            elif config.filter_to_benchmark:
                audit["filtered_out_query_ids"].append(key)
                del cases[key]
        if config.filter_to_benchmark:
            doc.update(benchmark=str(config.benchmark_path.resolve()), benchmark_sha256=digest)
    doc["cases"] = list(cases.values())
    for field in ("sample_ids", "requested_sample_ids", "processed_sample_ids"):
        if field in doc:
            audit["original_" + field] = doc[field]
            doc[field] = list(cases)
    audit["effective_sample_count"] = len(cases)
    before = summarize(doc["cases"], routes)
    totals = {r: Counter() for r in routes}
    origin, dest = report_path.parent, output_path.parent
    _reanchor(doc, "raw_generation", origin, dest)
    for c in cases.values():
        ev = c["evaluation"]
        for route, result in ev["routes"].items():
            for key in result.get("raw") or {}:
                _reanchor(result["raw"], key, origin, dest)
            _reanchor(result.get("agent_trace") or {}, "path", origin, dest)
            if ev.get("skipped") or "metrics" not in result:
                continue
            resolver = None
            if config.resolve_python_identities:
                key = (c["repo"], c.get("base_commit") or "")
                resolver = partial(_cached_resolver, cache, key, config)
            _rescore_result(result, ev, resolver, cfg, totals[route])
            for stage in ("primary", "pre_rerank"):
                nested = result.get(stage)
                if nested and "hits" in nested and "metrics" in nested:
                    if stage == "pre_rerank" and nested["hits"]:
                        # Older pre-rerank hits had no per-symbol source labels.
                        count = result["retrieval_stats"]["primary_count_before_rerank"]
                        nested.setdefault("retrieval_stats", {})["primary_returned_count"] = count
                    _rescore_result(nested, ev, resolver, cfg, Counter())
    coverage = trace_coverage(doc["cases"], routes, include_test_files=include)
    summary = summarize(doc["cases"], routes, trace_coverage=coverage)
    for r in routes:
        if "skipped" in doc.get("summary", {}).get(r, {}):
            summary[r].update(
                skipped=sum(bool(c["evaluation"].get("skipped")) for c in cases.values()),
                zero_hits=sum(
                    "metrics" in t and not t["hits"]
                    for c in cases.values()
                    for t in [c["evaluation"]["routes"].get(r, {})]
                ),
            )
    audit.update(
        effective_benchmark_sha256=doc.get("benchmark_sha256"),
        rescored_at=datetime.now(timezone.utc).isoformat(),
        routes=totals,
        metric_diff={r: _delta(before[r], summary[r]) for r in routes},
    )
    slices = classify_benchmark_slices({k: records.get(k, {}) for k in cases})
    doc.update(
        summary=summary,
        trace_coverage=coverage,
        rescore_audit=audit,
        slice_summary=summarize_slices(doc["cases"], routes, slices, include_test_files=include),
    )
    if cohort is not None:
        doc["cohort_summary"] = summarize_slices(
            doc["cases"], routes, slices, include_test_files=include, cohort_query_ids=cohort
        )
    write_json(output_path, doc)
    return doc


def rescore_report(*, report_path: Path, output_path: Path, config: RescoreConfig):
    if output_path.resolve() in {
        report_path.resolve(),
        config.benchmark_path and config.benchmark_path.resolve(),
    }:
        raise ValueError("output cannot overwrite an input")
    return _process(
        report_path.resolve(),
        output_path.resolve(),
        config,
        set(config.cohort_query_ids) if config.cohort_query_ids else None,
        {},
    )


def rescore_reports_batch(*, report_paths, output_dir: Path, config: RescoreConfig):
    """Find the common completed IDs before writing any paired summaries."""
    paths = [p.resolve() for p in report_paths]
    dest = output_dir.resolve()
    comparison = dest / "rescore_comparison.json"
    outputs = [dest / (p.stem + ".rescored.json") for p in paths]
    inputs = set(paths)
    if config.benchmark_path:
        inputs.add(config.benchmark_path.resolve())
    if (
        not paths
        or len(set(outputs)) != len(paths)
        or any(p.resolve() in inputs for p in [comparison, *outputs])
    ):
        raise ValueError("empty batch or conflicting report paths")
    common = set.intersection(*(completed_ids(json.loads(p.read_bytes())) for p in paths))
    if config.benchmark_path and config.filter_to_benchmark:
        common.intersection_update(load_benchmark_records(config.benchmark_path)[0])
    if config.cohort_query_ids:
        common.intersection_update(config.cohort_query_ids)
    result = {"common_completed_query_ids": sorted(common), "reports": {}}
    cache = {}
    for path, out in zip(paths, outputs, strict=True):
        doc = _process(path, out, config, common, cache)
        result["reports"][path.name] = {
            k: doc[k] for k in ("rescore_audit", "slice_summary", "cohort_summary")
        }
    write_json(comparison, result)
    return result
