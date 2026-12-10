"""Catch malformed results and fabricated runtime statistics at the CLI boundary."""

import json

import pytest

from tests.claude_support import command, envelope, make_source


def test_hits_and_runtime_preserve_the_cli_envelope(tmp_path):
    from evaluation.claude.protocol import parse_result

    root = make_source(tmp_path)
    payload = envelope()
    hits, runtime = parse_result(command(payload), root=root, limit=20)
    assert [(hit.rank, hit.name, hit.line, hit.end_line) for hit in hits] == [(1, "run", 2, None)]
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
        {"line": 9},
        {"end_line": True},
        {"end_line": 0},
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


@pytest.mark.parametrize("mode", ["missing", "over_limit", "error", "budget", "web"])
def test_invalid_envelopes_are_classified(tmp_path, mode):
    from evaluation.claude.models import ClaudeError
    from evaluation.claude.protocol import parse_result

    root = make_source(tmp_path)
    payload = envelope()
    expected = "protocol_error"
    if mode == "missing":
        payload.pop("structured_output")
    elif mode == "over_limit":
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


@pytest.mark.parametrize("kind", ["variable", "field"])
def test_variable_and_field_kinds_are_accepted(tmp_path, kind):
    from evaluation.claude.protocol import parse_result_with_warnings

    root = make_source(tmp_path)
    payload = envelope(
        [{"file": "src/A.java", "name": "MAX_RETRIES", "kind": kind, "line": 1, "why": "Config."}]
    )
    hits, _, warnings = parse_result_with_warnings(command(payload), root=root, limit=20)
    assert [(h.rank, h.kind, h.name, h.line, h.end_line) for h in hits] == [
        (1, kind, "MAX_RETRIES", 1, None)
    ]
    assert warnings == ()


def test_legacy_end_line_normalization_and_warnings(tmp_path):
    from evaluation.claude.protocol import parse_result_with_warnings

    root = make_source(tmp_path)  # 3 lines, ends with '\n'
    payload = envelope(
        [
            {
                "file": "src/A.java",
                "name": "A",
                "kind": "class",
                "line": 1,
                "end_line": 3,
                "why": "Exact bounds.",
            },
            {
                "file": "src/A.java",
                "name": "run",
                "kind": "method",
                "line": 2,
                "end_line": 4,  # Claude Read tool EOF trailing newline (+1)
                "why": "EOF +1 from Read tool.",
            },
            {
                "file": "src/A.java",
                "name": "inverted",
                "kind": "function",
                "line": 3,
                "end_line": 1,
                "why": "Inverted end_line.",
            },
            {
                "file": "src/A.java",
                "name": "guessed",
                "kind": "function",
                "line": 2,
                "end_line": 99,
                "why": "Out of bounds end_line.",
            },
        ]
    )
    hits, _, warnings = parse_result_with_warnings(command(payload), root=root, limit=20)
    assert [(h.name, h.line, h.end_line) for h in hits] == [
        ("A", 1, 3),
        ("run", 2, 3),
        ("inverted", 3, None),
        ("guessed", 2, None),
    ]
    assert len(warnings) == 3
    assert "clamped EOF end_line 4 to 3" in warnings[0]
    assert "dropped invalid end_line 1" in warnings[1]
    assert "dropped invalid end_line 99" in warnings[2]


def test_file_hit_nonempty_name_is_cleared_with_warning(tmp_path):
    from evaluation.claude.protocol import parse_result_with_warnings

    root = make_source(tmp_path)
    payload = envelope(
        [
            {
                "file": "src/A.java",
                "name": "A.java",
                "kind": "file",
                "line": 1,
                "why": "Relevant file.",
            }
        ]
    )
    hits, _, warnings = parse_result_with_warnings(command(payload), root=root, limit=20)
    assert [(h.rank, h.kind, h.name, h.line) for h in hits] == [(1, "file", "", 1)]
    assert len(warnings) == 1
    assert "cleared non-empty name" in warnings[0]


def test_duplicate_hits_are_deduplicated_preserving_first_rank_with_warning(tmp_path):
    from evaluation.claude.protocol import parse_result_with_warnings

    root = make_source(tmp_path)
    payload = envelope(
        [
            {"file": "src/A.java", "name": "A", "kind": "class", "line": 1, "why": "First."},
            {"file": "src/A.java", "name": "A", "kind": "class", "line": 1, "why": "Duplicate."},
            {"file": "src/A.java", "name": "run", "kind": "method", "line": 2, "why": "Second."},
        ]
    )
    hits, _, warnings = parse_result_with_warnings(command(payload), root=root, limit=20)
    assert [(h.rank, h.name, h.why) for h in hits] == [(1, "A", "First."), (2, "run", "Second.")]
    assert len(warnings) == 1
    assert "duplicate" in warnings[0]


def test_empty_source_file_allows_line_one_and_rejects_line_two(tmp_path):
    from evaluation.claude.models import ClaudeError
    from evaluation.claude.protocol import parse_result

    root = make_source(tmp_path)
    (root / "src/__init__.py").write_text("", encoding="utf-8")
    ok = envelope(
        [{"file": "src/__init__.py", "name": "", "kind": "file", "line": 1, "why": "Package."}]
    )
    hits, _ = parse_result(command(ok), root=root, limit=20)
    assert len(hits) == 1
    bad = envelope(
        [{"file": "src/__init__.py", "name": "", "kind": "file", "line": 2, "why": "Package."}]
    )
    with pytest.raises(ClaudeError) as error:
        parse_result(command(bad), root=root, limit=20)
    assert error.value.kind == "protocol_error"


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
    from evaluation.claude.protocol import PROMPT_VERSION, build_hit_schema, build_prompt

    query = "Find state updates -- '状态'"
    prompt = build_prompt(query, limit=20)
    assert PROMPT_VERSION == "claude-search-v2"
    assert query in prompt
    assert "end_line" not in prompt
    schema = build_hit_schema(limit=20)
    assert schema["properties"]["hits"]["maxItems"] == 20
    assert set(schema["properties"]) == {"hits"}
    item_schema = schema["properties"]["hits"]["items"]
    assert set(item_schema["required"]) == {"file", "name", "kind", "line", "why"}
    assert "end_line" not in item_schema["properties"]
    assert set(item_schema["properties"]["kind"]["enum"]) == {
        "function",
        "method",
        "class",
        "variable",
        "field",
        "file",
    }
    assert "usage" not in json.dumps(schema)
