"""Unit tests for LocBench filtered -> evaluation benchmark JSONL adapter."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from evaluation.index_capabilities import required_languages_by_key
from evaluation.retrieval_metrics import score_query, scoreable_locations
from evaluation.trace_adapters.locbench import FILTERED_SCHEMA_VERSION
from evaluation.trace_adapters.locbench_benchmark import (
    BENCHMARK_SUMMARY_SCHEMA_VERSION,
    LocBenchBenchmarkConfig,
    build_locbench_benchmark,
    build_locbench_benchmark_records,
    clean_issue_statement,
)


def _sample_case(
    *,
    instance_id: str = "org__repo-1",
    repo: str = "org/repo",
    base_commit: str = "a" * 40,
    category: str = "Feature Request",
    problem_statement: str = "Support streaming cache\n\nDetailed description here.",
    prod_py_files: list[str] | None = None,
    prod_edit_functions: list[str] | None = None,
    prod_added_functions: list[str] | None = None,
    prod_dir_count: int = 2,
    diagnostics: dict[str, object] | None = None,
) -> dict[str, object]:
    files = prod_py_files if prod_py_files is not None else ["pkg/core.py", "pkg/api.py"]
    fns = (
        prod_edit_functions
        if prod_edit_functions is not None
        else ["pkg/core.py:Cache.fetch", "pkg/api.py:handle_request"]
    )
    return {
        "instance_id": instance_id,
        "repo": repo,
        "base_commit": base_commit,
        "category": category,
        "problem_statement": problem_statement,
        "raw": {"instance_id": instance_id},
        "derived": {
            "prod_py_files": files,
            "non_prod_patch_files": [],
            "prod_dir_count": prod_dir_count,
            "prod_edit_functions": fns,
            "prod_added_functions": prod_added_functions or [],
            "diagnostics": diagnostics
            or {
                "problem_char_count": len(problem_statement),
                "has_code_fence": False,
                "has_file_stem_overlap": False,
                "leaked_symbol_names": [],
            },
        },
    }


def _write_filtered_file(path: Path, cases: list[dict[str, object]]) -> None:
    payload = {
        "schema_version": FILTERED_SCHEMA_VERSION,
        "generated_at": "2026-12-11T00:00:00+00:00",
        "source": {"dataset": "czlll/Loc-Bench_V1", "split": "test"},
        "filter_config": {},
        "summary": {"kept_count": len(cases)},
        "cases": cases,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def test_config_validation() -> None:
    with pytest.raises(ValueError, match="issue_type"):
        LocBenchBenchmarkConfig(issue_type="llm_rewrite")
    with pytest.raises(ValueError, match="max_per_repo"):
        LocBenchBenchmarkConfig(max_per_repo=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="projects_dir"):
        LocBenchBenchmarkConfig(ground_with_checkout=True)
    cfg = LocBenchBenchmarkConfig(
        issue_type="raw",
        exclude_instance_ids=("a", "a", "b"),
        ground_with_checkout=True,
        projects_dir="evaluation/projects",
    )
    assert cfg.issue_type == "raw"
    assert cfg.exclude_instance_ids == ("a", "b")


def test_clean_issue_statement_strips_template_noise_without_touching_code() -> None:
    raw = (
        "Cache active loans\r\n"
        "<!-- Describe your issue here -->\r\n\r\n"
        "## Parent Section\r\n\r\n"
        "### The problem\r\n\r\n"
        "Fetching active loans is slow.\r\n\r\n"
        "```html\r\n<!-- keep comment inside code fence -->\r\n<div>ok</div>\r\n```\r\n\r\n"
        "### Diagnostics information\r\n\r\n"
        "_No response_\r\n\r\n"
        "### Additional information\r\n\r\n"
        "N/A\r\n\r\n\r\n\r\n"
        "### Expected behavior\r\n\r\n"
        "Should use a 5-minute TTL cache.\r\n"
    )
    cleaned = clean_issue_statement(raw)
    assert "Describe your issue here" not in cleaned
    assert "<!-- keep comment inside code fence -->" in cleaned
    assert "## Parent Section" in cleaned
    assert "### Diagnostics information" not in cleaned
    assert "_No response_" not in cleaned
    assert "### Additional information" not in cleaned
    assert "### Expected behavior" in cleaned
    assert "\n\n\n" not in cleaned


def test_clean_vs_raw_modes_and_scoring_contract() -> None:
    raw_text = (
        "Optimize cache\r\n"
        "<!-- template note -->\r\n\r\n"
        "### Problem\r\n\r\nCache lookup is too slow.\r\n\r\n"
        "### Logs\r\n\r\n_No response_\r\n"
    )
    case = _sample_case(
        instance_id="org__repo-42",
        problem_statement=raw_text,
        prod_py_files=["pkg/core.py", "pkg/settings.py"],
        prod_edit_functions=["pkg/core.py:Cache.fetch"],
    )

    clean_res = build_locbench_benchmark_records(
        [case], LocBenchBenchmarkConfig(issue_type="clean")
    )
    raw_res = build_locbench_benchmark_records([case], LocBenchBenchmarkConfig(issue_type="raw"))

    clean_rec = clean_res["records"][0]
    raw_rec = raw_res["records"][0]

    assert clean_rec["query_id"] == "locbench:org__repo-42"
    assert clean_rec["trajectory_id"] == "locbench:org__repo-42"
    assert clean_rec["issue_statement"] == raw_text
    assert raw_rec["issue_statement"] == raw_text
    assert "<!-- template note -->" not in clean_rec["query"]
    assert "_No response_" not in clean_rec["query"]
    assert "<!-- template note -->" in raw_rec["query"]
    assert "_No response_" in raw_rec["query"]
    assert clean_rec["provenance"]["issue_type"] == "clean"
    assert clean_rec["provenance"]["cleaned_changed"] is True
    assert raw_rec["provenance"]["issue_type"] == "raw"
    assert raw_rec["provenance"]["cleaned_changed"] is False

    # Answer keeps qualified Python method names and files with zero edit functions.
    assert clean_rec["answer"] == [
        {"file": "pkg/core.py", "functions": ["Cache.fetch"], "classes": []},
        {"file": "pkg/settings.py", "functions": [], "classes": []},
    ]
    assert clean_rec["trace_answer"] == []
    assert clean_rec["candidate_answers"] == []
    assert clean_rec["source_event_indices"] == []

    # Directly compatible with evaluation.retrieval_metrics & index_capabilities.
    assert required_languages_by_key([clean_rec]) == {("org/repo", "a" * 40): ("python",)}
    usable = scoreable_locations(clean_rec["answer"], include_test_files=False)
    assert len(usable) == 2
    hits = [
        {"file": "pkg/core.py", "name": "fetch", "qualified_name": "Cache.fetch", "kind": "method"},
        {"file": "pkg/settings.py", "name": "TIMEOUT", "kind": "variable"},
    ]
    metrics, labels = score_query(
        hits,
        clean_rec["answer"],
        clean_rec["candidate_answers"],
        trace_answers=clean_rec["trace_answer"],
        include_test_files=False,
        metric_cutoffs=(1, 2),
    )
    assert metrics["file_recall"] == 1.0
    assert metrics["function_recall"] == 1.0
    assert metrics["class_recall"] is None
    assert labels == ["gold_hit", "gold_hit"]


def test_second_stage_filters_and_deterministic_repo_cap() -> None:
    cases = [
        _sample_case(
            instance_id="org__cprof-1",
            problem_statement=(
                "Slow test\nncalls tottime percall cumtime percall filename:lineno(function)\n"
                "1 0.0 0.0 21.4 21.4 /repo/pkg/core.py:10(fetch)"
            ),
        ),
        _sample_case(
            instance_id="org__bug-2",
            problem_statement="[Bug Report] High memory usage in loader",
        ),
        _sample_case(
            instance_id="org__manual-3",
            problem_statement="Too vague",
        ),
        _sample_case(instance_id="org__a-2", repo="org/multi"),
        _sample_case(instance_id="org__a-1", repo="org/multi"),
    ]
    cfg = LocBenchBenchmarkConfig(
        issue_type="clean",
        exclude_cprofile=True,
        exclude_bug_title=True,
        exclude_instance_ids=("org__manual-3",),
        max_per_repo=1,
    )
    res = build_locbench_benchmark_records(cases, cfg)
    summary = res["summary"]
    assert summary["kept_instance_ids"] == ["org__a-1"]
    assert summary["drop_reasons"] == {
        "exclude_bug_title": 1,
        "exclude_cprofile": 1,
        "exclude_instance_ids": 1,
        "max_per_repo": 1,
    }


def test_optional_checkout_grounding_annotates_existence(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_checkout"
    (repo_root / "pkg").mkdir(parents=True)
    (repo_root / "pkg" / "core.py").write_text(
        "class Cache:\n    def fetch(self):\n        return 1\n",
        encoding="utf-8",
    )
    case = _sample_case(
        instance_id="org__repo-ground",
        prod_py_files=["pkg/core.py", "pkg/missing.py"],
        prod_edit_functions=["pkg/core.py:Cache.fetch", "pkg/core.py:Cache.nonexistent"],
    )
    cfg = LocBenchBenchmarkConfig(
        issue_type="clean",
        ground_with_checkout=True,
        projects_dir=str(tmp_path),
    )
    res = build_locbench_benchmark_records(
        [case],
        cfg,
        repo_resolver=lambda repo, commit, pdir, manual: repo_root,
    )
    answer = res["records"][0]["answer"]
    assert answer[0]["file_exist"] is True
    assert answer[0]["function_exist"] == {"Cache.fetch": True, "Cache.nonexistent": False}
    assert answer[1]["file_exist"] is False
    assert res["summary"]["grounding"] == {
        "enabled": True,
        "missing_gold_files": 1,
        "missing_gold_functions": 1,
        "checkout_errors": {},
    }


def test_build_locbench_benchmark_writes_jsonl_and_summary(tmp_path: Path) -> None:
    filtered_path = tmp_path / "filtered.json"
    output_path = tmp_path / "benchmark.jsonl"
    summary_path = tmp_path / "benchmark.summary.json"
    _write_filtered_file(filtered_path, [_sample_case(instance_id="org__repo-10")])

    summary = build_locbench_benchmark(
        filtered_path=filtered_path,
        output_path=output_path,
        summary_output_path=summary_path,
        config=LocBenchBenchmarkConfig(issue_type="raw"),
    )
    assert summary["schema_version"] == BENCHMARK_SUMMARY_SCHEMA_VERSION
    assert summary["kept_count"] == 1
    lines = output_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["query_id"] == "locbench:org__repo-10"
    saved_summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert saved_summary["issue_type"] == "raw"
    assert saved_summary["dropped"] == []

    with pytest.raises(ValueError, match="distinct"):
        build_locbench_benchmark(
            filtered_path=filtered_path,
            output_path=filtered_path,
            config=LocBenchBenchmarkConfig(issue_type="clean"),
        )


def test_manual_script_exposes_issue_type_and_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script_path = Path(__file__).resolve().parents[3] / "scripts" / "build_locbench_benchmark.py"
    spec = importlib.util.spec_from_file_location("build_locbench_benchmark_test", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.ISSUE_TYPE in {"clean", "raw"}

    filtered_path = tmp_path / "filtered.json"
    out_path = tmp_path / "out_raw.jsonl"
    sum_path = tmp_path / "out_raw.summary.json"
    _write_filtered_file(filtered_path, [_sample_case(instance_id="org__repo-99")])

    monkeypatch.setattr(module, "FILTERED_PATH", str(filtered_path))
    monkeypatch.setattr(module, "ISSUE_TYPE", "raw")
    monkeypatch.setattr(module, "OUTPUT", str(out_path))
    monkeypatch.setattr(module, "SUMMARY_OUTPUT", str(sum_path))
    monkeypatch.setattr(module, "EXCLUDE_INSTANCE_IDS", ())

    assert module.main() == 0
    rows = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    assert rows[0]["provenance"]["issue_type"] == "raw"
