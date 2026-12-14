"""Behavior tests for the benchmark evaluation entry point."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "evaluation.py"


def test_evaluation_llm_threads_per_stage_thinking_switches(monkeypatch):
    module = _load_script()
    monkeypatch.setenv("CODESENSE_API_KEY", "test")
    stages = {"BRIEF": False, "CODEGEN": True, "COMPILER": None, "JUDGE": False, "RERANK": False}
    for stage, value in stages.items():
        monkeypatch.setattr(module, f"{stage}_ENABLE_THINKING", value, raising=False)
    config = module._llm()
    assert all(
        getattr(config, f"{stage.lower()}_enable_thinking") is value
        for stage, value in stages.items()
    )


def test_evaluation_query_forwards_rerank_min_keep_and_preserves_rerank_audit():
    from codesense.search import SearchResult

    module = _load_script()
    captured = {}
    audit = {"tier_counts": {"high": 1, "medium": 0, "low": 0}, "topped_up_count": 4}

    def run(query, **kwargs):
        captured.update(kwargs)
        return SearchResult(query, route="codegen", rerank=audit)

    result = module._evaluate_query(
        SimpleNamespace(search=run),
        {"query": "q", "answer": [{"file": "A"}]},
        routes=("codegen",),
        limit=20,
        rerank_min_keep=5,
    )["routes"]["codegen"]
    assert captured["rerank_min_keep"] == 5
    assert result["rerank"] == audit


def test_evaluation_query_handles_pre_rerank_backfill_with_rerank_denoising():
    from codesense.search import CodegenSupplementation, Hit, SearchResult

    module = _load_script()
    primary = Hit(1, 1, "impl", "class", "Impl.java", 1, 0.8)
    backfill_gold = Hit(2, 2, "reader", "class", "Reader.java", 1, 0.7)
    backfill_noise = Hit(3, 3, "other", "class", "Other.java", 1, 0.6)
    reranked_first = Hit(1, 2, "reader", "class", "Reader.java", 1, 0.7, why="rerank:high:gold")
    reranked_second = Hit(2, 1, "impl", "class", "Impl.java", 1, 0.8, why="rerank:medium:impl")

    def run(query, **kwargs):
        return SearchResult(
            query,
            hits=[reranked_first, reranked_second],
            route="codegen",
            supplementation=CodegenSupplementation((primary,), True, (2, 3)),
            pre_rerank_hits=(primary, backfill_gold, backfill_noise),
            rerank={"enabled": True, "status": "completed", "output_count": 2},
        )

    result = module._evaluate_query(
        SimpleNamespace(search=run),
        {"query": "q", "answer": [{"file": "Reader.java"}]},
        routes=("codegen",),
        limit=20,
    )["routes"]["codegen"]
    assert result["metrics"]["file_recall"] == 1.0
    assert result["metrics"]["file_mrr"] == 1.0
    assert result["primary"]["metrics"]["file_recall"] == 0.0
    assert result["pre_rerank"]["metrics"]["file_recall"] == 1.0
    assert [hit["source"] for hit in result["hits"]] == ["lexical_backfill", "codegen"]
    assert result["retrieval_mode"] == "codegen_with_lexical_backfill"


@pytest.mark.parametrize("kept", [(4,), (1, 2), (4, 5), (1, 4, 6)])
def test_evaluation_counts_surviving_backfill_after_rerank(kept):
    from codesense.search import CodegenSupplementation, Hit, SearchResult

    hits = [Hit(i, i, f"f{i}", "function", f"{i}.py", 1, 0.5) for i in range(1, 7)]

    def run(query, **kwargs):
        return SearchResult(
            query,
            route="codegen",
            hits=[hits[i - 1] for i in kept],
            supplementation=CodegenSupplementation(tuple(hits[:3]), True, (4, 5)),
            pre_rerank_hits=tuple(hits[:5]),
            rerank={"enabled": True, "status": "completed", "output_count": len(kept)},
        )

    result = _load_script()._evaluate_query(
        SimpleNamespace(search=run),
        {"query": "q", "answer": [{"file": "4.py"}]},
        routes=("codegen",),
        limit=5,
    )["routes"]["codegen"]
    assert "error" not in result
    stats = result["retrieval_stats"]
    surviving = len(set(kept) & {4, 5})
    assert stats["backfill_count"] == stats["backfill_count_after_rerank"] == surviving
    assert (
        stats["primary_returned_count"]
        == stats["primary_count_after_rerank"]
        == len(kept) - surviving
    )
    assert stats["primary_count_before_rerank"] == 3
    assert stats["backfill_count_before_rerank"] == result["supplementation"]["accepted_count"] == 2
    assert result["metrics"]["file_recall"] == int(4 in kept)
    assert [h["source"] for h in result["pre_rerank"]["hits"]] == (
        ["codegen"] * 3 + ["lexical_backfill"] * 2
    )


def test_evaluation_does_not_forward_positional_only_options_as_keywords():
    from codesense.search import Hit, SearchResult

    captured = []

    class Adapter:
        def search(self, query, rerank_min_keep=10, /, *, route, limit):
            captured.append(rerank_min_keep)
            return SearchResult(query, [Hit(1, 1, "work", "function", "A.py", 1, 1.0)], route)

    result = _load_script()._evaluate_query(
        Adapter(),
        {"query": "q", "answer": [{"file": "A.py"}]},
        routes=("codegen",),
        limit=20,
        rerank_min_keep=5,
    )["routes"]["codegen"]
    assert "error" not in result
    assert captured == [10]  # Unsupported optional keyword leaves the adapter default intact.
    assert result["metrics"]["file_recall"] == 1


def test_evaluation_report_config_records_thinking_and_rerank_min_keep(tmp_path, monkeypatch):
    from evaluation.viewer.reports import read_evaluation_report

    module = _load_script()
    output = tmp_path / "report.json"
    captured = {}
    monkeypatch.setattr(module, "_read_jsonl", lambda *a: [])
    monkeypatch.setattr(module, "_llm", lambda: None)
    monkeypatch.setattr(module, "OUTPUT", str(output))
    monkeypatch.setattr(module, "RUN_ONLY", False)
    monkeypatch.setattr(module, "START_FROM", False)
    monkeypatch.setattr(module, "RERANK_MIN_KEEP", 5, raising=False)
    # Test forwarding independently of the local experiment's manual settings.
    for stage in ("BRIEF", "CODEGEN", "COMPILER", "JUDGE"):
        monkeypatch.setattr(module, f"{stage}_ENABLE_THINKING", None)
    monkeypatch.setattr(module, "RERANK_ENABLE_THINKING", False, raising=False)
    monkeypatch.setattr(module, "_start_viewer", lambda meta: captured.update(meta))
    assert module.main() == 0
    report = json.loads(output.read_text())
    expected = {"brief": None, "codegen": None, "compiler": None, "judge": None, "rerank": False}
    assert report["config"]["thinking"] == captured["thinking"] == expected
    assert report["config"]["rerank_min_keep"] == captured["rerank_min_keep"] == 5
    meta = read_evaluation_report(output)["meta"]
    assert meta["thinking"] == expected and meta["rerank_min_keep"] == 5


@pytest.mark.parametrize("bad", [-1, True])
def test_evaluation_rejects_invalid_rerank_min_keep_before_reading_input(monkeypatch, bad):
    module = _load_script()
    monkeypatch.setattr(module, "RERANK_MIN_KEEP", bad, raising=False)
    monkeypatch.setattr(module, "_read_jsonl", lambda *a: pytest.fail("read before validation"))
    with pytest.raises(ValueError, match="RERANK_MIN_KEEP"):
        module.main()


def test_evaluation_persists_route_runtime_token_usage():
    from codesense.llm.usage import zero_token_usage
    from codesense.search import SearchResult

    runtime = {"token_usage": zero_token_usage().to_dict()}
    project = SimpleNamespace(
        search=lambda *args, **kwargs: SearchResult("q", route="lexical", runtime=runtime)
    )
    result = _load_script()._evaluate_query(
        project, {"query": "q", "answer": [{"file": "A"}]}, routes=("lexical",), limit=20
    )["routes"]["lexical"]
    assert result["runtime"]["token_usage"]["total_tokens"] == 0
    assert result["runtime"]["wall_elapsed_ms"] >= 0
    assert "wall_elapsed_ms" not in runtime  # Observer fields do not mutate the search result.


@pytest.mark.parametrize("failure", ["search", "score"])
def test_failed_evaluation_retains_known_cost_without_leaking_to_next_route(monkeypatch, failure):
    from codesense.llm.usage import normalize_openai_usage
    from codesense.search import SearchResult

    runtime = {
        "token_usage": normalize_openai_usage(
            {"prompt_tokens": 10, "completion_tokens": 2}
        ).to_dict()
    }
    module = _load_script()

    def run(query, *, route, **kwargs):
        if failure == "score" and route == "codegen":
            return SearchResult(query, route=route, runtime=runtime)
        error = RuntimeError("search failed")
        if route == "codegen":
            error.codesense_runtime = runtime
        raise error

    monkeypatch.setattr(
        module, "_score", lambda *a, **k: (_ for _ in ()).throw(ValueError("score failed"))
    )
    result = module._evaluate_query(
        SimpleNamespace(search=run),
        {"query": "q", "answer": [{"file": "A"}]},
        routes=("codegen", "planned"),
        limit=20,
    )["routes"]
    assert "error" in result["codegen"]
    assert result["codegen"]["runtime"]["token_usage"]["total_tokens"] == 12
    assert result["codegen"]["runtime"]["wall_elapsed_ms"] >= 0
    assert "runtime" not in result["planned"]


@pytest.mark.parametrize("route", ["codegen", "ultra-codegen"])
def test_codegen_primary_metrics_and_hit_sources_are_preserved(route) -> None:
    from codesense.search import CodegenSupplementation, Hit, SearchResult

    module = _load_script()
    first = Hit(1, 1, "run", "method", "A.java", 1, 0.1)
    second = Hit(2, 2, "work", "method", "B.java", 1, 0.9)
    calls = []

    class Project:
        def search(self, query, **kwargs):
            calls.append(kwargs)
            return SearchResult(
                query,
                [first, second],
                route,
                "original",
                supplementation=CodegenSupplementation((first,), True, (2,)),
            )

    result = module._evaluate_query(
        Project(),
        {
            "query": "work",
            "answer": [{"file": "B.java", "functions": ["work"]}],
        },
        routes=(route,),
        limit=20,
        metric_cutoffs=(1, 5, 20),
    )["routes"][route]
    assert calls == [
        {
            "route": route,
            "limit": 20,
            "expansion_margin": module.EXPANSION_MARGIN,
            "rerank_pool_limit": 35,
            "enable_candidate_expansion": module.ENABLE_CANDIDATE_EXPANSION,
            "rerank": module.RERANK,
            "rerank_min_keep": module.RERANK_MIN_KEEP,
            "candidate_pipeline_version": module.CANDIDATE_PIPELINE_VERSION,
            "pool_strategy": module.POOL_STRATEGY,
            "source_root": None,
        }
    ]
    assert result["metrics"]["file_recall"] == 1
    assert result["primary"]["metrics"]["file_recall"] == 0
    assert result["metrics"]["at_k"]["1"]["file_recall"] == 0
    assert result["metrics"]["at_k"]["5"]["file_recall"] == 1
    assert result["retrieval_stats"]["backfill_count"] == 1
    assert result["retrieval_mode"] == route + "_with_lexical_backfill"
    assert result["supplementation"]["relation_verified"] is False
    assert [hit["source"] for hit in result["hits"]] == [route, "lexical_backfill"]
    assert result["script"] == "original" and result["route_fidelity"] is True


@pytest.mark.parametrize("limit,cutoffs", [(20, (50,)), (-1, ())])
@pytest.mark.parametrize("route", ["codegen", "ultra-codegen"])
def test_invalid_budget_fails_before_evaluation_side_effects(
    monkeypatch, limit, cutoffs, route
) -> None:
    module = _load_script()
    module.SEARCH_LIMIT = limit
    module.METRIC_CUTOFFS = cutoffs
    module.ROUTES = (route,)
    monkeypatch.setattr(module, "_read_jsonl", lambda *a: pytest.fail("read benchmark"))
    with pytest.raises(ValueError):
        module.main()


@pytest.mark.parametrize("degraded", [False, True])
def test_evaluate_query_keeps_four_independent_routes(degraded):
    from codesense.search import CodegenSupplementation, Hit, SearchResult

    module, calls = _load_script(), []
    understanding = {
        "status": "failed" if degraded else "completed",
        "elapsed": 5.0,
        "error": "unavailable" if degraded else None,
        "result": None if degraded else {"targets": ["file"]},
    }

    class Project:
        def search(self, query, *, route, limit):
            calls.append(route)
            actual = "codegen" if degraded and route == "ultra-codegen" else route
            hit = Hit(1, 1, "run", "method", "A.java", 1, 0.9)
            return SearchResult(
                query,
                [hit],
                actual,
                "script-" + route,
                elapsed=7.0,
                understanding=understanding if route in {"planned", "ultra-codegen"} else None,
                supplementation=CodegenSupplementation((hit,), False)
                if actual in {"codegen", "ultra-codegen"}
                else None,
            )

    result = module._evaluate_query(
        Project(), {"query": "run", "answer": [{"file": "A.java"}]}, routes=module.ROUTES, limit=20
    )["routes"]
    assert calls == ["lexical", "planned", "codegen", "ultra-codegen"]
    assert list(result) == calls
    assert result["codegen"]["script"] == "script-codegen"
    assert result["planned"]["understanding"] == understanding
    ultra = result["ultra-codegen"]
    assert ultra["understanding"] == understanding and ultra["elapsed"] == 7
    assert ultra["actual_route"] == ("codegen" if degraded else "ultra-codegen")
    assert ultra["route_fidelity"] is (not degraded) and ultra["metrics"]["file_recall"] == 1
    assert ultra["script"] == "script-ultra-codegen"
    assert ultra["retrieval_mode"] == ("codegen" if degraded else "ultra-codegen")
    assert ultra["hits"][0]["source"] == ultra["actual_route"]
    assert result["codegen"]["route_fidelity"] is True


def _load_script() -> ModuleType:
    assert SCRIPT.is_file(), "scripts/evaluation.py must provide the benchmark entry point"
    spec = importlib.util.spec_from_file_location("codesense_evaluation_script", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _query_records() -> list[dict[str, str]]:
    return [
        {"query_id": "trace-a:1", "query": "first"},
        {"query_id": "trace-a:2", "query": "second"},
        {"query_id": "trace-b:1", "query": "third"},
    ]


def test_select_records_keeps_all_queries_when_both_modes_are_disabled() -> None:
    module = _load_script()
    records = _query_records()

    selected = module._select_records(
        records,
        run_only=False,
        query_list=(),
        start_from=False,
        start_id="",
    )

    assert selected == records


def test_select_records_run_only_keeps_requested_ids_in_benchmark_order() -> None:
    module = _load_script()

    selected = module._select_records(
        _query_records(),
        run_only=True,
        query_list=("trace-b:1", "trace-a:1"),
        start_from=False,
        start_id="",
    )

    assert [record["query_id"] for record in selected] == ["trace-a:1", "trace-b:1"]


def test_select_records_start_from_includes_the_start_query_and_suffix() -> None:
    module = _load_script()

    selected = module._select_records(
        _query_records(),
        run_only=False,
        query_list=(),
        start_from=True,
        start_id="trace-a:2",
    )

    assert [record["query_id"] for record in selected] == ["trace-a:2", "trace-b:1"]


def test_select_records_run_only_takes_precedence_over_start_from() -> None:
    module = _load_script()

    selected = module._select_records(
        _query_records(),
        run_only=True,
        query_list=("trace-a:1",),
        start_from=True,
        start_id="trace-a:2",
    )

    assert [record["query_id"] for record in selected] == ["trace-a:1"]


def test_select_records_run_only_rejects_an_empty_query_list() -> None:
    module = _load_script()

    with pytest.raises(ValueError, match="QUERY_LIST"):
        module._select_records(
            _query_records(),
            run_only=True,
            query_list=(),
            start_from=False,
            start_id="",
        )


def test_select_records_start_from_rejects_an_empty_start_id() -> None:
    module = _load_script()

    with pytest.raises(ValueError, match="START_ID"):
        module._select_records(
            _query_records(),
            run_only=False,
            query_list=(),
            start_from=True,
            start_id="",
        )


@pytest.mark.parametrize(
    ("run_only", "query_list", "start_from", "start_id", "missing"),
    [
        (True, ("missing:1",), False, "", "missing:1"),
        (False, (), True, "missing:1", "missing:1"),
    ],
)
def test_select_records_rejects_unknown_query_ids(
    run_only: bool,
    query_list: tuple[str, ...],
    start_from: bool,
    start_id: str,
    missing: str,
) -> None:
    module = _load_script()

    with pytest.raises(ValueError, match=missing):
        module._select_records(
            _query_records(),
            run_only=run_only,
            query_list=query_list,
            start_from=start_from,
            start_id=start_id,
        )


def test_open_project_names_the_index_by_repo_and_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script()
    built: list[tuple[str, object]] = []

    class FakeProject:
        def __init__(self, commit: str) -> None:
            self.index = SimpleNamespace(meta=SimpleNamespace(commit=commit))

        @classmethod
        def open(cls, index_dir: object, *, llm: object = None) -> FakeProject:
            return cls("abc123")

        @classmethod
        def build(cls, root: object, *, index_dir: object, **kwargs: object) -> FakeProject:
            built.append((Path(index_dir).name, kwargs.get("commit")))
            return cls(str(kwargs.get("commit", "")))

    monkeypatch.setattr(module, "Project", FakeProject)
    indexes = tmp_path / "indexes"

    module._open_project("owner/repo", tmp_path, indexes, None, base_commit="abc123")

    assert built == [("owner__repo__abc123", "abc123")]


def test_open_project_reuses_an_index_whose_meta_commit_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script()
    index_dir = tmp_path / "indexes" / "owner__repo__abc123"
    index_dir.mkdir(parents=True)
    (index_dir / "meta.json").write_text("{}", encoding="utf-8")
    calls = {"open": 0, "build": 0}

    class FakeProject:
        def __init__(self, commit: str) -> None:
            self.index = SimpleNamespace(meta=SimpleNamespace(commit=commit))

        @classmethod
        def open(cls, index_dir: object, *, llm: object = None) -> FakeProject:
            calls["open"] += 1
            return cls("abc123")

        @classmethod
        def build(cls, root: object, *, index_dir: object, **kwargs: object) -> FakeProject:
            calls["build"] += 1
            return cls(str(kwargs.get("commit", "")))

    monkeypatch.setattr(module, "Project", FakeProject)

    module._open_project("owner/repo", tmp_path, tmp_path / "indexes", None, base_commit="abc123")

    assert calls == {"open": 1, "build": 0}


def test_open_project_rebuilds_when_the_meta_commit_mismatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script()
    index_dir = tmp_path / "indexes" / "owner__repo__abc123"
    index_dir.mkdir(parents=True)
    (index_dir / "meta.json").write_text("{}", encoding="utf-8")
    calls = {"open": 0, "build": 0}

    class FakeProject:
        def __init__(self, commit: str) -> None:
            self.index = SimpleNamespace(meta=SimpleNamespace(commit=commit))

        @classmethod
        def open(cls, index_dir: object, *, llm: object = None) -> FakeProject:
            calls["open"] += 1
            return cls("stale-commit")

        @classmethod
        def build(cls, root: object, *, index_dir: object, **kwargs: object) -> FakeProject:
            calls["build"] += 1
            return cls(str(kwargs.get("commit", "")))

    monkeypatch.setattr(module, "Project", FakeProject)

    module._open_project("owner/repo", tmp_path, tmp_path / "indexes", None, base_commit="abc123")

    # The directory name promises a commit the artifact does not carry, so it is
    # rebuilt instead of silently scoring against the wrong version.
    assert calls == {"open": 1, "build": 1}


def test_score_reports_file_and_function_metrics_without_test_gold() -> None:
    module = _load_script()
    answers = [
        {"file": "src/main/java/example/Client.java", "functions": ["send(String)"]},
        {"file": "src/main/java/example/Retry.java", "functions": []},
        {"file": "src/test/java/example/ClientTest.java", "functions": ["testSend"]},
    ]
    hits = [
        SimpleNamespace(file="src/main/java/example/Client.java", name="send"),
        SimpleNamespace(file="src/main/java/example/Retry.java", name="Retry"),
        SimpleNamespace(file="src/main/java/example/Other.java", name="send"),
        SimpleNamespace(file="src/main/java/example/Client.java", name="close"),
    ]

    score, labels = module._score(hits, answers, candidate_answers=[], include_test_files=False)

    assert {
        key: value
        for key, value in score.items()
        if key
        not in {
            "query_plus_trace_answer",
            "trace_answer",
            "gold_classes",
            "matched_classes",
            "class_precision",
            "class_recall",
            "class_f1",
        }
    } == {
        "gold_files": [
            "src/main/java/example/Client.java",
            "src/main/java/example/Retry.java",
        ],
        "gold_functions": [{"file": "src/main/java/example/Client.java", "function": "send"}],
        "matched_files": [
            "src/main/java/example/Client.java",
            "src/main/java/example/Retry.java",
        ],
        "matched_functions": [{"file": "src/main/java/example/Client.java", "function": "send"}],
        "observed_file_precision": pytest.approx(2 / 3),
        "file_recall": 1.0,
        "file_f1": pytest.approx(0.8),
        "first_gold_rank": 1,
        "mrr": 1.0,
        "file_mrr": 1.0,
        "function_mrr": 1.0,
        "class_mrr": None,
        "function_precision": 0.25,
        "function_recall": 1.0,
        "function_f1": pytest.approx(0.4),
    }
    assert score["query_plus_trace_answer"]["file_recall"] == 1.0
    assert score["gold_classes"] == []
    assert score["matched_classes"] == []
    assert score["class_precision"] is None
    assert score["class_recall"] is None
    assert score["class_f1"] is None
    assert score["trace_answer"] == {
        "files": [],
        "functions": [],
        "classes": [],
        "matched_files": [],
        "matched_functions": [],
        "matched_classes": [],
        "file_recall": 0.0,
        "function_recall": None,
        "class_recall": None,
    }
    assert labels == ["gold_hit", "gold_hit", "unlabeled_hit", "gold_hit"]


def test_score_excludes_files_and_functions_marked_absent_from_the_revision() -> None:
    module = _load_script()
    answers = [
        {
            "file": "src/Missing.java",
            "functions": ["ghost"],
            "file_exist": False,
            "function_exist": {"ghost": False},
        },
        {
            "file": "src/Present.java",
            "functions": ["existing", "addedLater"],
            "file_exist": True,
            "function_exist": {"existing": True, "addedLater": False},
        },
    ]
    hits = [
        SimpleNamespace(file="src/Present.java", name="existing"),
        SimpleNamespace(file="src/Missing.java", name="ghost"),
    ]

    metrics, labels = module._score(
        hits,
        answers,
        candidate_answers=[],
        include_test_files=False,
    )

    assert metrics["gold_files"] == ["src/Present.java"]
    assert metrics["gold_functions"] == [{"file": "src/Present.java", "function": "existing"}]
    assert metrics["matched_files"] == ["src/Present.java"]
    assert metrics["matched_functions"] == [{"file": "src/Present.java", "function": "existing"}]
    assert labels == ["gold_hit", "unlabeled_hit"]


def test_score_matches_only_class_hits_and_filters_absent_class_gold() -> None:
    module = _load_script()
    answers = [
        {
            "file": "src/A.java",
            "functions": [],
            "classes": ["A", "A", "AddedLater"],
            "class_exist": {"A": True, "AddedLater": False},
        }
    ]
    hits = [
        SimpleNamespace(file="src/A.java", name="A", kind="method"),
        SimpleNamespace(file="src/A.java", name="A", kind="class"),
        SimpleNamespace(file="src/Other.java", name="Other", kind="class"),
        SimpleNamespace(file="src/Candidate.java", name="Candidate", kind="class"),
    ]

    metrics, labels = module._score(
        hits,
        answers,
        candidate_answers=[{"file": "src/Candidate.java", "classes": ["Candidate"]}],
        include_test_files=False,
    )

    assert metrics["gold_classes"] == [{"file": "src/A.java", "class": "A"}]
    assert metrics["matched_classes"] == [{"file": "src/A.java", "class": "A"}]
    assert metrics["class_precision"] == pytest.approx(1 / 3)
    assert metrics["class_recall"] == 1.0
    assert metrics["class_f1"] == pytest.approx(0.5)
    assert metrics["file_recall"] == 1.0
    assert labels == ["gold_hit", "gold_hit", "unlabeled_hit", "candidate_hit"]


def test_score_augments_class_gold_with_trace_answer() -> None:
    module = _load_script()
    hits = [SimpleNamespace(file="src/Trace.java", name="Trace", kind="class")]

    metrics, _ = module._score(
        hits,
        [{"file": "src/Query.java", "classes": ["Query"]}],
        candidate_answers=[],
        trace_answers=[{"file": "src/Trace.java", "classes": ["Trace"]}],
        include_test_files=False,
    )

    assert metrics["class_recall"] == 0.0
    assert metrics["query_plus_trace_answer"]["class_recall"] == 0.5
    assert metrics["trace_answer"]["classes"] == [{"file": "src/Trace.java", "class": "Trace"}]
    assert metrics["trace_answer"]["matched_classes"] == [
        {"file": "src/Trace.java", "class": "Trace"}
    ]


def test_trace_coverage_merges_class_gold_and_matches_class_hits() -> None:
    module = _load_script()
    cases = [
        {
            "repo": "owner/repo",
            "instance_id": "issue",
            "trajectory_id": "trace",
            "evaluation": {
                "trace_answer": [{"file": "src/A.java", "classes": ["A"]}],
                "routes": {
                    "lexical": {
                        "route_fidelity": True,
                        "metrics": {},
                        "hits": [{"file": "src/A.java", "name": "A", "kind": "class"}],
                    }
                },
            },
        }
    ]

    coverage = module._trace_coverage(cases, ("lexical",), include_test_files=False)

    assert coverage[0]["trace_answer"] == [
        {"file": "src/A.java", "functions": [], "classes": ["A"]}
    ]
    assert coverage[0]["routes"]["lexical"]["matched_classes"] == [
        {"file": "src/A.java", "class": "A"}
    ]
    assert coverage[0]["routes"]["lexical"]["class_recall"] == 1.0


def test_summary_averages_class_metrics_and_trace_coverage() -> None:
    module = _load_script()
    cases = [
        {
            "evaluation": {
                "routes": {
                    "lexical": {
                        "route_fidelity": True,
                        "metrics": {
                            "class_precision": 0.5,
                            "class_recall": 1.0,
                            "class_f1": 2 / 3,
                            "query_plus_trace_answer": {
                                "class_precision": 0.25,
                                "class_recall": 0.5,
                                "class_f1": 1 / 3,
                            },
                        },
                    }
                }
            }
        }
    ]
    trace_coverage = [{"routes": {"lexical": {"class_recall": 0.75}}}]

    summary = module._summarize(cases, ("lexical",), trace_coverage=trace_coverage)["lexical"]

    assert summary["class_precision"] == 0.5
    assert summary["class_recall"] == 1.0
    assert summary["class_f1"] == pytest.approx(2 / 3)
    assert summary["query_plus_trace_answer"]["class_f1"] == pytest.approx(1 / 3)
    assert summary["trace_answer_coverage"]["class_recall"] == 0.75


def test_evaluate_query_skips_when_all_primary_files_are_marked_absent() -> None:
    module = _load_script()

    class Project:
        def search(self, *args: object, **kwargs: object) -> object:
            pytest.fail("a query without scoreable primary gold must not run")

    record = {
        "query": "Find missing logic",
        "answer": [
            {
                "file": "src/Missing.java",
                "functions": ["ghost"],
                "file_exist": False,
                "function_exist": {"ghost": False},
            }
        ],
    }

    result = module._evaluate_query(Project(), record, routes=("lexical",), limit=20)

    assert result["skipped"] is True
    assert result["skip_reason"] == "no production-code gold"


def test_score_reports_observed_precision_rank_and_candidate_labels() -> None:
    module = _load_script()
    hits = [
        SimpleNamespace(file="src/Candidate.java", name="Candidate"),
        SimpleNamespace(file="src/Gold.java", name="Gold"),
        SimpleNamespace(file="src/Other.java", name="Other"),
    ]

    metrics, labels = module._score(
        hits,
        answers=[{"file": "src/Gold.java", "functions": []}],
        candidate_answers=[{"file": "src/Candidate.java", "functions": []}],
        include_test_files=False,
    )

    assert metrics["observed_file_precision"] == pytest.approx(1 / 3)
    assert metrics["file_recall"] == 1.0
    assert metrics["file_f1"] == pytest.approx(0.5)
    assert metrics["function_f1"] is None
    assert metrics["first_gold_rank"] == 2
    assert metrics["mrr"] == 0.5
    assert labels == ["candidate_hit", "gold_hit", "unlabeled_hit"]


def test_score_reports_zero_file_f1_when_precision_and_recall_are_zero() -> None:
    module = _load_script()

    metrics, _ = module._score(
        [SimpleNamespace(file="src/Other.java", name="Other")],
        answers=[{"file": "src/Gold.java", "functions": []}],
        candidate_answers=[],
        include_test_files=False,
    )

    assert metrics["observed_file_precision"] == 0.0
    assert metrics["file_recall"] == 0.0
    assert metrics["file_f1"] == 0.0
    assert metrics["function_f1"] is None


def test_score_keeps_query_metrics_and_adds_trace_answer_bonus_metrics() -> None:
    module = _load_script()
    hits = [
        SimpleNamespace(file="src/Query.java", name="queryMethod"),
        SimpleNamespace(file="src/Trace.java", name="traceMethod"),
        SimpleNamespace(file="src/Candidate.java", name="Candidate"),
        SimpleNamespace(file="src/Other.java", name="Other"),
    ]

    metrics, labels = module._score(
        hits,
        answers=[{"file": "src/Query.java", "functions": ["queryMethod"]}],
        candidate_answers=[{"file": "src/Candidate.java", "functions": []}],
        trace_answers=[
            {"file": "src/Query.java", "functions": ["traceOnlyMethod"]},
            {"file": "src/Trace.java", "functions": ["traceMethod"]},
        ],
        include_test_files=False,
    )

    assert metrics["observed_file_precision"] == pytest.approx(1 / 4)
    assert metrics["file_recall"] == 1.0
    assert metrics["file_f1"] == pytest.approx(0.4)
    assert metrics["function_f1"] == pytest.approx(0.4)
    assert metrics["query_plus_trace_answer"]["observed_file_precision"] == pytest.approx(2 / 4)
    assert metrics["query_plus_trace_answer"]["file_recall"] == 1.0
    assert metrics["query_plus_trace_answer"]["file_f1"] == pytest.approx(2 / 3)
    assert metrics["query_plus_trace_answer"]["function_f1"] == pytest.approx(4 / 7)
    assert metrics["trace_answer"] == {
        "files": ["src/Query.java", "src/Trace.java"],
        "functions": [
            {"file": "src/Query.java", "function": "traceOnlyMethod"},
            {"file": "src/Trace.java", "function": "traceMethod"},
        ],
        "classes": [],
        "matched_files": ["src/Query.java", "src/Trace.java"],
        "matched_functions": [{"file": "src/Trace.java", "function": "traceMethod"}],
        "matched_classes": [],
        "file_recall": 1.0,
        "function_recall": 0.5,
        "class_recall": None,
    }
    assert labels == ["gold_hit", "trace_answer_hit", "candidate_hit", "unlabeled_hit"]


def test_evaluate_query_runs_every_route_and_keeps_ranked_hits() -> None:
    module = _load_script()
    calls: list[tuple[str, str, int]] = []

    class Project:
        def search(self, query: str, *, route: str, limit: int) -> object:
            calls.append((query, route, limit))
            return SimpleNamespace(
                route=route,
                script=f"# generated for {route}\nanswer = frag",
                elapsed=0.25,
                notes=[f"used {route}"],
                hits=[
                    SimpleNamespace(
                        rank=1,
                        name="send",
                        kind="method",
                        file="src/main/java/example/Client.java",
                        line=12,
                        score=0.9,
                        why="send@name",
                    )
                ],
            )

    record = {
        "query": "Find the client send method.",
        "source_event_indices": [4],
        "answer": [{"file": "src/main/java/example/Client.java", "functions": ["send"]}],
        "trace_answer": [{"file": "src/main/java/example/Client.java", "functions": ["send"]}],
        "candidate_answers": [{"file": "src/main/java/example/ClientConfig.java", "functions": []}],
    }

    result = module._evaluate_query(
        Project(), record, routes=("lexical", "planned", "codegen"), limit=20
    )

    assert calls == [
        ("Find the client send method.", "lexical", 20),
        ("Find the client send method.", "planned", 20),
        ("Find the client send method.", "codegen", 20),
    ]
    assert result["query"] == "Find the client send method."
    assert result["source_event_indices"] == [4]
    assert result["answer"] == [
        {"file": "src/main/java/example/Client.java", "functions": ["send"]}
    ]
    assert result["routes"]["codegen"]["hits"] == [
        {
            "rank": 1,
            "name": "send",
            "kind": "method",
            "file": "src/main/java/example/Client.java",
            "line": 12,
            "score": 0.9,
            "why": "send@name",
            "container": "",
            "qualified_name": "",
            "language": "",
            "parse_status": "complete",
            "label": "gold_hit",
        }
    ]
    assert result["routes"]["codegen"]["script"] == ("# generated for codegen\nanswer = frag")
    assert result["routes"]["codegen"]["metrics"]["file_recall"] == 1.0
    assert result["candidate_answers"] == [
        {"file": "src/main/java/example/ClientConfig.java", "functions": []}
    ]
    assert result["trace_answer"] == [
        {"file": "src/main/java/example/Client.java", "functions": ["send"]}
    ]
    assert result["routes"]["codegen"]["metrics"]["trace_answer"]["matched_files"] == [
        "src/main/java/example/Client.java"
    ]


def test_evaluate_query_records_wall_elapsed_for_one_search_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    ticks = iter((10.0, 11.5, 20.0, 22.0))
    monkeypatch.setattr(module.time, "perf_counter", lambda: next(ticks))
    calls: list[str] = []

    class Project:
        def search(self, query: str, *, route: str, limit: int) -> object:
            calls.append(route)
            return SimpleNamespace(route=route, elapsed=0.25, notes=[], hits=[])

    record = {"query": "find queue logic", "answer": [{"file": "src/Queue.java"}]}
    result = module._evaluate_query(Project(), record, routes=("lexical", "planned"), limit=20)

    assert calls == ["lexical", "planned"]
    assert result["routes"]["lexical"]["wall_elapsed"] == 1.5
    assert result["routes"]["planned"]["wall_elapsed"] == 2.0
    assert result["routes"]["lexical"]["elapsed"] == 0.25


def test_summary_reports_latency_only_for_completed_queries() -> None:
    module = _load_script()
    cases = [
        {
            "evaluation": {
                "skipped": False,
                "routes": {
                    "codegen": {
                        "metrics": {},
                        "route_fidelity": index != 3,
                        "wall_elapsed": elapsed,
                        "elapsed": elapsed / 2,
                    }
                },
            }
        }
        for index, elapsed in enumerate((1.0, 2.0, 4.0, 8.0))
    ]
    cases.append(
        {
            "evaluation": {
                "skipped": False,
                "routes": {"codegen": {"error": "boom", "wall_elapsed": 100.0}},
            }
        }
    )
    cases.append({"evaluation": {"skipped": True, "routes": {}}})

    summary = module._summarize(cases, ("codegen",))["codegen"]

    assert summary["completed"] == 4
    assert summary["errors"] == 1
    assert summary["latency"]["wall_elapsed"] == {"mean": 3.75, "median": 3.0, "p95": 8.0}
    assert summary["latency"]["search_elapsed"] == {
        "mean": 1.875,
        "median": 1.5,
        "p95": 4.0,
    }
    assert summary["latency"]["faithful_wall_elapsed"] == {
        "mean": 7 / 3,
        "median": 2.0,
        "p95": 4.0,
    }


def test_summary_keeps_fallback_latency_but_excludes_it_from_faithful() -> None:
    module = _load_script()
    cases = [
        {
            "evaluation": {
                "skipped": False,
                "routes": {
                    "codegen": {
                        "actual_route": "lexical",
                        "route_fidelity": False,
                        "metrics": {"file_recall": 1.0},
                        "wall_elapsed": 5.0,
                        "elapsed": 4.0,
                    }
                },
            }
        }
    ]

    summary = module._summarize(cases, ("codegen",))["codegen"]

    assert summary["degraded"] == 1
    assert summary["file_recall"] == 1.0
    assert summary["latency"]["wall_elapsed"]["mean"] == 5.0
    assert summary["latency"]["faithful_wall_elapsed"] == {
        "mean": None,
        "median": None,
        "p95": None,
    }


def test_trace_coverage_includes_fallbacks_in_end_to_end_coverage() -> None:
    module = _load_script()
    trace_answer = [
        {"file": "src/A.java", "functions": ["a"]},
        {"file": "src/B.java", "functions": ["b"]},
    ]
    cases = [
        {
            "query_id": "q1",
            "repo": "owner/repo",
            "instance_id": "issue-1",
            "trajectory_id": "trace-1",
            "evaluation": {
                "trace_answer": trace_answer,
                "skipped": False,
                "routes": {
                    "planned": {
                        "actual_route": "planned",
                        "route_fidelity": True,
                        "metrics": {},
                        "hits": [{"file": "src/A.java", "name": "a"}],
                    },
                    "codegen": {
                        # codegen degraded to lexical but still returned a hit;
                        # end-to-end coverage must not discard it.
                        "actual_route": "lexical",
                        "route_fidelity": False,
                        "metrics": {},
                        "hits": [{"file": "src/B.java", "name": "b"}],
                    },
                },
            },
        },
        {
            "query_id": "q2",
            "repo": "owner/repo",
            "instance_id": "issue-1",
            "trajectory_id": "trace-1",
            "evaluation": {
                "trace_answer": trace_answer,
                "skipped": False,
                "routes": {
                    "planned": {
                        "actual_route": "planned",
                        "route_fidelity": True,
                        "metrics": {},
                        "hits": [{"file": "src/B.java", "name": "b"}],
                    },
                    "codegen": {
                        "actual_route": "codegen",
                        "route_fidelity": True,
                        "metrics": {},
                        "hits": [{"file": "src/A.java", "name": "a"}],
                    },
                },
            },
        },
    ]

    coverage = module._trace_coverage(cases, ("planned", "codegen"), include_test_files=False)

    assert coverage == [
        {
            "repo": "owner/repo",
            "instance_id": "issue-1",
            "trajectory_id": "trace-1",
            "query_count": 2,
            "trace_answer": [
                {"file": "src/A.java", "functions": ["a"], "classes": []},
                {"file": "src/B.java", "functions": ["b"], "classes": []},
            ],
            "routes": {
                "planned": {
                    "completed_queries": 2,
                    "faithful_queries": 2,
                    "matched_files": ["src/A.java", "src/B.java"],
                    "matched_functions": [
                        {"file": "src/A.java", "function": "a"},
                        {"file": "src/B.java", "function": "b"},
                    ],
                    "matched_classes": [],
                    "file_recall": 1.0,
                    "function_recall": 1.0,
                    "class_recall": None,
                },
                "codegen": {
                    "completed_queries": 2,
                    "faithful_queries": 1,
                    "matched_files": ["src/A.java", "src/B.java"],
                    "matched_functions": [
                        {"file": "src/A.java", "function": "a"},
                        {"file": "src/B.java", "function": "b"},
                    ],
                    "matched_classes": [],
                    "file_recall": 1.0,
                    "function_recall": 1.0,
                    "class_recall": None,
                },
            },
        }
    ]

    summary = module._summarize(cases, ("planned", "codegen"), trace_coverage=coverage)
    assert summary["planned"]["trace_answer_coverage"] == {
        "traces": 1,
        "file_recall": 1.0,
        "function_recall": 1.0,
        "class_recall": None,
    }
    assert summary["codegen"]["trace_answer_coverage"] == {
        "traces": 1,
        "file_recall": 1.0,
        "function_recall": 1.0,
        "class_recall": None,
    }


def test_summarize_separates_route_fidelity_from_retrieval_quality() -> None:
    module = _load_script()
    cases = [
        {
            "evaluation": {
                "skipped": False,
                "routes": {"codegen": {"route_fidelity": True, "metrics": {"file_recall": 1.0}}},
            }
        },
        {
            "evaluation": {
                "skipped": False,
                "routes": {
                    # Degraded but still produced hits and metrics.
                    "codegen": {"route_fidelity": False, "metrics": {"file_recall": 0.0}}
                },
            }
        },
        {
            "evaluation": {
                "skipped": False,
                "routes": {"codegen": {"error": "boom", "route_fidelity": False, "hits": []}},
            }
        },
    ]

    summary = module._summarize(cases, ("codegen",))

    assert summary["codegen"]["queries"] == 3
    # Two produced metrics (one faithful, one degraded); one raised.
    assert summary["codegen"]["completed"] == 2
    assert summary["codegen"]["errors"] == 1
    assert summary["codegen"]["degraded"] == 1
    assert summary["codegen"]["route_fidelity"] == 0.5
    # Retrieval quality is averaged over both faithful and degraded results.
    assert summary["codegen"]["file_recall"] == 0.5


def test_summarize_reports_macro_f1_for_query_and_augmented_metrics() -> None:
    module = _load_script()
    cases = [
        {
            "evaluation": {
                "skipped": False,
                "routes": {
                    "lexical": {
                        "route_fidelity": True,
                        "metrics": {
                            "file_f1": 0.4,
                            "function_f1": None,
                            "query_plus_trace_answer": {
                                "file_f1": 0.5,
                                "function_f1": 0.25,
                            },
                        },
                    }
                },
            }
        },
        {
            "evaluation": {
                "skipped": False,
                "routes": {
                    "lexical": {
                        "route_fidelity": True,
                        "metrics": {
                            "file_f1": 0.8,
                            "function_f1": 0.6,
                            "query_plus_trace_answer": {
                                "file_f1": 1.0,
                                "function_f1": 0.75,
                            },
                        },
                    }
                },
            }
        },
    ]

    summary = module._summarize(cases, ("lexical",))["lexical"]

    assert summary["file_f1"] == pytest.approx(0.6)
    assert summary["function_f1"] == pytest.approx(0.6)
    assert summary["query_plus_trace_answer"]["file_f1"] == pytest.approx(0.75)
    assert summary["query_plus_trace_answer"]["function_f1"] == pytest.approx(0.5)


def test_trace_coverage_omits_traces_without_a_final_answer() -> None:
    module = _load_script()
    cases = [
        {
            "query_id": "q1",
            "repo": "owner/repo",
            "trajectory_id": "trace-without-answer",
            "evaluation": {"trace_answer": [], "skipped": False, "routes": {}},
        }
    ]

    assert module._trace_coverage(cases, ("lexical",), include_test_files=False) == []


def test_evaluate_query_keeps_metrics_and_flags_route_fidelity_on_fallback() -> None:
    module = _load_script()

    class Project:
        def search(self, query: str, *, route: str, limit: int) -> object:
            # codegen degrades to lexical, and the lexical fallback still hits gold.
            return SimpleNamespace(
                route="lexical",
                elapsed=0.1,
                notes=["codegen failed; fell back to lexical"],
                script="",
                hits=[
                    SimpleNamespace(
                        rank=1,
                        name="send",
                        kind="method",
                        file="src/main/java/example/Client.java",
                        line=12,
                        score=0.9,
                        why="send@name",
                    )
                ],
            )

    record = {
        "query": "Find the client send method.",
        "source_event_indices": [4],
        "answer": [{"file": "src/main/java/example/Client.java", "functions": ["send"]}],
    }

    result = module._evaluate_query(Project(), record, routes=("codegen",), limit=20)
    codegen = result["routes"]["codegen"]

    # The fallback's real end-to-end quality is preserved, not discarded ...
    assert codegen["actual_route"] == "lexical"
    assert codegen["metrics"]["file_recall"] == 1.0
    # ... and route fidelity is tracked as a separate, explicit dimension.
    assert codegen["route_fidelity"] is False
    assert "error" not in codegen


def test_evaluate_query_marks_a_faithful_route_with_route_fidelity() -> None:
    module = _load_script()

    class Project:
        def search(self, query: str, *, route: str, limit: int) -> object:
            return SimpleNamespace(
                route=route,
                elapsed=0.1,
                notes=[],
                script="",
                hits=[
                    SimpleNamespace(
                        rank=1,
                        name="send",
                        kind="method",
                        file="src/main/java/example/Client.java",
                        line=12,
                        score=0.9,
                        why="send@name",
                    )
                ],
            )

    record = {
        "query": "Find the client send method.",
        "answer": [{"file": "src/main/java/example/Client.java", "functions": ["send"]}],
    }

    result = module._evaluate_query(Project(), record, routes=("codegen",), limit=20)
    codegen = result["routes"]["codegen"]

    assert codegen["route_fidelity"] is True
    assert codegen["metrics"]["file_recall"] == 1.0


def test_evaluate_query_records_error_without_metrics_when_search_raises() -> None:
    module = _load_script()

    class Project:
        def search(self, query: str, *, route: str, limit: int) -> object:
            raise RuntimeError("the model could not interpret the query")

    record = {
        "query": "Find the client send method.",
        "answer": [{"file": "src/main/java/example/Client.java", "functions": ["send"]}],
    }

    result = module._evaluate_query(Project(), record, routes=("planned",), limit=20)
    planned = result["routes"]["planned"]

    assert planned["error"] == "RuntimeError: the model could not interpret the query"
    assert planned["route_fidelity"] is False
    assert planned["hits"] == []
    assert "metrics" not in planned


def test_evaluate_query_keeps_wall_elapsed_when_search_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    ticks = iter((10.0, 12.5))
    monkeypatch.setattr(module.time, "perf_counter", lambda: next(ticks))

    class Project:
        def search(self, query: str, *, route: str, limit: int) -> object:
            raise RuntimeError("model failure")

    record = {"query": "find queue logic", "answer": [{"file": "src/Queue.java"}]}
    result = module._evaluate_query(Project(), record, routes=("codegen",), limit=20)

    assert result["routes"]["codegen"]["error"] == "RuntimeError: model failure"
    assert result["routes"]["codegen"]["wall_elapsed"] == 2.5


def test_gold_problems_flags_globs_and_paths_missing_from_the_checkout(
    tmp_path: Path,
) -> None:
    module = _load_script()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "Real.java").write_text("class Real {}", encoding="utf-8")
    record = {
        "answer": [
            {"file": "src/Real.java", "functions": []},
            {"file": "src/Gone.java", "functions": []},
        ],
        "trace_answer": [{"file": "*.java", "functions": []}],
    }

    problems = module._gold_problems(record, tmp_path)

    assert {"file": "src/Gone.java", "reason": "missing", "field": "answer"} in problems
    assert {"file": "*.java", "reason": "glob", "field": "trace_answer"} in problems
    # An existing, well-formed path is not a problem.
    assert all(problem["file"] != "src/Real.java" for problem in problems)


def test_evaluate_query_skips_when_primary_gold_is_missing_from_the_checkout(
    tmp_path: Path,
) -> None:
    module = _load_script()

    class Project:
        def search(self, query: str, *, route: str, limit: int) -> object:
            raise AssertionError("invalid gold must not reach the search")

    record = {
        "query": "Find the client send method.",
        "answer": [{"file": "src/Gone.java", "functions": ["send"]}],
    }

    result = module._evaluate_query(Project(), record, routes=("lexical",), limit=20, root=tmp_path)

    assert result["skipped"] is True
    assert result["skip_reason"] == "invalid gold path"
    assert result["gold_problems"] == [
        {"file": "src/Gone.java", "reason": "missing", "field": "answer"}
    ]
    assert result["routes"] == {}


def test_evaluate_query_scores_when_only_trace_gold_is_invalid(tmp_path: Path) -> None:
    module = _load_script()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "Real.java").write_text("class Real {}", encoding="utf-8")

    class Project:
        def search(self, query: str, *, route: str, limit: int) -> object:
            return SimpleNamespace(
                route=route,
                elapsed=0.0,
                notes=[],
                script="",
                hits=[
                    SimpleNamespace(
                        rank=1,
                        name="Real",
                        kind="file",
                        file="src/Real.java",
                        line=1,
                        score=1.0,
                        why="real@name",
                    )
                ],
            )

    record = {
        "query": "Find the real logic.",
        "answer": [{"file": "src/Real.java", "functions": []}],
        "trace_answer": [{"file": "*.java", "functions": []}],
    }

    result = module._evaluate_query(Project(), record, routes=("lexical",), limit=20, root=tmp_path)

    # Primary gold is valid, so the case is still scored; the bad trace gold is
    # surfaced for inspection instead of silently deflating a bonus metric.
    assert result["skipped"] is False
    assert result["routes"]["lexical"]["metrics"]["file_recall"] == 1.0
    assert {"file": "*.java", "reason": "glob", "field": "trace_answer"} in result["gold_problems"]


def test_main_applies_run_only_and_streams_selected_query_and_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_script()
    benchmark = tmp_path / "queries.jsonl"
    output = tmp_path / "report.json"
    project_root = tmp_path / "repo"
    project_root.mkdir()
    # The gold must exist in the checkout or the case is (correctly) skipped.
    (project_root / "src").mkdir()
    (project_root / "src" / "Client.java").write_text("class Client {}", encoding="utf-8")
    benchmark.write_text(
        json.dumps(
            {
                "query_id": "query-1",
                "repo": "owner/repo",
                "instance_id": "instance-1",
                "trajectory_id": "trajectory-1",
                "query": "Find the production logic responsible for creating clients.",
                "source_event_indices": [3, 8],
                "answer": [{"file": "src/Client.java", "functions": []}],
                "trace_answer": [{"file": "src/Client.java", "functions": []}],
            }
        )
        + "\n"
        + json.dumps(
            {
                "query_id": "query-2",
                "repo": "owner/repo",
                "instance_id": "instance-1",
                "trajectory_id": "trajectory-1",
                "query": "Find another production code path.",
                "source_event_indices": [9],
                "answer": [{"file": "src/Client.java", "functions": []}],
                "trace_answer": [{"file": "src/Client.java", "functions": []}],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    class Project:
        def search(self, query: str, *, route: str, limit: int) -> object:
            file = "src/Client.java"
            return SimpleNamespace(
                route=route,
                elapsed=0.01,
                notes=[],
                hits=[
                    SimpleNamespace(
                        rank=1,
                        name=Path(file).stem,
                        kind="file",
                        file=file,
                        line=1,
                        score=1.0,
                        why="test",
                    )
                ],
            )

    class Viewer:
        url = "http://127.0.0.1:8765"

        def __init__(self) -> None:
            self.records: list[dict[str, object]] = []
            self.summary: dict[str, object] | None = None
            self.closed = False

        def publish(self, record: dict[str, object]) -> None:
            self.records.append(record)

        def finish(self, summary: dict[str, object]) -> None:
            self.summary = summary

        def close(self) -> None:
            self.closed = True

    viewer = Viewer()
    monkeypatch.setattr(module, "BENCHMARK", str(benchmark))
    monkeypatch.setattr(module, "OUTPUT", str(output))
    monkeypatch.setattr(module, "PROJECT_PATHS", {"owner/repo": str(project_root)})
    monkeypatch.setattr(module, "PROJECTS_DIR", str(tmp_path / "projects"))
    monkeypatch.setattr(module, "INDEXES_DIR", str(tmp_path / "indexes"))
    monkeypatch.setattr(module, "ROUTES", ("lexical",))
    monkeypatch.setattr(module, "RUN_ONLY", True)
    monkeypatch.setattr(module, "QUERY_LIST", ["query-1"])
    monkeypatch.setattr(module, "_llm", lambda: None)
    monkeypatch.setattr(module, "_open_project", lambda *_args, **_kwargs: Project())
    monkeypatch.setattr(module, "_start_viewer", lambda _meta: viewer, raising=False)
    waited_for: list[str] = []
    monkeypatch.setattr(
        module,
        "_wait_for_viewer",
        lambda url: waited_for.append(url),
        raising=False,
    )

    assert module.main() == 0

    report = json.loads(output.read_text(encoding="utf-8"))
    assert [case["query_id"] for case in report["cases"]] == ["query-1"]
    assert report["config"]["selection"] == {
        "run_only": True,
        "query_list": ["query-1"],
        "start_from": False,
        "start_id": "",
    }
    assert [record["key"] for record in viewer.records] == ["1"]
    assert viewer.records[0]["evaluation"] == report["cases"][0]["evaluation"]
    assert viewer.records[0]["evaluation"]["routes"]["lexical"]["metrics"]["file_recall"] == 1.0
    assert report["trace_coverage"][0]["routes"]["lexical"]["file_recall"] == 1.0
    assert viewer.summary == {
        "routes": report["summary"],
        "trace_coverage": report["trace_coverage"],
    }
    assert waited_for == [viewer.url]
    assert viewer.closed is True
    assert viewer.url in capsys.readouterr().out


def test_wait_for_viewer_prints_url_and_stops_on_ctrl_c(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = _load_script()

    class InterruptedEvent:
        def wait(self) -> None:
            raise KeyboardInterrupt

    monkeypatch.setattr(module.threading, "Event", InterruptedEvent)

    module._wait_for_viewer("http://127.0.0.1:8765")

    assert capsys.readouterr().out.splitlines() == [
        "evaluation finished; viewer remains available at http://127.0.0.1:8765",
        "press Ctrl+C to exit",
    ]


def test_load_viewer_type_prefers_repository_package_when_run_from_scripts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    root = SCRIPT.parents[1]
    scripts = root / "scripts"
    remaining_paths = [path for path in sys.path if path not in {str(root), str(scripts)}]
    monkeypatch.setattr(sys, "path", [str(scripts), str(root), *remaining_paths])
    monkeypatch.delitem(sys.modules, "evaluation.viewer.live", raising=False)
    monkeypatch.delitem(sys.modules, "evaluation", raising=False)

    viewer_type = module._load_viewer_type()

    assert viewer_type.__module__ == "evaluation.viewer.live"


def test_viewer_startup_and_publish_failures_do_not_stop_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script()

    class BrokenViewer:
        @classmethod
        def start(cls, **_kwargs: object) -> object:
            raise RuntimeError("viewer startup failed")

    monkeypatch.setattr(module, "VIEWER_ENABLED", True, raising=False)
    monkeypatch.setattr(module, "_load_viewer_type", lambda: BrokenViewer)
    assert module._start_viewer({"routes": ["lexical"]}) is None

    class PublishFailure:
        url = "http://127.0.0.1:8765"

        def __init__(self) -> None:
            self.publish_calls = 0
            self.finished = False
            self.closed = False

        def publish(self, _record: dict[str, object]) -> None:
            self.publish_calls += 1
            raise RuntimeError("browser observer failed")

        def finish(self, _summary: dict[str, object]) -> None:
            self.finished = True

        def close(self) -> None:
            self.closed = True

    benchmark = tmp_path / "queries.jsonl"
    output = tmp_path / "report.json"
    project_root = tmp_path / "repo"
    project_root.mkdir()
    benchmark.write_text(
        "\n".join(
            json.dumps(
                {
                    "query_id": f"query-{number}",
                    "repo": "owner/repo",
                    "query": query,
                    "answer": [{"file": file, "functions": []}],
                }
            )
            for number, query, file in ((1, "one", "A.java"), (2, "two", "B.java"))
        )
        + "\n",
        encoding="utf-8",
    )

    class Project:
        def search(self, _query: str, *, route: str, limit: int) -> object:
            return SimpleNamespace(route=route, elapsed=0.0, notes=[], hits=[])

    viewer = PublishFailure()
    monkeypatch.setattr(module, "BENCHMARK", str(benchmark))
    monkeypatch.setattr(module, "OUTPUT", str(output))
    monkeypatch.setattr(module, "PROJECT_PATHS", {"owner/repo": str(project_root)})
    monkeypatch.setattr(module, "ROUTES", ("lexical",))
    # This temporary benchmark must not inherit manually selected retry queries.
    monkeypatch.setattr(module, "RUN_ONLY", False)
    monkeypatch.setattr(module, "START_FROM", False)
    monkeypatch.setattr(module, "_llm", lambda: None)
    monkeypatch.setattr(module, "_open_project", lambda *_args, **_kwargs: Project())
    monkeypatch.setattr(module, "_start_viewer", lambda _meta: viewer)

    assert module.main() == 0
    assert len(json.loads(output.read_text(encoding="utf-8"))["cases"]) == 2
    assert viewer.publish_calls == 1
    assert viewer.finished is False
    assert viewer.closed is True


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

    assert module.resolve_repo.__module__ == "evaluation.repo_cache"
