"""End-to-end baseline reports use the same gold and only native command time."""

import json

import pytest

from tests.codegraph_support import make_cli, make_git_checkout


def test_codegraph_success_and_empty_search_record_explicit_zero_usage(tmp_path):
    runner, benchmark, output, _ = _setup(tmp_path, ["run", "empty"])
    report = json.loads(runner.run(benchmark, output).read_text())
    for case in report["cases"]:
        runtime = case["evaluation"]["routes"][runner.ROUTE]["runtime"]
        assert runtime["token_usage"]["protocol"] == "none"
        assert runtime["token_usage"]["total_tokens"] == runtime["token_usage"]["llm_calls"] == 0
        assert runtime["search_elapsed_ms"] >= 0


def _setup(tmp_path, queries, *, metric_cutoffs=()):
    from evaluation.codegraph.adapter import CodeGraphAdapter
    from evaluation.codegraph.index import CodeGraphIndexManager
    from evaluation.codegraph.runner import CodeGraphRunner

    data = tmp_path / "codegraph"
    commit, root = make_git_checkout(data)
    records = [
        {
            "query_id": f"../q-{i}",
            "repo": "example/demo",
            "base_commit": commit,
            "query": query,
            "answer": [{"file": "src/A.java", "functions": ["run"]}],
        }
        for i, query in enumerate(queries)
    ]
    benchmark = tmp_path / "queries.jsonl"
    benchmark.write_text("\n".join(json.dumps(item) for item in records))
    adapter = CodeGraphAdapter(str(make_cli(tmp_path)), query_timeout=2, index_timeout=2)
    manager = CodeGraphIndexManager(
        adapter, data_root=data, projects_dir=data / "projects", expected_version="1.2.3"
    )
    runner = CodeGraphRunner(
        adapter,
        manager,
        limit=20,
        query_limit=0,
        include_test_files=False,
        rebuild_index=False,
        metric_cutoffs=metric_cutoffs,
    )
    return runner, benchmark, data / "outputs/run", records


def test_multi_k_scores_one_native_search_without_extra_calls(tmp_path, monkeypatch) -> None:
    runner, benchmark, output, _ = _setup(tmp_path, ["run"], metric_cutoffs=(1, 5, 20))
    calls = tmp_path / "calls"
    monkeypatch.setenv("CG_CALLS", str(calls))
    report = json.loads(runner.run(benchmark, output).read_text())
    route = report["cases"][0]["evaluation"]["routes"][runner.ROUTE]
    assert route["metrics"]["at_k"]["1"]["file_recall"] == 1
    assert route["retrieval_stats"]["returned_count"] == 1
    assert report["config"]["metric_cutoffs"] == [1, 5, 20]
    assert sum(json.loads(line)[0] == "query" for line in calls.read_text().splitlines()) == 1


def test_report_contains_success_empty_failure_and_native_evidence(tmp_path, monkeypatch) -> None:
    from evaluation.viewer.reports import read_evaluation_report

    runner, benchmark, output, records = _setup(tmp_path, ["run", "empty", "error", "badjson"])
    calls = tmp_path / "calls"
    monkeypatch.setenv("CG_CALLS", str(calls))
    report_path = runner.run(benchmark, output, report_name="custom.json")
    assert report_path == output / "custom.json"
    report = json.loads(report_path.read_text())
    summary = report["summary"]["codegraph-search"]
    assert summary["completed"] == 2
    assert summary["errors"] == 2
    assert summary["zero_hits"] == 1
    routes = [case["evaluation"]["routes"]["codegraph-search"] for case in report["cases"]]
    assert routes[0]["metrics"]["function_recall"] == 1.0
    assert routes[1]["metrics"]["file_recall"] == 0.0
    assert "metrics" not in routes[2]
    assert routes[3]["error_kind"] == "protocol_error"
    assert routes[0]["search_elapsed"] == routes[0]["elapsed"] == routes[0]["wall_elapsed"]
    assert routes[0]["latency_scope"] == "cli_command"
    assert (output / routes[0]["raw"]["stdout"]).read_bytes().startswith(b"[")
    assert report["sample_ids"] == [item["query_id"] for item in records]
    invocations = [json.loads(line)[0] for line in calls.read_text().splitlines()]
    assert invocations.count("init") == 1
    assert invocations.count("query") == 4
    assert len(read_evaluation_report(report_path)["records"]) == 4


def test_input_error_continues_and_no_gold_is_skipped(tmp_path) -> None:
    runner, benchmark, output, records = _setup(tmp_path, ["run", "run", "run"])
    records[0]["base_commit"] = ""
    records[1]["answer"] = []
    benchmark.write_text("\n".join(json.dumps(item) for item in records))
    report = json.loads(runner.run(benchmark, output).read_text())
    assert report["cases"][0]["evaluation"]["routes"]["codegraph-search"]["search_elapsed"] is None
    assert report["cases"][1]["evaluation"]["skipped"]
    assert report["summary"]["codegraph-search"]["completed"] == 1


@pytest.mark.parametrize("value", [None, 7, "invalid", [None, "invalid"]])
def test_optional_gold_normalizes_like_existing_evaluator(tmp_path, value) -> None:
    runner, benchmark, output, records = _setup(tmp_path, ["run", "run"])
    records[0].update(trace_answer=value, candidate_answers=value)
    benchmark.write_text("\n".join(json.dumps(item) for item in records))
    report = json.loads(runner.run(benchmark, output).read_text())
    assert report["summary"]["codegraph-search"]["completed"] == 2
    assert report["cases"][0]["evaluation"]["trace_answer"] == []
    assert report["cases"][0]["evaluation"]["candidate_answers"] == []


def test_cancel_saves_completed_partial_report(tmp_path, monkeypatch) -> None:
    from evaluation.codegraph.models import CodeGraphError, CommandResult

    runner, benchmark, output, _ = _setup(tmp_path, ["run", "stop", "never"])
    original = runner.adapter.search

    def search(root, query, limit):
        if query == "stop":
            raise CodeGraphError(
                "cancelled", "interrupted", command=CommandResult((), -9, b"", b"", 0.2)
            )
        return original(root, query, limit)

    monkeypatch.setattr(runner.adapter, "search", search)
    report = json.loads(runner.run(benchmark, output).read_text())
    assert report["run_status"] == "cancelled"
    assert len(report["cases"]) == 2
    assert report["summary"]["codegraph-search"]["completed"] == 1


def test_external_output_and_duplicate_ids_fail_before_search(tmp_path) -> None:
    runner, benchmark, output, records = _setup(tmp_path, ["run", "run"])
    with pytest.raises(ValueError):
        runner.run(benchmark, tmp_path / "external")
    records[1]["query_id"] = records[0]["query_id"]
    benchmark.write_text("\n".join(json.dumps(item) for item in records))
    with pytest.raises(ValueError, match="query_id"):
        runner.run(benchmark, output)
