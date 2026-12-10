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


def test_open_swe_mining_writes_final_query_directly(tmp_path: Path, monkeypatch) -> None:
    module = _load_script()
    from codesense.llm import LlmConfig
    from evaluation import query_mining

    repo = tmp_path / "repo"
    repo.mkdir()
    java = "Feature.java"
    (repo / java).write_text("class Feature {\n    void applyPolicy() {}\n}\n")
    input_path = tmp_path / "traces.jsonl"
    input_path.write_text(
        json.dumps(
            {
                "repo": "owner/repo",
                "language": "java",
                "instance_id": "issue-1",
                "trajectory_id": "trace-1",
                "base_commit": "base",
                "resolved": 1,
                "trajectory": [
                    {
                        "role": "user",
                        "content": "Settings and default policies can disagree on startup.",
                    },
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_call",
                                "name": "rg",
                                "arguments": {"pattern": "policy", "path": "."},
                            }
                        ],
                    },
                    {"role": "tool", "name": "rg", "content": java},
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_call",
                                "name": "view",
                                "arguments": {"path": java, "view_range": [2, 2]},
                            }
                        ],
                    },
                    {"role": "tool", "name": "view", "content": "    void applyPolicy() {}"},
                    {
                        "role": "assistant",
                        "content": "Feature.java applyPolicy determines the defaults.",
                    },
                ],
            }
        )
        + "\n"
    )
    responses = iter(
        [
            {"tasks": [{"event_ids": [1, 2], "summary": "Determine policy application"}]},
            {
                "task_index": 0,
                "exploratory": True,
                "goal_focus": "Understand how default policies affect startup settings.",
                "actions": [],
                "findings": [],
            },
            {
                "task_index": 0,
                "status": "valid",
                "query": "How default policies affect startup settings",
                "reason": "The issue identifies startup and policy consistency.",
                "anchor_terms": ["policy"],
                "semantic_constraints": ["ties defaults to startup"],
                "query_basis_event_ids": [],
                "actions": [],
                "findings": [],
            },
        ]
    )
    monkeypatch.setattr(module, "resolve_pinned_repo", lambda *args, **kwargs: repo)
    monkeypatch.setattr(LlmConfig, "load", lambda **kwargs: object())
    monkeypatch.setattr(
        query_mining,
        "OpenAIQueryGenerator",
        lambda config, **kwargs: SimpleNamespace(
            generate=lambda prompt: json.dumps(next(responses))
        ),
    )
    output_path = tmp_path / "queries.jsonl"
    monkeypatch.setattr(module, "SOURCE", "open-swe")
    monkeypatch.setattr(module, "TASKFLOW_OUTPUT", str(tmp_path / "taskflow.jsonl"))
    monkeypatch.setattr(module, "OPEN_SWE_INPUT", str(input_path))
    monkeypatch.setattr(module, "OPEN_SWE_OUTPUT", str(output_path))

    assert module.main() == 0
    assert not hasattr(module, "RUN_MODE")
    assert not hasattr(module, "OPEN_SWE_REVIEW_OUTPUT")
    row = json.loads(output_path.read_text())
    assert row["query_id"] == "trace-1:task:0"
    assert row["strategy"] == "trace-task-sequential"
    assert row["answer"][0]["file"] == java
    assert row["answer"][0]["functions"] == ["applyPolicy"]
    assert row["provenance"]["first_search_event_index"] == 1
    assert row["provenance"]["context_prompt_version"] == module.CONTEXT_PROMPT_VERSION
    assert (
        row["provenance"]["goal_focus"]
        == "Understand how default policies affect startup settings."
    )


