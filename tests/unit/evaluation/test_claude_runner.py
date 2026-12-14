"""The baseline shares scoring while distinguishing skipped, failed and empty cases."""

import json
import subprocess
from pathlib import Path

import pytest

from tests.claude_support import git_seed, make_cli


def test_claude_runner_writes_normalized_token_usage_and_session_call_count():
    from evaluation.claude.models import AgentTrace, ClaudeRuntime, CommandResult
    from evaluation.claude.runner import _runtime

    usage = {
        "input_tokens": 120,
        "cache_creation_input_tokens": 25750,
        "cache_read_input_tokens": 322722,
        "output_tokens": 4508,
    }
    transcript = b"\n".join(
        json.dumps(value).encode()
        for value in [
            {"type": "assistant", "message": {"id": "m1", "usage": usage}},
            {"type": "assistant", "message": {"id": "m1", "usage": usage}},
            {"type": "assistant", "message": {"id": "m2", "usage": usage}},
            {"type": "user", "message": {"id": "ignored"}},
        ]
    )
    command = CommandResult((), 0, b"", b"", 1.0, AgentTrace("s", "complete", transcript))
    value = ClaudeRuntime(usage, None, 1000, 900, 8, None, "s", "success", False)
    result = _runtime(value, 1.0, "model", 0.5, command=command)
    assert result["usage"] == usage and result["num_turns"] == 8
    assert result["token_usage"]["llm_calls"] == 2
    assert result["token_usage"]["unique_input_tokens"] == 25870
    assert result["token_usage"]["total_tokens"] == 353100
    assert _runtime(value, 1.0, "model", None)["token_usage"]["llm_calls"] == 8
    assert _runtime(None, None, "model", None)["token_usage"] is None


def test_claude_failure_without_result_retains_known_session_request_count():
    from evaluation.claude.models import AgentTrace, CommandResult
    from evaluation.claude.runner import _runtime

    transcript = b'{"message":{"id":"paid-request","usage":{"input_tokens":10}}}\n'
    command = CommandResult((), -9, b"", b"", 1.0, AgentTrace("s", "complete", transcript))
    result = _runtime(None, 1.0, "model", None, command=command)
    assert result["token_usage"]["llm_calls"] == 1
    assert result["token_usage"]["usage_available"] is False
    assert result["token_usage"]["total_tokens"] is None


@pytest.mark.parametrize(
    "usage,available",
    [({}, False), ({"input_tokens": 10}, False), ({"input_tokens": 0, "output_tokens": 0}, True)],
)
def test_claude_runtime_availability_agrees_with_normalized_usage(usage, available):
    from evaluation.claude.models import ClaudeRuntime
    from evaluation.claude.runner import _runtime

    value = ClaudeRuntime(usage, None, None, None, 1, None, "s", "success", False)
    result = _runtime(value, 1.0, "model", None)
    assert result["usage"] == usage
    assert result["usage_available"] is result["token_usage"]["usage_available"] is available


def setup_runner(tmp_path, monkeypatch, queries=("run", "empty", "error", "badjson")):
    from evaluation.claude import projects
    from evaluation.claude.adapter import ClaudeAdapter
    from evaluation.claude.invocation import ClaudeInvocation
    from evaluation.claude.runner import ClaudeRunner

    seed = tmp_path / "seed"
    commit, _ = git_seed(seed)

    def clone(repo, destination, timeout):
        subprocess.run(
            ["git", "clone", "--no-checkout", str(seed), str(destination)],
            check=True,
            capture_output=True,
            timeout=timeout,
        )

    monkeypatch.setattr(projects, "_clone", clone)
    data = tmp_path / "claude"
    manager = projects.ClaudeProjectManager(
        data_root=data, projects_dir=data / "projects", prepare_timeout=10, lock_timeout=1
    )
    invocation = ClaudeInvocation(
        executable=str(make_cli(tmp_path)),
        model="qwen3.7-plus",
        base_url="https://example.invalid/apps/anthropic",
        api_key="test-secret",
        max_turns=40,
        runtime_root=data / ".runtime",
    )
    adapter = ClaudeAdapter(invocation, expected_version="2.1.289", query_timeout=5)
    runner = ClaudeRunner(
        adapter,
        manager,
        limit=20,
        query_limit=0,
        include_test_files=False,
        metric_cutoffs=(1, 5, 10, 20),
    )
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
    benchmark.write_text("\n".join(json.dumps(row) for row in records))
    return runner, benchmark, data / "outputs/claude-evaluation.json", records


