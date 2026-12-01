"""Sequential grouping must not select unrelated future tool results."""

import json

from evaluation.models import ToolCall, TraceCase, TraceEvent
from evaluation.task_segmentation import build_segmentation_prompt, parse_task_segments


def test_search_only_normalizes_extra_ids_and_excludes_sibling_call_inputs():
    events = (
        TraceEvent(
            1,
            "assistant",
            "Intent",
            tool_calls=(
                ToolCall("search", "bash", "rg -n foo ."),
                ToolCall("other", "bash", "UNRELATED_SECRET"),
            ),
        ),
        TraceEvent(2, "tool", "", tool_output="pkg/a.py:1:def foo():", tool_call_id="search"),
        TraceEvent(3, "tool", "", tool_output="OTHER_RESULT", tool_call_id="other"),
        TraceEvent(4, "assistant", "", tool_calls=(ToolCall("edit", "bash", "EDIT_SECRET"),)),
        TraceEvent(5, "tool", "", tool_output="EDIT_OUTPUT", tool_call_id="edit"),
    )
    case = TraceCase("org/repo", "python", "issue", "trace", "issue", "base", events, {})
    raw = json.dumps({"tasks": [{"event_ids": [1, 2, 4, 5], "summary": "Find behavior"}]})
    result = parse_task_segments(case, raw, search_only=True)
    assert result.segments[0].event_ids == (1, 2)
    assert "non_search_context_removed" in result.skip_reasons
    prompt = build_segmentation_prompt(case, prompt_version="fixture", max_prompt_chars=20000)
    assert "rg -n foo" in prompt
    assert not any(text in prompt for text in ("UNRELATED_SECRET", "OTHER_RESULT", "EDIT_SECRET"))