def test_manual_taskflow_settings_apply_issue_limit_before_mining(
    tmp_path: Path, monkeypatch
) -> None:
    from evaluation.trace_adapters import taskflow

    module = _load_script()
    cases = [SimpleNamespace(instance_id=f"issue-{index}") for index in range(4)]
    prepared = tmp_path / "prepared.jsonl"
    prepared.touch()
    queries = tmp_path / "queries.jsonl"
    observed = {}

    def read_prepared(path):
        assert path == prepared
        yield from cases

    def mine(selected, generator, output, **kwargs):
        assert generator is None
        assert output == queries
        assert kwargs["limit"] == 0
        assert kwargs["query_mode"] == "sequential"
        assert kwargs["context_prompt_version"] == module.CONTEXT_PROMPT_VERSION
        assert kwargs["evidence_prompt_version"] == module.EVIDENCE_PROMPT_VERSION
        assert kwargs["max_task_context_chars"] == module.MAX_TASK_CONTEXT_CHARS
        assert kwargs["followup_assistant_messages"] == module.FOLLOWUP_ASSISTANT_MESSAGES
        observed["ids"] = [case.instance_id for case in selected]
        return {"processed_traces": len(observed["ids"])}

    monkeypatch.setattr(taskflow, "iter_prepared_taskflow_cases", read_prepared)
    monkeypatch.setattr(module, "_run_cases", mine)
    settings = {
        "SOURCE": "taskflow",
        "TASKFLOW_INPUT": str(prepared),
        "TASKFLOW_MAX_ISSUES": 2,
        "TASKFLOW_OUTPUT": str(queries),
        "DRY_RUN": True,
    }
    monkeypatch.setattr(sys, "argv", [str(SCRIPT)])
    for key, value in settings.items():
        monkeypatch.setattr(module, key, value, raising=False)
    assert module.main() == 0
    assert observed["ids"] == ["issue-0", "issue-1"]


def test_open_swe_default_uses_sequential_output_and_pinned_baseline(tmp_path, monkeypatch) -> None:
    from evaluation.trace_adapters import open_swe_traces

    module = _load_script()
    source = tmp_path / "open-swe.jsonl"
    source.touch()
    queries = tmp_path / "queries.jsonl"
    baseline = tmp_path / "open-swe-cache"
    case = SimpleNamespace(instance_id="issue-1")
    monkeypatch.setattr(open_swe_traces, "iter_jsonl", lambda path: iter([case]))

    def mine(selected, generator, output, **kwargs):
        assert list(selected) == [case]
        assert output == queries
        assert generator is None
        assert kwargs["query_mode"] == "sequential"
        assert kwargs["pinned_resolver"].keywords["projects_dir"] == baseline
        return {"processed_traces": 1}

    monkeypatch.setattr(module, "_run_cases", mine)
    monkeypatch.setattr(module, "SOURCE", "open-swe")
    monkeypatch.setattr(module, "TASKFLOW_OUTPUT", str(tmp_path / "taskflow.jsonl"))
    monkeypatch.setattr(module, "OPEN_SWE_INPUT", str(source))
    monkeypatch.setattr(module, "OPEN_SWE_OUTPUT", str(queries))
    monkeypatch.setattr(module, "OPEN_SWE_BASELINE_DIR", str(baseline))
    monkeypatch.setattr(module, "DRY_RUN", True)
    assert module.main() == 0


def test_failed_mining_keeps_existing_query_file(tmp_path: Path, monkeypatch) -> None:
    module = _load_script()
    output = tmp_path / "queries.jsonl"
    previous = '{"query_id":"previous"}\n'
    output.write_text(previous)

    def fail(*args, **kwargs):
        raise RuntimeError("generator interrupted")

    monkeypatch.setattr(module, "mine_queries", fail)
    with pytest.raises(RuntimeError, match="generator interrupted"):
        module._run_cases(
            (object(),),
            object(),
            output,
            limit=0,
            prompt_version="fixture",
            dry_run=False,
        )

    assert output.read_text() == previous
    assert list(tmp_path.iterdir()) == [output]


