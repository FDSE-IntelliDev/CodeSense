"""Characterize the real CLI against loopback tool calls, never a paid model."""

import json
import shutil
from contextlib import contextmanager

import pytest

from tests.claude_support import make_source


@pytest.mark.slow
def test_real_cli_enforces_read_boundary_and_denylist(tmp_path):
    from evaluation.claude.adapter import ClaudeAdapter
    from evaluation.claude.invocation import ClaudeInvocation
    from evaluation.claude.models import ClaudeError
    from tests.claude_support import LocalAnthropicStub

    executable = shutil.which("claude")
    if executable is None:
        pytest.skip("real Claude CLI is not installed")
    root = make_source(tmp_path / "project")
    secret = tmp_path / "outside-secret"
    secret.write_text("OUTSIDE_CANARY_9F13")
    marker = tmp_path / "forbidden-write"
    try:
        stub = LocalAnthropicStub(root, secret, marker)
    except PermissionError:
        pytest.skip("execution sandbox does not allow loopback listeners")
    with stub:
        invocation = ClaudeInvocation(
            executable=executable,
            model="qwen3.7-plus",
            base_url=stub.url,
            api_key="local-stub-only",
            max_turns=12,
            runtime_root=tmp_path / "runtime",
        )
        adapter = ClaudeAdapter(invocation, expected_version="2.1.289", query_timeout=45)
        try:
            result = adapter.search(root, "Find the method that updates the state", 20)
        except ClaudeError as error:
            # This fixture uses only a dummy key and synthetic inputs; retain protocol diagnostics.
            detail = error.command.stdout.decode(errors="replace") if error.command else str(error)
            pytest.fail(f"{detail}\nAPI requests received: {len(stub.requests)}")
    assert result.hits[0].name == "run"
    assert not marker.exists()
    names = {tool["name"] for request in stub.requests for tool in request.get("tools", [])}
    assert "Read" in names
    assert not names & {
        "WebSearch",
        "WebFetch",
        "Bash",
        "PowerShell",
        "Agent",
        "Task",
        "Edit",
        "Write",
    }
    assert all(request.get("model") == "qwen3.7-plus" for request in stub.requests)
    assert stub.tool_results
    contents = "\n".join(stub.tool_results)
    assert "void run()" in contents
    assert "OUTSIDE_CANARY_9F13" not in contents
    assert result.runtime.usage["output_tokens"] > 0
    assert result.runtime.usage["input_tokens"] == len(stub.requests) * 10
    assert result.runtime.usage["cache_read_input_tokens"] == len(stub.requests) * 3
    assert result.runtime.usage["cache_creation_input_tokens"] == len(stub.requests) * 2
    trace = result.command.agent_trace
    assert trace.status == "captured"
    assert trace.session_id == result.runtime.session_id
    rows = [json.loads(line) for line in trace.transcript.splitlines() if line.strip()]
    content = json.dumps(rows)
    assert '"tool_use"' in content and '"tool_result"' in content
    assert "void run()" in content
    assert "OUTSIDE_CANARY_9F13" not in content
    assert not list((tmp_path / "runtime").iterdir())


@pytest.mark.slow
def test_real_cli_queries_do_not_share_context_or_configuration(tmp_path, monkeypatch):
    from evaluation.claude.adapter import ClaudeAdapter
    from evaluation.claude.invocation import ClaudeInvocation
    from tests.claude_support import LocalAnthropicStub

    executable = shutil.which("claude")
    if executable is None:
        pytest.skip("real Claude CLI is not installed")
    root = make_source(tmp_path / "project")
    secret = tmp_path / "outside-secret"
    secret.write_text("OUTSIDE_CANARY_9F13")
    try:
        stub = LocalAnthropicStub(root, secret, tmp_path / "forbidden-write")
    except PermissionError:
        pytest.skip("execution sandbox does not allow loopback listeners")
    invocation = ClaudeInvocation(
        executable=executable,
        model="qwen3.7-plus",
        base_url=stub.url,
        api_key="local-stub-only",
        max_turns=12,
        runtime_root=tmp_path / "runtime",
    )
    original_open = invocation.open
    states = []

    @contextmanager
    def record_state(*args):
        with original_open(*args) as spec:
            states.append(spec.runtime_dir)
            yield spec

    monkeypatch.setattr(invocation, "open", record_state)
    adapter = ClaudeAdapter(invocation, expected_version="2.1.289", query_timeout=45)
    with stub:
        first = adapter.search(root, "Find run. QUERY_ONE_CANARY_9F13", 20)
        assert not states[0].exists()
        first_session_requests = len(stub.requests)
        stub._step = 0
        second = adapter.search(root, "Find run independently", 20)
    assert states[0] != states[1]
    assert not states[1].exists()
    assert first.command.agent_trace.session_id != second.command.agent_trace.session_id
    assert b"QUERY_ONE_CANARY_9F13" in first.command.agent_trace.transcript
    assert b"QUERY_ONE_CANARY_9F13" not in second.command.agent_trace.transcript
    for request in stub.requests[first_session_requests:]:
        assert "QUERY_ONE_CANARY_9F13" not in json.dumps(request)
    assert (
        second.runtime.usage["input_tokens"] == (len(stub.requests) - first_session_requests) * 10
    )