def test_success_empty_failure_and_runtime_share_report_contract(tmp_path, monkeypatch):
    from evaluation.viewer.reports import read_evaluation_report

    runner, benchmark, output, records = setup_runner(tmp_path, monkeypatch)
    report = json.loads(runner.run(benchmark, output).read_text())
    routes = [case["evaluation"]["routes"]["claude-search"] for case in report["cases"]]
    assert routes[0]["metrics"]["function_recall"] == 1
    assert routes[0]["metrics"]["at_k"]["1"]["file_recall"] == 1
    assert routes[1]["metrics"]["file_recall"] == 0
    assert "metrics" not in routes[2]
    assert routes[3]["error_kind"] == "protocol_error"
    assert routes[0]["runtime"]["usage"]["input_tokens"] == 30
    assert routes[0]["runtime"]["duration_api_ms"] == 90
    assert routes[0]["runtime"]["search_elapsed_ms"] == routes[0]["search_elapsed"] * 1000
    assert routes[0]["latency_scope"] == "agent_cli_command"
    assert routes[0]["search_elapsed"] == routes[0]["elapsed"] == routes[0]["wall_elapsed"]
    assert len(report["snapshots"]) == 1
    assert report["sample_ids"] == [row["query_id"] for row in records]
    assert len(read_evaluation_report(output)["records"]) == 4
    assert "test-secret" not in output.read_text()
    assert (output.parent / routes[0]["raw"]["stdout"]).is_file()


@pytest.mark.parametrize("failure", ["score", "save"])
def test_claude_post_search_failures_keep_runtime(tmp_path, monkeypatch, failure):
    import evaluation.claude.runner as module

    runner, benchmark, output, _ = setup_runner(tmp_path, monkeypatch, ("run",))

    def fail(*args, **kwargs):
        raise ValueError("post search failed")

    if failure == "score":
        monkeypatch.setattr(module, "score_query", fail)
    else:
        monkeypatch.setattr(module, "_save_command", fail)
    report = json.loads(runner.run(benchmark, output).read_text())
    row = report["cases"][0]["evaluation"]["routes"]["claude-search"]
    assert "error" in row
    assert row["runtime"]["token_usage"]["usage_available"] is True
    assert row["runtime"]["token_usage"]["total_tokens"] == 52  # 30 input + 10 cached + 12 output.
    assert row["runtime"]["token_usage"]["llm_calls"] > 0


def test_repeated_runs_publish_separate_raw_generations(tmp_path, monkeypatch):
    runner, benchmark, output, records = setup_runner(tmp_path, monkeypatch, ("run", "empty"))
    first = json.loads(runner.run(benchmark, output).read_text())
    first_raw = first["cases"][0]["evaluation"]["routes"]["claude-search"]["raw"]["stdout"]
    benchmark.write_text(json.dumps(records[0]))
    second = json.loads(runner.run(benchmark, output).read_text())
    second_raw = second["cases"][0]["evaluation"]["routes"]["claude-search"]["raw"]["stdout"]
    assert first_raw != second_raw
    assert (output.parent / second_raw).is_file()
    assert len(second["cases"]) == 1


def test_each_executed_query_archives_its_session_and_identity(tmp_path, monkeypatch):
    runner, benchmark, output, records = setup_runner(tmp_path, monkeypatch)
    report = json.loads(runner.run(benchmark, output).read_text())
    sessions = []
    for case in report["cases"]:
        route = case["evaluation"]["routes"]["claude-search"]
        trace = route["agent_trace"]
        assert trace["status"] == "captured"
        assert trace["path"] == route["raw"]["session"]
        rows = [
            json.loads(line) for line in (output.parent / trace["path"]).read_text().splitlines()
        ]
        assert rows[0]["sessionId"] == trace["session_id"]
        assert case["evaluation"]["query"] in rows[0]["message"]["content"]
        command = json.loads((output.parent / route["raw"]["command"]).read_text())
        assert command["agent_trace"]["session_id"] == trace["session_id"]
        sessions.append(trace["session_id"])
    assert len(set(sessions)) == len(records)
    assert report["config"]["save_agent_trace"] is True
    assert not list((runner.projects.data_root / ".runtime").iterdir())


