"""Capture real pipes, preserve timing evidence and reap timed-out process groups."""

import json
import os
import time

import pytest

from tests.claude_support import make_cli, make_source


def make_adapter(tmp_path, *, timeout=5, version="2.1.289"):
    from evaluation.claude.adapter import ClaudeAdapter
    from evaluation.claude.invocation import ClaudeInvocation

    invocation = ClaudeInvocation(
        executable=str(make_cli(tmp_path)),
        model="qwen3.7-plus",
        base_url="https://example.invalid/apps/anthropic",
        api_key="test-secret",
        max_turns=40,
        runtime_root=tmp_path / "runtime",
    )
    return ClaudeAdapter(invocation, expected_version=version, query_timeout=timeout)


def test_search_runs_in_source_with_stdin_and_fresh_runtime(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path)
    root = make_source(tmp_path / "project")
    calls = tmp_path / "calls.jsonl"
    monkeypatch.setenv("CLAUDE_TEST_CALLS", str(calls))
    assert adapter.check_version() == "2.1.289"
    one = adapter.search(root, "run", 20)
    two = adapter.search(root, "empty", 20)
    records = [json.loads(line) for line in calls.read_text().splitlines()]
    assert records[0]["cwd"] == str(root.resolve())
    assert records[0]["stdin"].endswith("Query:\nrun")
    assert records[0]["config"] != records[1]["config"]
    assert records[0]["memory"] == "1"
    assert len(one.hits) == 1 and two.hits == ()
    assert one.command.stderr == b"diagnostic\n"
    assert one.search_elapsed == one.command.elapsed
    assert not list((tmp_path / "runtime").iterdir())


def test_query_session_is_captured_before_runtime_cleanup(tmp_path):
    adapter = make_adapter(tmp_path)
    root = make_source(tmp_path / "project")
    first = adapter.search(root, "first marker", 20)
    second = adapter.search(root, "second marker", 20)
    one, two = first.command.agent_trace, second.command.agent_trace
    assert one.status == two.status == "captured"
    assert one.session_id != two.session_id
    assert b"first marker" in one.transcript
    assert b"first marker" not in two.transcript
    assert b"second marker" in two.transcript
    assert not list((tmp_path / "runtime").iterdir())


@pytest.mark.parametrize("mode", ["missing", "symlink"])
def test_unavailable_session_does_not_hide_answer_or_copy_outside(tmp_path, monkeypatch, mode):
    outside = tmp_path / "outside.jsonl"
    outside.write_text("OUTSIDE_TRACE_SECRET")
    monkeypatch.setenv("CLAUDE_TEST_TRACE_MODE", mode)
    monkeypatch.setenv("CLAUDE_TEST_TRACE_OUTSIDE", str(outside))
    result = make_adapter(tmp_path).search(make_source(tmp_path / "project"), "run", 20)
    trace = result.command.agent_trace
    assert result.hits
    assert trace.status == "unavailable"
    assert trace.transcript is None
    assert trace.error


def test_version_mismatch_does_not_start_a_query(tmp_path):
    from evaluation.claude.models import ClaudeError

    adapter = make_adapter(tmp_path, version="0.0.0")
    with pytest.raises(ClaudeError) as error:
        adapter.check_version()
    assert error.value.kind == "version_mismatch"


def test_timeout_keeps_partial_output_and_kills_child(tmp_path, monkeypatch):
    from evaluation.claude.models import ClaudeError

    adapter = make_adapter(tmp_path, timeout=1.5)
    root = make_source(tmp_path / "project")
    pid_file = tmp_path / "child.pid"
    monkeypatch.setenv("CLAUDE_TEST_CHILD_PID", str(pid_file))
    with pytest.raises(ClaudeError) as error:
        adapter.search(root, "wait", 20)
    assert error.value.kind == "timeout"
    assert b"partial" in error.value.command.stdout
    assert error.value.command.agent_trace.status == "captured"
    assert b"wait" in error.value.command.agent_trace.transcript
    pid = int(pid_file.read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.02)
    else:
        pytest.fail("CLI child is still running")
    assert not list((tmp_path / "runtime").iterdir())


@pytest.mark.parametrize("query,kind", [("badjson", "protocol_error"), ("error", "command_error")])
def test_failures_keep_raw_command_evidence(tmp_path, query, kind):
    from evaluation.claude.models import ClaudeError

    adapter = make_adapter(tmp_path)
    with pytest.raises(ClaudeError) as error:
        adapter.search(make_source(tmp_path / "project"), query, 20)
    assert error.value.kind == kind
    assert error.value.command.stdout
    assert error.value.command.agent_trace.status == "captured"
