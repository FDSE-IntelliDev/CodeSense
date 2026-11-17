"""The CLI command must not inherit personal model, memory or provider settings."""

import json

import pytest

from tests.claude_support import make_source


def test_explicit_environment_memory_and_denylist(tmp_path, monkeypatch):
    from evaluation.claude.invocation import ClaudeInvocation

    root = make_source(tmp_path / "project")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "old-token")
    monkeypatch.setenv("ANTHROPIC_MODEL", "wrong-model")
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_AUTO_MEMORY", "0")
    invocation = ClaudeInvocation(
        executable="claude",
        model="qwen3.7-plus",
        base_url="https://example.invalid/apps/anthropic",
        api_key="test-secret",
        max_turns=40,
        runtime_root=tmp_path / "runtime",
    )
    with invocation.open(root, "query", {"type": "object"}) as first:
        first_dir = first.runtime_dir
        args = first.argv
        assert args[args.index("--model") + 1] == "qwen3.7-plus"
        assert "--tools" not in args and "--allowedTools" not in args
        assert args[args.index("--disallowedTools") + 1] == (
            "WebSearch,WebFetch,Bash,PowerShell,Agent,Task,mcp__*,Edit,Write,NotebookEdit"
        )
        assert json.loads(args[args.index("--settings") + 1]) == {
            "autoMemoryEnabled": False,
            "permissions": {"blockReadsOutsideWorkingDirectories": True},
        }
        assert first.env["ANTHROPIC_API_KEY"] == "test-secret"
        assert first.env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
        assert "ANTHROPIC_AUTH_TOKEN" not in first.env
        assert "ANTHROPIC_MODEL" not in first.env
        assert "test-secret" not in repr(first)
        assert "test-secret" not in repr(invocation)
        assert first.cwd == root.resolve()
        assert first.stdin == b"query"
        assert "--no-session-persistence" not in args
        assert args[args.index("--session-id") + 1] == first.session_id
    assert not first_dir.exists()
    with invocation.open(root, "query-2", {}) as second:
        assert second.runtime_dir != first_dir
        assert second.session_id != first.session_id
    assert __import__("os").environ["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "0"


def test_trace_can_be_disabled_without_enabling_memory(tmp_path):
    from evaluation.claude.invocation import ClaudeInvocation

    invocation = ClaudeInvocation(
        executable="claude",
        model="qwen3.7-plus",
        base_url="https://example.invalid/apps/anthropic",
        api_key="test-secret",
        max_turns=40,
        runtime_root=tmp_path / "runtime",
        save_agent_trace=False,
    )
    with invocation.open(make_source(tmp_path / "project"), "query", {}) as spec:
        assert "--no-session-persistence" in spec.argv
        assert spec.env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"


@pytest.mark.parametrize("url", ["", "not-a-url", "https://key@example.com", "file:///tmp/a"])
def test_invalid_base_url_is_rejected_without_creating_runtime(tmp_path, url):
    from evaluation.claude.invocation import ClaudeInvocation

    with pytest.raises(ValueError):
        ClaudeInvocation(
            executable="claude",
            model="qwen3.7-plus",
            base_url=url,
            api_key="test",
            max_turns=40,
            runtime_root=tmp_path / "runtime",
        )
    assert not (tmp_path / "runtime").exists()
