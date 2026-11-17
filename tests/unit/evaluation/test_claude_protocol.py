"""Catch malformed results and fabricated runtime statistics at the CLI boundary."""

import json

import pytest

from tests.claude_support import command, envelope, make_source


def test_hits_and_runtime_preserve_the_cli_envelope(tmp_path):
    from evaluation.claude.protocol import parse_result

    root = make_source(tmp_path)
    payload = envelope()
    hits, runtime = parse_result(command(payload), root=root, limit=20)
    assert [(hit.rank, hit.name, hit.line) for hit in hits] == [(1, "run", 2)]
    assert runtime.usage == payload["usage"]
    assert runtime.model_usage == payload["modelUsage"]
    assert runtime.duration_ms == 120
    assert runtime.duration_api_ms == 90


def test_empty_hits_and_missing_usage_are_not_failures(tmp_path):
    from evaluation.claude.protocol import parse_result

    payload = envelope([])
    for key in ("usage", "modelUsage", "duration_ms", "duration_api_ms", "num_turns"):
        payload.pop(key)
    hits, runtime = parse_result(command(payload), root=tmp_path, limit=20)
    assert hits == ()
    assert runtime.usage is None
    assert runtime.duration_ms is None


@pytest.mark.parametrize(
    "change",
    [
        {"file": "../secret"},
        {"file": "/etc/passwd"},
        {"file": "missing.java"},
        {"line": True},
        {"line": 0},
        {"end_line": 9},
        {"kind": "unknown"},
        {"name": ""},
        {"why": ""},
        {"extra": "invalid"},
    ],
)
def test_bad_hit_fails_the_entire_query(tmp_path, change):
    from evaluation.claude.models import ClaudeError
    from evaluation.claude.protocol import parse_result

    root = make_source(tmp_path)
    payload = envelope()
    payload["structured_output"]["hits"][0].update(change)
    with pytest.raises(ClaudeError, match=".") as error:
        parse_result(command(payload), root=root, limit=20)
    assert error.value.kind == "protocol_error"
    assert error.value.command is not None


@pytest.mark.parametrize("mode", ["missing", "duplicate", "over_limit", "error", "budget", "web"])
def test_invalid_envelopes_are_classified(tmp_path, mode):
    from evaluation.claude.models import ClaudeError
    from evaluation.claude.protocol import parse_result

    root = make_source(tmp_path)
    payload = envelope()
    expected = "protocol_error"
    if mode == "missing":
        payload.pop("structured_output")
    elif mode in ("duplicate", "over_limit"):
        payload["structured_output"]["hits"] *= 2
    elif mode == "error":
        payload.update(is_error=True, subtype="error_during_execution")
        expected = "command_error"
    elif mode == "budget":
        payload.update(is_error=True, subtype="error_max_turns")
        expected = "budget_exceeded"
    else:
        payload["usage"]["server_tool_use"] = {"web_search_requests": 1}
        expected = "isolation_error"
    with pytest.raises(ClaudeError) as error:
        parse_result(command(payload), root=root, limit=1 if mode == "over_limit" else 20)
    assert error.value.kind == expected


def test_symlink_outside_project_is_rejected(tmp_path):
    from evaluation.claude.models import ClaudeError
    from evaluation.claude.protocol import parse_result

    root = make_source(tmp_path / "project")
    (tmp_path / "external").write_text("secret")
    (root / "src/A.java").unlink()
    (root / "src/A.java").symlink_to(tmp_path / "external")
    with pytest.raises(ClaudeError):
        parse_result(command(envelope()), root=root, limit=20)


def test_prompt_and_schema_do_not_accept_gold_or_generate_runtime_fields():
    from evaluation.claude.protocol import build_hit_schema, build_prompt

    query = "Find state updates -- '状态'"
    prompt = build_prompt(query, limit=20)
    assert query in prompt
    schema = build_hit_schema(limit=20)
    assert schema["properties"]["hits"]["maxItems"] == 20
    assert set(schema["properties"]) == {"hits"}
    assert "usage" not in json.dumps(schema)
