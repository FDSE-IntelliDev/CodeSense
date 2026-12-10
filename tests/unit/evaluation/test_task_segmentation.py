"""Task boundaries are LLM suggestions checked against the original trace."""

import json

import pytest

from evaluation.models import ToolCall, TraceCase, TraceEvent
from evaluation.task_context import TraceContext, parse_context, select_context
from evaluation.task_segmentation import build_segmentation_prompt, parse_task_segments


def _case() -> TraceCase:
    return TraceCase(
        repo="acme/project",
        language="java",
        instance_id="issue-1",
        trajectory_id="trace-1",
        issue_statement="A queue stalls after pool configuration changes.",
        base_commit=None,
        events=(
            TraceEvent(0, "system", "SECRET_SYSTEM"),
            TraceEvent(1, "user", "SECRET_USER"),
            TraceEvent(2, "assistant", "Investigate queue behavior."),
            TraceEvent(3, "assistant", "", "rg", "rg queue src/main/java"),
            TraceEvent(4, "tool", "", "rg", tool_output="src/main/java/Queue.java"),
            TraceEvent(5, "assistant", "Read queue code.", "view", '{"path":"Queue.java"}'),
            TraceEvent(6, "tool", "", "view", tool_output="class Queue {}"),
            TraceEvent(7, "assistant", "Investigate pool behavior."),
            TraceEvent(8, "assistant", "", "rg", "rg pool src/main/java"),
            TraceEvent(9, "tool", "", "rg", tool_output="src/main/java/Pool.java"),
            TraceEvent(10, "assistant", "Read pool code.", "view", '{"path":"Pool.java"}'),
            TraceEvent(11, "tool", "", "view", tool_output="class Pool {}"),
            TraceEvent(12, "assistant", "", tool_calls=(ToolCall("end", "finish", "done"),)),
        ),
        raw={"reference_patch": "SECRET_PATCH"},
    )


def _raw(*tasks: dict[str, object]) -> str:
    return json.dumps({"tasks": list(tasks)})


def test_task_prompt_renders_all_assistant_tool_event_ids_without_system_user_or_patch() -> None:
    prompt = build_segmentation_prompt(_case(), prompt_version="task-v1", max_prompt_chars=200000)

    assert "A queue stalls after pool configuration changes." in prompt
    assert "[event 3 role=assistant" in prompt
    assert "[event 9 role=tool" in prompt
    assert "src/main/java/Pool.java" in prompt
    assert "action 3 -> result 4" in prompt
    assert "action 8 -> result 9" in prompt
    assert "Do not emit implementation, test-running, build, or git-history tasks" in prompt
    assert "SECRET_SYSTEM" not in prompt
    assert "SECRET_USER" not in prompt
    assert "SECRET_PATCH" not in prompt
    with pytest.raises(ValueError, match="trace_too_large"):
        build_segmentation_prompt(_case(), prompt_version="task-v1", max_prompt_chars=100)


def test_segments_accept_sparse_events_and_sort_by_first_search() -> None:
    parsed = parse_task_segments(
        _case(),
        _raw(
            {"event_ids": [7, 8, 9, 10, 11], "summary": "Locate pool behavior"},
            {"event_ids": [2, 3, 4, 5, 6], "summary": "Locate queue behavior"},
        ),
    )

    assert [segment.summary for segment in parsed.segments] == [
        "Locate queue behavior",
        "Locate pool behavior",
    ]
    assert parsed.segments[0].event_ids == (2, 3, 4, 5, 6)
    assert [segment.first_search_event_index for segment in parsed.segments] == [3, 8]
    assert parsed.skip_reasons == ()


def test_segments_reject_unknown_duplicate_or_missing_result() -> None:
    parsed = parse_task_segments(
        _case(),
        _raw(
            {"event_ids": [3, 99], "summary": "Unknown event"},
            {"event_ids": [3, 3, 4], "summary": "Duplicate ID"},
            {"event_ids": [3], "summary": "Missing result"},
            {"event_ids": [3, 4], "summary": "Valid queue task"},
            {"event_ids": [3, 4], "summary": "Duplicate search owner"},
        ),
    )

    assert [segment.summary for segment in parsed.segments] == ["Valid queue task"]
    assert set(parsed.skip_reasons) == {
        "unknown_event_id",
        "duplicate_event_id",
        "missing_search_result",
        "duplicate_search_owner",
    }


