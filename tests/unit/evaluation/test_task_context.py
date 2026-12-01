"""Assistant-only bounded additions to grouped-search prompts."""

from evaluation.models import SearchTaskSegment, ToolCall, TraceCase, TraceEvent
from evaluation.task_context import TraceContext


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
