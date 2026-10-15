"""Behavior tests for the trace-query mining entry point."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "mine_trace_queries.py"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("codesense_mine_trace_queries_script", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_script_imports_package_when_scripts_directory_precedes_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = SCRIPT.parents[1]
    scripts = root / "scripts"
    remaining = [path for path in sys.path if path not in {str(root), str(scripts)}]
    monkeypatch.setattr(sys, "path", [str(scripts), str(root), *remaining])
    for name in tuple(sys.modules):
        if name == "evaluation" or name.startswith("evaluation."):
            monkeypatch.delitem(sys.modules, name)

    module = _load_script()

    assert module.mine_queries.__module__ == "evaluation.query_mining"


def test_run_cases_writes_every_query_returned_for_one_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script()
    output_path = tmp_path / "queries.jsonl"
    rows = ({"query_id": "trace-1:2"}, {"query_id": "trace-1:8"})
    batch = SimpleNamespace(
        queries=tuple(SimpleNamespace(to_dict=lambda row=row: row) for row in rows),
        skip_reasons=(),
        search_episode_count=2,
        eligible_episode_count=2,
    )
    monkeypatch.setattr(module, "mine_queries", lambda *args, **kwargs: batch)

    summary = module._run_cases(
        (object(),),
        object(),
        output_path,
        limit=0,
        prompt_version="trace-search-v2",
        dry_run=False,
    )

    assert len(output_path.read_text().splitlines()) == 2
    assert summary["written_queries"] == 2
    assert summary["search_episodes"] == 2
    assert summary["eligible_episodes"] == 2


def test_script_writes_one_row_per_valid_task_and_counts_skips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script()
    rows = (
        {"query_id": "trace-1:task:0", "trace_answer": [{"file": "Foo.java"}]},
        {"query_id": "trace-1:task:1", "trace_answer": [{"file": "Foo.java"}]},
    )
    batch = SimpleNamespace(
        queries=tuple(SimpleNamespace(to_dict=lambda row=row: row) for row in rows),
        skip_reasons=("no_task_gold",),
        search_episode_count=3,
        eligible_episode_count=2,
    )
    monkeypatch.setattr(module, "mine_task_queries", lambda *args, **kwargs: batch)
    output = tmp_path / "tasks.jsonl"

    summary = module._run_cases(
        (SimpleNamespace(repo="owner/repo", base_commit=None),),
        object(),
        output,
        limit=0,
        prompt_version="task-query-v1",
        segmentation_prompt_version="task-segment-v1",
        max_segmentation_prompt_chars=200000,
        mode="task",
        dry_run=False,
    )

    written = [json.loads(line) for line in output.read_text().splitlines()]
    assert [row["query_id"] for row in written] == ["trace-1:task:0", "trace-1:task:1"]
    assert written[0]["trace_answer"] == written[1]["trace_answer"]
    assert summary["written_tasks"] == 2
    assert summary["eligible_tasks"] == 2
    assert summary["skipped"] == {"no_task_gold": 1}


def test_dry_run_emits_first_stage_prompt_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script()
    case = SimpleNamespace(repo="owner/repo", trajectory_id="trace-1", events=())
    monkeypatch.setattr(module, "build_segmentation_prompt", lambda *args, **kwargs: "SEGMENT")
    output = tmp_path / "prompts.jsonl"

    summary = module._run_cases(
        (case,),
        None,
        output,
        limit=0,
        prompt_version="task-query-v1",
        segmentation_prompt_version="task-segment-v1",
        max_segmentation_prompt_chars=200000,
        mode="task",
        dry_run=True,
    )

    row = json.loads(output.read_text().splitlines()[0])
    assert row["type"] == "segmentation_prompt"
    assert row["prompt"] == "SEGMENT"
    assert row["trajectory_id"] == "trace-1"
    assert "query" not in row
    assert summary["written_tasks"] == 0


def test_run_cases_does_not_stop_after_ten_processed_traces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script()
    output_path = tmp_path / "queries.jsonl"
    empty_batch = SimpleNamespace(
        queries=(),
        skip_reasons=("no_usage_evidence",),
        search_episode_count=1,
        eligible_episode_count=0,
    )
    monkeypatch.setattr(module, "mine_queries", lambda *args, **kwargs: empty_batch)

    summary = module._run_cases(
        tuple(object() for _index in range(11)),
        object(),
        output_path,
        limit=0,
        prompt_version="trace-search-v2",
        dry_run=False,
    )

    assert summary["processed_traces"] == 11
    assert summary["skipped"] == {"no_usage_evidence": 11}


def test_prompt_rows_returns_one_row_per_eligible_episode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    context = (SimpleNamespace(index=1), SimpleNamespace(index=2))
    results = (SimpleNamespace(index=3),)
    item = SimpleNamespace(
        episode=SimpleNamespace(
            anchor_event=2,
            context_events=context,
            result_events=results,
        )
    )
    supervision = SimpleNamespace(
        episodes=(item,),
        search_episode_count=2,
        skip_reasons=("no_usage_evidence",),
    )
    case = SimpleNamespace(repo="owner/repo", trajectory_id="trace-1")
    strict_modes: list[bool] = []

    def supervise(case: object, *, strict_functions: bool = False) -> object:
        strict_modes.append(strict_functions)
        return supervision

    monkeypatch.setattr(module, "supervise_search_episodes", supervise)
    monkeypatch.setattr(module, "build_prompt", lambda *args, **kwargs: "PROMPT")

    rows, search_count, eligible_count, reasons = module._prompt_rows(case, "trace-search-v2")

    assert rows == [
        {
            "type": "prompt",
            "repo": "owner/repo",
            "trajectory_id": "trace-1",
            "anchor_event": 2,
            "source_event_indices": [1, 2],
            "result_event_indices": [3],
            "prompt": "PROMPT",
        }
    ]
    assert (search_count, eligible_count, reasons) == (
        2,
        1,
        ("no_usage_evidence",),
    )
    assert strict_modes == [True]


def test_run_cases_annotates_answer_existence_in_the_pinned_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script()

    # Fixture repo: the target file declares only value(), not unquote().
    repo_root = tmp_path / "repo"
    pkg = repo_root / "src/main/java/com/amihaiemil/eoyaml"
    pkg.mkdir(parents=True)
    (pkg / "ReadPlainScalarValue.java").write_text(
        "package com.amihaiemil.eoyaml;\n"
        "public final class ReadPlainScalarValue {\n"
        '    public String value() { return ""; }\n'
        "}\n",
        encoding="utf-8",
    )
    # Never clone: hand back the fixture for any (repo, commit).
    monkeypatch.setattr(module, "resolve_repo", lambda repo, commit, *a, **k: repo_root)

    java_file = "src/main/java/com/amihaiemil/eoyaml/ReadPlainScalarValue.java"
    row = {
        "repo": "decorators-squad/eo-yaml",
        "base_commit": "95a4860",
        "query": "q",
        "answer": [],
        "trace_answer": [{"file": java_file, "functions": ["value", "unquote"]}],
        "candidate_answers": [],
    }
    batch = SimpleNamespace(
        queries=(SimpleNamespace(to_dict=lambda: dict(row)),),
        skip_reasons=(),
        search_episode_count=1,
        eligible_episode_count=1,
    )
    monkeypatch.setattr(module, "mine_queries", lambda *a, **k: batch)

    output_path = tmp_path / "benchmark.jsonl"
    summary = module._run_cases(
        (SimpleNamespace(repo="decorators-squad/eo-yaml", base_commit="95a4860"),),
        object(),
        output_path,
        limit=0,
        prompt_version="trace-search-v3",
        dry_run=False,
    )

    written = json.loads(output_path.read_text().splitlines()[0])
    location = written["trace_answer"][0]
    assert location["functions"] == ["value", "unquote"]
    assert location["file"] == java_file
    assert location["file_exist"] is True
    assert location["function_exist"] == {"value": True, "unquote": False}
    assert summary["written_queries"] == 1


def test_run_cases_reuses_repo_and_grounder_before_mining(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script()
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    resolve_calls: list[tuple[str, str]] = []
    grounder_calls: list[Path] = []
    received_grounders: list[object] = []
    strict_modes: list[bool] = []
    cleaned_roots: list[Path] = []
    sentinel = object()

    def resolve(repo: str, commit: str) -> Path:
        resolve_calls.append((repo, commit))
        return repo_root

    def make_grounder(root: Path) -> object:
        grounder_calls.append(root)
        return sentinel

    def mine(*args: object, **kwargs: object) -> object:
        received_grounders.append(kwargs["grounder"])
        strict_modes.append(bool(kwargs["strict_functions"]))
        row = {"repo": "owner/repo", "base_commit": "abc", "answer": []}
        query = SimpleNamespace(to_dict=lambda: dict(row))
        return SimpleNamespace(
            queries=(query,),
            skip_reasons=(),
            search_episode_count=1,
            eligible_episode_count=1,
        )

    def clean(row: dict[str, object], root: Path) -> dict[str, object]:
        cleaned_roots.append(root)
        return row

    monkeypatch.setattr(module, "resolve_repo", resolve)
    monkeypatch.setattr(module, "FunctionGrounder", make_grounder)
    monkeypatch.setattr(module, "mine_queries", mine)
    monkeypatch.setattr(module, "clean_record", clean)
    cases = tuple(SimpleNamespace(repo="owner/repo", base_commit="abc") for _index in range(2))

    module._run_cases(
        cases,
        object(),
        tmp_path / "queries.jsonl",
        limit=0,
        prompt_version="trace-search-v3",
        dry_run=False,
    )

    assert resolve_calls == [("owner/repo", "abc")]
    assert grounder_calls == [repo_root]
    assert received_grounders == [sentinel, sentinel]
    assert strict_modes == [True, True]
    assert cleaned_roots == [repo_root, repo_root]


def test_run_cases_caches_repo_failure_and_continues_without_grounder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script()
    resolve_calls = 0
    received_grounders: list[object | None] = []

    def fail_resolve(*args: object, **kwargs: object) -> Path:
        nonlocal resolve_calls
        resolve_calls += 1
        raise RuntimeError("offline")

    def mine(*args: object, **kwargs: object) -> object:
        received_grounders.append(kwargs["grounder"])
        return SimpleNamespace(
            queries=(),
            skip_reasons=(),
            search_episode_count=0,
            eligible_episode_count=0,
        )

    monkeypatch.setattr(module, "resolve_repo", fail_resolve)
    monkeypatch.setattr(module, "mine_queries", mine)
    cases = tuple(SimpleNamespace(repo="owner/repo", base_commit="abc") for _index in range(2))

    summary = module._run_cases(
        cases,
        object(),
        tmp_path / "queries.jsonl",
        limit=0,
        prompt_version="trace-search-v3",
        dry_run=False,
    )

    assert resolve_calls == 1
    assert received_grounders == [None, None]
    assert summary["skipped"] == {"repo_resolve_failed:RuntimeError": 1}


def test_run_cases_keeps_resolved_root_when_grounder_initialization_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script()
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    cleaned_roots: list[Path] = []
    received_grounders: list[object | None] = []

    monkeypatch.setattr(module, "resolve_repo", lambda *args: repo_root)

    def fail_grounder(root: Path) -> object:
        raise RuntimeError("scanner unavailable")

    def mine(*args: object, **kwargs: object) -> object:
        received_grounders.append(kwargs["grounder"])
        row = {"repo": "owner/repo", "base_commit": "abc", "answer": []}
        return SimpleNamespace(
            queries=(SimpleNamespace(to_dict=lambda: dict(row)),),
            skip_reasons=(),
            search_episode_count=1,
            eligible_episode_count=1,
        )

    def clean(row: dict[str, object], root: Path) -> dict[str, object]:
        cleaned_roots.append(root)
        return row

    monkeypatch.setattr(module, "FunctionGrounder", fail_grounder)
    monkeypatch.setattr(module, "mine_queries", mine)
    monkeypatch.setattr(module, "clean_record", clean)

    summary = module._run_cases(
        (SimpleNamespace(repo="owner/repo", base_commit="abc"),),
        object(),
        tmp_path / "queries.jsonl",
        limit=0,
        prompt_version="trace-search-v3",
        dry_run=False,
    )

    assert received_grounders == [None]
    assert cleaned_roots == [repo_root]
    assert summary["skipped"] == {"grounder_init_failed:RuntimeError": 1}


def test_run_cases_without_commit_and_dry_run_never_resolve_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script()

    def unexpected_resolve(*args: object, **kwargs: object) -> Path:
        raise AssertionError("resolve_repo must not be called")

    received_grounders: list[object | None] = []

    def mine(*args: object, **kwargs: object) -> object:
        received_grounders.append(kwargs["grounder"])
        return SimpleNamespace(
            queries=(),
            skip_reasons=(),
            search_episode_count=0,
            eligible_episode_count=0,
        )

    monkeypatch.setattr(module, "resolve_repo", unexpected_resolve)
    monkeypatch.setattr(module, "mine_queries", mine)
    module._run_cases(
        (SimpleNamespace(repo="owner/repo", base_commit=None),),
        object(),
        tmp_path / "no-commit.jsonl",
        limit=0,
        prompt_version="trace-search-v3",
        dry_run=False,
    )

    monkeypatch.setattr(module, "_prompt_rows", lambda *args: ([], 0, 0, ()))
    module._run_cases(
        (SimpleNamespace(repo="owner/repo", base_commit="abc"),),
        None,
        tmp_path / "dry-run.jsonl",
        limit=0,
        prompt_version="trace-search-v3",
        dry_run=True,
    )

    assert received_grounders == [None]