def test_segments_disambiguate_same_event_by_tool_call_id() -> None:
    case = _case()
    case = TraceCase(
        case.repo,
        case.language,
        case.instance_id,
        case.trajectory_id,
        case.issue_statement,
        case.base_commit,
        (
            TraceEvent(
                20,
                "assistant",
                "",
                tool_name="rg",
                tool_input="rg queue src/main/java",
                tool_calls=(
                    ToolCall("queue", "rg", "rg queue src/main/java"),
                    ToolCall("pool", "rg", "rg pool src/main/java"),
                ),
            ),
            TraceEvent(21, "tool", "", tool_output="Queue.java", tool_call_id="queue"),
            TraceEvent(22, "tool", "", tool_output="Pool.java", tool_call_id="pool"),
        ),
        case.raw,
    )
    parsed = parse_task_segments(
        case,
        _raw(
            {"event_ids": [20, 21], "summary": "Queue task"},
            {"event_ids": [20, 22], "summary": "Pool task"},
        ),
    )

    assert len(parsed.segments) == 2
    assert parsed.skip_reasons == ()
    queue, pool = parsed.segments
    assert queue.first_search_event_index == pool.first_search_event_index == 20
    trace = TraceContext(case)
    queue_text = trace.render(queue, 20).during_and_after
    assert "id=queue" in queue_text[20]
    assert "id=pool" not in queue_text[20]
    assert set(queue_text) == {20, 21}
    pool_text = trace.render(pool, 20).during_and_after
    assert "rg pool" in pool_text[20]
    assert "rg queue" not in pool_text[20]
    entries, _ = parse_context(
        {
            "actions": [{"text": "Looked for the queue", "event_ids": [20]}],
            "findings": [{"text": "Found the queue definition", "event_ids": [21]}],
        },
        0,
        set(queue_text),
    )
    assert select_context(entries, 20, 1000) == ([], "", 2)


def test_segments_reject_ambiguous_multiple_calls_without_result_ids() -> None:
    case = _case()
    case = TraceCase(
        case.repo,
        case.language,
        case.instance_id,
        case.trajectory_id,
        case.issue_statement,
        case.base_commit,
        (
            TraceEvent(
                20,
                "assistant",
                "",
                tool_calls=(
                    ToolCall(None, "rg", "rg queue src/main/java"),
                    ToolCall(None, "rg", "rg pool src/main/java"),
                ),
            ),
            TraceEvent(21, "tool", "", tool_output="Queue.java"),
        ),
        case.raw,
    )

    parsed = parse_task_segments(case, _raw({"event_ids": [20, 21], "summary": "Ambiguous"}))

    assert parsed.segments == ()
    assert parsed.skip_reasons == ("ambiguous_tool_result",)


def test_render_slice_keeps_agent_explanations_before_the_search() -> None:
    case = TraceCase(
        "acme/project",
        "java",
        "issue",
        "run",
        "Queue stalls on configuration changes.",
        "base",
        (
            TraceEvent(0, "assistant", "Separate commentary"),
            TraceEvent(
                1,
                "assistant",
                "Agent message",
                tool_calls=(ToolCall("think", "think", '{"thought":"An explicit observation"}'),),
            ),
            TraceEvent(2, "assistant", "", "rg", "rg queue"),
            TraceEvent(3, "tool", "", tool_output="Queue.java"),
        ),
        {
            "trajectory": [
                {"role": "assistant"},
                {"role": "assistant", "reasoning_content": "Recorded reasoning"},
                {"role": "assistant", "reasoning_content": "Search-time reasoning"},
                {"role": "tool"},
            ]
        },
    )
    parsed = parse_task_segments(
        case, _raw({"event_ids": [0, 1, 2, 3], "summary": "Locate queue behavior"})
    )
    rendered = TraceContext(case).render(parsed.segments[0], 2)
    assert "Separate commentary" in rendered.before_search[0]
    assert "Agent message" in rendered.before_search[1]
    assert "Recorded reasoning" in rendered.before_search[1]
    assert "An explicit observation" in rendered.before_search[1]
    assert "Search-time reasoning" in rendered.before_search[2]
    assert "rg queue" not in rendered.before_search[2]
    assert "Search-time reasoning" not in rendered.during_and_after[2]
    assert "rg queue" in rendered.during_and_after[2]
