from evaluation.models import (
    CodeLocation,
    PreparedQuery,
    ToolCall,
    TraceCase,
    TraceEvent,
    UsageEvidence,
)


def test_trace_event_serializes_multiple_tool_calls_and_result_identity() -> None:
    event = TraceEvent(
        index=2,
        role="assistant",
        text="inspect both paths",
        tool_calls=(
            ToolCall("call-a", "rg", '{"pattern":"pool"}'),
            ToolCall("call-b", "find", '{"path":"src/main/java"}'),
        ),
        tool_call_id="result-a",
    )

    payload = event.to_dict()

    assert [call["id"] for call in payload["tool_calls"]] == ["call-a", "call-b"]
    assert payload["tool_call_id"] == "result-a"


def test_trace_event_serializes_all_event_fields() -> None:
    event = TraceEvent(
        index=2,
        role="assistant",
        text="search for buffer watermark",
        tool_name="rg",
        tool_input="rg watermark src/main/java",
        tool_output="src/main/java/Watermark.java",
    )

    assert event.to_dict() == {
        "index": 2,
        "role": "assistant",
        "text": "search for buffer watermark",
        "tool_name": "rg",
        "tool_input": "rg watermark src/main/java",
        "tool_output": "src/main/java/Watermark.java",
        "tool_calls": [],
        "tool_call_id": None,
    }


def test_trace_case_serializes_patch_gold() -> None:
    case = TraceCase(
        "owner/repo",
        "java",
        "issue-1",
        "trace-1",
        "Fix navigation state.",
        None,
        (),
        {},
        (CodeLocation("src/main/java/Navigation.java", ("afterCursor",)),),
        None,
    )

    assert case.to_dict()["answer"] == [
        {"file": "src/main/java/Navigation.java", "functions": ["afterCursor"], "classes": []}
    ]


def test_prepared_query_serializes_source_events_and_provenance() -> None:
    event = TraceEvent(0, "assistant", "rg watermark", "rg", "rg watermark", None)
    query = PreparedQuery(
        query_id="trace-1",
        repo="acme/project",
        instance_id="issue-1",
        trajectory_id="trace-1",
        issue_statement="Navigation mode can leave stale state.",
        query=(
            "Find the logic that can leave navigation state inconsistent when switching "
            "between cursor-based and page-based access."
        ),
        answer=(CodeLocation("src/main/java/Navigation.java", ("afterCursor",)),),
        trace_answer=(CodeLocation("src/main/java/Navigation.java", ("afterCursor",)),),
        candidate_answers=(CodeLocation("src/main/java/PageState.java", ()),),
        usage_evidence=(
            UsageEvidence(
                "src/main/java/Navigation.java",
                ("afterCursor",),
                3,
                "opened",
            ),
        ),
        anchor_terms=("cursor",),
        semantic_constraints=("navigation state can remain inconsistent",),
        source_event_indices=(0,),
        result_event_indices=(1,),
        strategy="trace-search-generated",
        source_events=(event,),
        provenance={"prompt_version": "trace-search-v2", "query_reason": "behavioral"},
    )

    payload = query.to_dict()

    assert payload["query_id"] == "trace-1"
    assert payload["strategy"] == "trace-search-generated"
    assert payload["issue_statement"] == "Navigation mode can leave stale state."
    assert payload["query"].startswith("Find the logic")
    assert payload["answer"] == [
        {"file": "src/main/java/Navigation.java", "functions": ["afterCursor"], "classes": []}
    ]
    assert payload["trace_answer"] == [
        {"file": "src/main/java/Navigation.java", "functions": ["afterCursor"], "classes": []}
    ]
    assert payload["candidate_answers"] == [
        {"file": "src/main/java/PageState.java", "functions": [], "classes": []}
    ]
    assert payload["usage_evidence"] == [
        {
            "file": "src/main/java/Navigation.java",
            "functions": ["afterCursor"],
            "classes": [],
            "event_index": 3,
            "kind": "opened",
        }
    ]
    assert payload["anchor_terms"] == ["cursor"]
    assert payload["semantic_constraints"] == ["navigation state can remain inconsistent"]
    assert payload["source_event_indices"] == [0]
    assert payload["result_event_indices"] == [1]
    assert payload["source_events"] == [event.to_dict()]
    assert payload["provenance"] == {
        "prompt_version": "trace-search-v2",
        "query_reason": "behavioral",
    }
    assert "searches" not in payload
    assert "final_answer" not in payload


def test_code_location_and_usage_evidence_keep_positional_compatibility_with_classes() -> None:
    old_location = CodeLocation("src/main/java/Foo.java", ("run",))
    old_evidence = UsageEvidence("src/main/java/Foo.java", ("run",), 3, "opened")

    assert old_location.to_dict() == {
        "file": "src/main/java/Foo.java",
        "functions": ["run"],
        "classes": [],
    }
    assert old_evidence.to_dict()["classes"] == []
    assert CodeLocation("src/main/java/Foo.java", (), ("Foo",)).to_dict()["classes"] == ["Foo"]
    assert UsageEvidence("src/main/java/Foo.java", (), 4, "referenced", ("Foo",)).to_dict()[
        "classes"
    ] == ["Foo"]


def test_prepared_query_defaults_trace_answer_to_empty() -> None:
    query = PreparedQuery(
        query_id="trace-1:2",
        repo="owner/repo",
        instance_id="issue-1",
        trajectory_id="trace-1",
        issue_statement="State can remain stale.",
        query="Find transition logic that can retain stale state.",
        answer=(),
    )

    assert query.trace_answer == ()
    assert query.to_dict()["trace_answer"] == []


def test_prepared_query_serializes_base_commit() -> None:
    query = PreparedQuery(
        query_id="trace-1:2",
        repo="owner/repo",
        instance_id="issue-1",
        trajectory_id="trace-1",
        issue_statement="State can remain stale.",
        query="Find transition logic that can retain stale state.",
        answer=(),
        base_commit="deadbeefcafe",
    )

    assert query.base_commit == "deadbeefcafe"
    assert query.to_dict()["base_commit"] == "deadbeefcafe"


def test_prepared_query_defaults_base_commit_to_none() -> None:
    query = PreparedQuery(
        query_id="trace-1:2",
        repo="owner/repo",
        instance_id="issue-1",
        trajectory_id="trace-1",
        issue_statement="State can remain stale.",
        query="Find transition logic that can retain stale state.",
        answer=(),
    )

    assert query.base_commit is None
    assert query.to_dict()["base_commit"] is None


def test_prepared_query_serializes_task_segment_metadata() -> None:
    query = PreparedQuery(
        query_id="trace-1:task:0",
        repo="owner/repo",
        instance_id="issue-1",
        trajectory_id="trace-1",
        issue_statement="Find behavior.",
        query="Find code that delays draining after a queue is saturated.",
        answer=(CodeLocation("src/main/java/Queue.java", ("drain",)),),
        segment_event_indices=(1, 2, 5, 8),
        segment_summary="Locate delayed queue draining",
    )

    assert query.to_dict()["segment_event_indices"] == [1, 2, 5, 8]
    assert query.to_dict()["segment_summary"] == "Locate delayed queue draining"
