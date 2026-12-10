"""Assistant-only bounded additions to grouped-search prompts."""

import pytest

from evaluation.models import SearchTaskSegment, ToolCall, TraceCase, TraceEvent
from evaluation.task_context import TraceContext


@pytest.mark.parametrize("mode", ["text", "reasoning", "think", "native"])
def test_cutoff_assistant_prose_is_placed_in_before_search_without_tool_call(mode):
    calls = (ToolCall("a", "bash", "rg retry ."),)
    if mode == "think":
        calls = (ToolCall("t", "think", '{"thought":"Check how retries work"}'), *calls)
    event = TraceEvent(
        1,
        "assistant",
        "Check how retries work" if mode in {"text", "native"} else "",
        tool_calls=calls if mode != "native" else (),
        tool_name="bash" if mode == "native" else None,
        tool_input="rg retry ." if mode == "native" else None,
    )
    raw = {
        "trajectory": [
            {"role": "user"},
            {
                "role": "assistant",
                "reasoning_content": "Check how retries work" if mode == "reasoning" else "",
            },
        ]
    }
    case = TraceCase(
        "org/repo",
        "python",
        "issue",
        "trace",
        "Issue",
        "base",
        (event, TraceEvent(2, "tool", "", tool_output="a.py", tool_call_id="a")),
        raw,
    )
    rendered = TraceContext(case).render(SearchTaskSegment((1, 2), "Retry behavior", 1), 1)
    assert "Check how retries work" in rendered.before_search[1]
    assert "rg retry" not in rendered.before_search[1]
    assert "rg retry" in rendered.during_and_after[1]
    assert "Check how retries work" not in rendered.during_and_after[1]


def test_cutoff_tool_only_event_leaves_before_search_empty():
    event = TraceEvent(1, "assistant", "", tool_calls=(ToolCall("a", "bash", "rg retry ."),))
    case = TraceCase(
        "org/repo",
        "python",
        "issue",
        "trace",
        "Issue",
        "base",
        (event, TraceEvent(2, "tool", "", tool_call_id="a", tool_output="a.py")),
        {},
    )
    rendered = TraceContext(case).render(SearchTaskSegment((1, 2), "Retry behavior", 1), 1)
    assert 1 not in rendered.before_search
    assert "rg retry" in rendered.during_and_after[1]


def test_taskflow_after_call_prose_is_not_search_before_context():
    from evaluation.trace_adapters.taskflow import _response_events

    events = _response_events(
        [
            {"type": "message", "role": "assistant", "content": "BEFORE_CALL"},
            {
                "type": "function_call",
                "call_id": "a",
                "name": "bash",
                "arguments": "rg secret_marker .",
            },
            {"type": "message", "role": "assistant", "content": "AFTER_CALL_SECRET"},
        ],
        1,
    )
    case = TraceCase(
        "org/repo",
        "python",
        "issue",
        "trace",
        "Issue",
        "base",
        (*events, TraceEvent(3, "tool", "", tool_call_id="a", tool_output="a.py")),
        {"provenance": {"source": "taskflow"}},
    )
    rendered = TraceContext(case).render(SearchTaskSegment((2, 3), "Mechanism", 2), 2)
    assert "BEFORE_CALL" in rendered.before_search[1]
    assert 2 not in rendered.before_search
    assert "AFTER_CALL_SECRET" in rendered.during_and_after[2]
    assert "rg secret_marker" in rendered.during_and_after[2]


def test_native_text_fallback_is_an_argument_not_pre_search_thought():
    event = TraceEvent(1, "assistant", "rg secret_marker .", "bash", tool_call_id="a")
    case = TraceCase(
        "org/repo",
        "python",
        "issue",
        "trace",
        "Issue",
        "base",
        (event, TraceEvent(2, "tool", "", tool_call_id="a", tool_output="a.py")),
        {},
    )
    rendered = TraceContext(case).render(SearchTaskSegment((1, 2), "Mechanism", 1), 1)
    assert 1 not in rendered.before_search
    assert "rg secret_marker" in rendered.during_and_after[1]


def test_group_context_keeps_agent_prose_and_stops_before_next_action():
    events = (
        TraceEvent(0, "user", "ISSUE"),
        TraceEvent(
            1, "assistant", "First intent", tool_calls=(ToolCall("a", "bash", "rg first ."),)
        ),
        TraceEvent(2, "tool", "", tool_output="pkg/a.py", tool_call_id="a"),
        TraceEvent(3, "assistant", "BETWEEN", tool_calls=(ToolCall("x", "bash", "HIDDEN_CALL"),)),
        TraceEvent(4, "tool", "HIDDEN_RESULT"),
        TraceEvent(5, "user", "HIDDEN_USER"),
        TraceEvent(6, "system", "HIDDEN_SYSTEM"),
        TraceEvent(
            7, "assistant", "Second intent", tool_calls=(ToolCall("b", "bash", "rg next ."),)
        ),
        TraceEvent(8, "tool", "", tool_output="pkg/b.py", tool_call_id="b"),
        TraceEvent(9, "assistant", "AFTER"),
        TraceEvent(10, "assistant", "SECOND_AFTER"),
        TraceEvent(11, "assistant", "OUT_OF_WINDOW"),
        TraceEvent(
            12, "assistant", "NEXT_TASK", tool_calls=(ToolCall("c", "bash", "cat pkg/c.py"),)
        ),
        TraceEvent(13, "assistant", "TOO_LATE"),
    )
    case = TraceCase("org/repo", "python", "issue", "trace", "ISSUE", "base", events, {})
    segment = SearchTaskSegment((1, 2, 7, 8), "Find responsibility", 1)
    trace = TraceContext(case)
    rendered = trace.render(segment, 1)
    assert list(rendered.between_searches) == [3]
    assert list(rendered.followup) == [9, 10]
    extra = "\n".join((*rendered.between_searches.values(), *rendered.followup.values()))
    assert "BETWEEN" in extra and "AFTER" in extra
    assert not any(text in extra for text in ("HIDDEN", "NEXT_TASK", "TOO_LATE", "OUT_OF_WINDOW"))
    assert not set(rendered.before_search) & (
        set(rendered.between_searches) | set(rendered.followup)
    )
    limited = trace.render(segment, 1, max_context_chars=25, followup_messages=1)
    assert sum(map(len, (*limited.between_searches.values(), *limited.followup.values()))) <= 25
    assert len(limited.followup) <= 1
    assert not trace.render(segment, 1, max_context_chars=0).between_searches