def test_sequential_summary_counts_extraction_pairs_once(tmp_path, monkeypatch):
    from evaluation.query_mining import MiningBatch

    module = _load_script()
    case = SimpleNamespace(
        repo="org/repo",
        base_commit="base",
        instance_id="issue",
        trajectory_id="trace",
        language="python",
    )
    batch = MiningBatch(
        (),
        ("no_task_gold",),
        3,
        0,
        segmentation_calls=1,
        compound_result_calls=2,
        evidence_stats={"llm_calls": 5, "parsed_events": 9, "cache_hits": 12},
        task_diagnostics=({"task_index": 0, "skip_reason": "no_later_usage"},),
        episode_diagnostics=({"event_id": 1, "status": "no_valid_candidates"},),
    )
    monkeypatch.setattr(module, "mine_task_queries", lambda *a, **kw: batch)
    monkeypatch.setattr(module, "_grounding_for_case", lambda *a, **kw: (None, object()))
    summary = module._run_cases(
        (case,),
        object(),
        tmp_path / "queries.jsonl",
        limit=0,
        prompt_version="fixture",
        dry_run=False,
        mode="task",
        query_mode="sequential",
    )
    assert summary["model_calls"]["compound_result_extraction"] == 2
    assert summary["model_calls"]["usage_extraction"] == 3
    assert sum(summary["model_calls"].values()) == 6
    assert summary["evidence_stats"]["cache_hits"] == 12
    assert summary["traces"][0]["task_diagnostics"] == batch.task_diagnostics
    assert summary["traces"][0]["episode_diagnostics"] == batch.episode_diagnostics


def test_load_llm_config_prefers_mining_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_script()
    monkeypatch.setenv("CODESENSE_MINING_API_KEY", "mining-key")
    monkeypatch.setenv("CODESENSE_API_KEY", "default-key")

    config = module._load_llm_config()

    assert config.api_key == "mining-key"
    assert config.base_url == module.BASE_URL
    assert config.model == module.MODEL
    assert config.timeout == module.TIMEOUT


def test_sequential_summary_reports_two_stage_call_breakdown(tmp_path, monkeypatch):
    from evaluation.query_mining import MiningBatch

    module = _load_script()
    assert module.TASKFLOW_OUTPUT == "outputs/taskflow_python/codesense-task-query-v3.jsonl"
    assert module.SEQUENTIAL_QUERY_PROMPT_VERSION == "trace-task-query-sequential-v3"
    case = SimpleNamespace(
        repo="org/repo",
        base_commit="base",
        instance_id="issue",
        trajectory_id="trace",
        language="python",
    )
    batch = MiningBatch(
        (),
        (),
        1,
        1,
        sequential_calls=5,
        stage1_calls=2,
        stage2_calls=1,
        goal_focus_rewrite_calls=1,
        query_rewrite_calls=1,
    )

    def mine(*args, **kwargs):
        assert kwargs["context_prompt_version"] == "context-fixture"
        return batch

    monkeypatch.setattr(module, "mine_task_queries", mine)
    monkeypatch.setattr(module, "_grounding_for_case", lambda *a, **kw: (None, object()))
    summary = module._run_cases(
        (case,),
        object(),
        tmp_path / "queries.jsonl",
        limit=0,
        prompt_version="fixture",
        dry_run=False,
        mode="task",
        query_mode="sequential",
        context_prompt_version="context-fixture",
    )
    calls = summary["model_calls"]
    assert calls["query_and_context"] == 5
    assert [
        calls[k] for k in ("stage1_context", "stage2_query", "goal_focus_rewrite", "query_rewrite")
    ] == [2, 1, 1, 1]


def test_load_llm_config_falls_back_to_default_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_script()
    monkeypatch.setenv("CODESENSE_MINING_API_KEY", "   ")
    monkeypatch.setenv("CODESENSE_API_KEY", "default-key")

    config = module._load_llm_config()

    assert config.api_key == "default-key"