def test_disabled_trace_is_reported_without_creating_session_artifact(tmp_path, monkeypatch):
    runner, benchmark, output, _ = setup_runner(tmp_path, monkeypatch, ("run",))
    runner.adapter.invocation.save_agent_trace = False
    report = json.loads(runner.run(benchmark, output).read_text())
    route = report["cases"][0]["evaluation"]["routes"]["claude-search"]
    assert route["agent_trace"]["status"] == "disabled"
    assert route["agent_trace"]["path"] is None
    assert "session" not in route["raw"]
    assert report["config"]["save_agent_trace"] is False


@pytest.mark.parametrize("query", ["run", "error"])
def test_session_archive_failure_preserves_query_outcome_and_raw(tmp_path, monkeypatch, query):
    runner, benchmark, output, _ = setup_runner(tmp_path, monkeypatch, (query,))
    original_write = Path.write_bytes

    def fail_only_session(path, content):
        if path.name.endswith(".session.jsonl"):
            raise OSError("simulated session archive failure")
        return original_write(path, content)

    monkeypatch.setattr(Path, "write_bytes", fail_only_session)
    report = json.loads(runner.run(benchmark, output).read_text())
    route = report["cases"][0]["evaluation"]["routes"]["claude-search"]
    if query == "run":
        assert route["hits"]
        assert route["metrics"]["function_recall"] == 1
        assert route["runtime"]["usage"]["input_tokens"] == 30
    else:
        assert route["error_kind"] == "command_error"
    assert route["search_elapsed"] is not None
    assert (output.parent / route["raw"]["stdout"]).is_file()
    assert route["agent_trace"]["status"] == "unavailable"
    assert route["agent_trace"]["path"] is None
    assert route["agent_trace"]["error"]
    command = json.loads((output.parent / route["raw"]["command"]).read_text())
    assert command["agent_trace"] == route["agent_trace"]


def test_duplicate_ids_fail_before_downloading_or_searching(tmp_path, monkeypatch):
    runner, benchmark, output, records = setup_runner(tmp_path, monkeypatch)
    records[1]["query_id"] = records[0]["query_id"]
    benchmark.write_text("\n".join(json.dumps(row) for row in records))
    with pytest.raises(ValueError, match="query_id"):
        runner.run(benchmark, output)
    assert not runner.projects.projects_dir.exists()


def test_no_gold_skips_search_and_bad_input_does_not_stop_other_queries(tmp_path, monkeypatch):
    runner, benchmark, output, records = setup_runner(tmp_path, monkeypatch, ("run", "run", "run"))
    records[0]["answer"] = []
    records[1]["base_commit"] = ""
    benchmark.write_text("\n".join(json.dumps(row) for row in records))
    report = json.loads(runner.run(benchmark, output).read_text())
    assert report["cases"][0]["evaluation"]["skipped"]
    error = report["cases"][1]["evaluation"]["routes"]["claude-search"]
    assert error["search_elapsed"] is None
    assert "metrics" not in error
    assert report["summary"]["claude-search"]["completed"] == 1


def test_outputs_boundary_symlink_does_not_escape_baseline(tmp_path, monkeypatch):
    runner, benchmark, output, _ = setup_runner(tmp_path, monkeypatch, ("run",))
    runner.projects.data_root.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    output.parent.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        runner.run(benchmark, output)
    assert not list(outside.iterdir())


def test_cancel_during_preparation_retains_the_current_case(tmp_path, monkeypatch):
    runner, benchmark, output, records = setup_runner(tmp_path, monkeypatch, ("run", "run"))

    def interrupted(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(runner.projects, "prepare", interrupted)
    report = json.loads(runner.run(benchmark, output).read_text())
    assert report["run_status"] == "cancelled"
    assert report["processed_sample_ids"] == [records[0]["query_id"]]
    route = report["cases"][0]["evaluation"]["routes"]["claude-search"]
    assert route["error_kind"] == "cancelled"
    assert route["phase"] == "prepare"
    assert route["search_elapsed"] is None
    assert "metrics" not in route


def test_protocol_warnings_are_preserved_without_failing_the_query(tmp_path, monkeypatch):
    runner, benchmark, output, _ = setup_runner(tmp_path, monkeypatch, ("duplicate",))
    cli = Path(runner.adapter.invocation.executable)
    cli.write_text(
        cli.read_text().replace(
            'if query == "empty":\n    payload["structured_output"]["hits"] = []',
            'if query == "empty":\n'
            '    payload["structured_output"]["hits"] = []\n'
            'if query == "duplicate":\n'
            '    payload["structured_output"]["hits"] *= 2',
        )
    )
    report = json.loads(runner.run(benchmark, output).read_text())
    route = report["cases"][0]["evaluation"]["routes"]["claude-search"]
    assert route["metrics"]["function_recall"] == 1
    assert len(route["hits"]) == 1
    assert route["protocol_warnings"]
    assert any("duplicate" in warning for warning in route["protocol_warnings"])
    assert any("duplicate" in note for note in route["notes"])


def test_runner_rejects_mismatched_project_manager_test_scope_and_records_policy(
    tmp_path, monkeypatch
):
    from evaluation.claude.projects import (
        SOURCE_SCOPE_POLICY_PROD,
        ClaudeProjectManager,
    )
    from evaluation.claude.runner import ClaudeRunner

    runner, benchmark, output, _ = setup_runner(tmp_path, monkeypatch, ("run",))
    report = json.loads(runner.run(benchmark, output).read_text())
    assert report["config"]["source_scope_policy"] == SOURCE_SCOPE_POLICY_PROD
    assert report["snapshots"][0]["source_scope_policy"] == SOURCE_SCOPE_POLICY_PROD
    assert report["snapshots"][0]["include_test_files"] is False
    assert set(report["snapshots"][0]["excluded_file_counts"]) == {"test", "default_excluded"}

    mismatched_projects = ClaudeProjectManager(
        data_root=runner.projects.data_root,
        projects_dir=runner.projects.projects_dir,
        prepare_timeout=10,
        lock_timeout=1,
        include_test_files=True,
    )
    with pytest.raises(ValueError, match="include_test_files"):
        ClaudeRunner(
            runner.adapter,
            mismatched_projects,
            limit=20,
            query_limit=0,
            include_test_files=False,
        )


@pytest.mark.parametrize("line", [2, 3])
def test_python_hit_identity(tmp_path, monkeypatch, line):
    from dataclasses import replace

    from evaluation.claude.models import ClaudeHit

    runner, benchmark, output, rows = setup_runner(tmp_path, monkeypatch, queries=("run",))
    root = tmp_path / "seed"
    (root / "a.py").write_text("class A:\n    @staticmethod\n    def run(): pass\n")
    subprocess.run(["git", "-C", str(root), "add", "a.py"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=test",
            "-c",
            "user.email=a@b.c",
            "commit",
            "-qm",
            "py",
        ],
        check=True,
    )
    rows[0].update(
        base_commit=subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
        ).strip(),
        answer=[{"file": "a.py", "functions": ["A.run"]}],
    )
    benchmark.write_text(json.dumps(rows[0]))
    search = runner.adapter.search
    monkeypatch.setattr(
        runner.adapter,
        "search",
        lambda *args: replace(
            search(*args), hits=(ClaudeHit(1, "a.py", "run", "method", line, None, "why"),)
        ),
    )
    route = json.loads(runner.run(benchmark, output).read_text())["cases"][0]["evaluation"][
        "routes"
    ]["claude-search"]
    assert route["metrics"]["function_recall"] == 1
    assert route["hits"][0]["qualified_name"] == "A.run"
    assert route["hits"][0]["identity_resolution"]["source_verified"]
    assert route["identity_resolution_stats"]["resolved_count"] == 1
