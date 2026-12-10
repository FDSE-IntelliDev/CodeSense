"""Shared parsing and temporal evidence for task query mining."""

import json
from dataclasses import replace

import pytest

from evaluation.function_grounding import FunctionGrounder
from evaluation.models import CodeLocation, SearchTaskSegment, ToolCall, TraceCase, TraceEvent
from evaluation.task_supervision import supervise_search_task
from evaluation.trace_evidence import TraceEvidenceCache


class Generator:
    def __init__(self, raw):
        self.raw = raw
        self.prompts = []

    def generate(self, prompt):
        self.prompts.append(prompt)
        return self.raw


def fixture(tmp_path):
    path = tmp_path / "pkg/a.py"
    path.parent.mkdir()
    path.write_text("def foo():\n    return 1\n\nclass A:\n    pass\n")
    events = (
        TraceEvent(0, "user", "ISSUE_SECRET"),
        TraceEvent(
            1,
            "assistant",
            "",
            tool_calls=(ToolCall("search", "bash", "cd /app && grep -n foo pkg/a.py"),),
        ),
        TraceEvent(2, "tool", "", tool_output="1:def foo():", tool_call_id="search"),
        TraceEvent(3, "assistant", "", tool_calls=(ToolCall("read", "bash", "cat pkg/a.py"),)),
        TraceEvent(4, "tool", "", tool_output=path.read_text(), tool_call_id="read"),
        TraceEvent(5, "assistant", "Use foo from pkg/a.py."),
    )
    return TraceCase(
        "org/repo",
        "python",
        "issue",
        "trace",
        "ISSUE_SECRET",
        "base",
        events,
        {"workspace_root": "/app"},
    ), FunctionGrounder(tmp_path, language="python")


def operation():
    return {
        "kind": "search",
        "file": "pkg/a.py",
        "functions": ["foo"],
        "classes": [],
        "command_index": 1,
        "evidence": [{"source": "output", "result_event_id": 2, "start_line": 1, "end_line": 1}],
    }


def test_search_and_usage_share_one_cached_event(tmp_path):
    case, grounder = fixture(tmp_path)
    generator = Generator(json.dumps({"operations": [operation()]}))
    cache = TraceEvidenceCache(case, grounder, generator, prompt_version="fixture")
    event = cache.get(1)
    assert cache.get(1) is event
    for _ in range(3):
        assert cache.usages_after("pkg/a.py", 2)
    assert len(generator.prompts) == 1
    assert "ISSUE_SECRET" not in generator.prompts[0]
    assert event.calls[0].operations[0].functions == ("foo",)
    task = supervise_search_task(
        case,
        SearchTaskSegment((1, 2), "Find startup behavior", 1),
        grounder=grounder,
        evidence_cache=cache,
    )
    assert task.answer == (CodeLocation("pkg/a.py", ("foo",)),)
    assert len(generator.prompts) == 1


def test_empty_and_failed_responses_are_cached(tmp_path):
    case, grounder = fixture(tmp_path)
    for raw, expected in [('{"operations":[]}', "empty"), ("bad", "failed"), (None, "failed")]:
        generator = Generator(raw)
        cache = TraceEvidenceCache(case, grounder, generator, prompt_version="fixture")
        assert cache.get(1).calls[0].status == expected
        assert cache.get(1).calls[0].status == expected
        assert len(generator.prompts) == 1


def test_parallel_calls_keep_their_own_outputs(tmp_path):
    case, grounder = fixture(tmp_path)
    action = replace(
        case.events[1], tool_calls=(*case.events[1].tool_calls, ToolCall("other", "bash", "pwd"))
    )
    other = TraceEvent(20, "tool", "", tool_output="SIBLING_SECRET", tool_call_id="other")
    case = replace(case, events=(*case.events[:1], action, other, *case.events[2:]))
    generator = Generator(json.dumps({"operations": [operation()]}))
    cache = TraceEvidenceCache(case, grounder, generator, prompt_version="fixture")
    assert len(cache.get(1).calls) == 2
    assert "SIBLING_SECRET" not in generator.prompts[0]
    assert len(generator.prompts) == 1


def test_search_before_use_and_multiple_search_owners(tmp_path):
    case, grounder = fixture(tmp_path)
    later = replace(
        case.events[1], index=6, tool_calls=(ToolCall("again", "bash", "grep -n foo pkg/a.py"),)
    )
    result = TraceEvent(7, "tool", "", tool_output="1:def foo():", tool_call_id="again")
    read = replace(case.events[3], index=8)
    returned = replace(case.events[4], index=9)
    use = replace(case.events[5], index=10)
    case = replace(case, events=(*case.events[:3], later, result, read, returned, use))
    generator = Generator(json.dumps({"operations": [operation()]}))
    cache = TraceEvidenceCache(case, grounder, generator, prompt_version="fixture")
    for indices in ((1, 2), (6, 7)):
        task = supervise_search_task(
            case,
            SearchTaskSegment(indices, "Locate behavior"),
            grounder=grounder,
            evidence_cache=cache,
        )
        assert task.answer == (CodeLocation("pkg/a.py", ("foo",)),)
    # A search's own returned declaration is insufficient on its own.
    solo = replace(case, events=case.events[:3])
    cache = TraceEvidenceCache(solo, grounder, generator, prompt_version="fixture")
    assert (
        supervise_search_task(
            solo,
            SearchTaskSegment((1, 2), "Find behavior"),
            grounder=grounder,
            evidence_cache=cache,
        )
        is None
    )


def test_compound_reads_use_static_evidence_before_model(tmp_path):
    case, grounder = fixture(tmp_path)
    action = replace(
        case.events[3],
        tool_calls=(
            ToolCall("read", "bash", "cd /app && sed -n '1,2p' pkg/a.py && sed -n '4,5p' pkg/a.py"),
        ),
    )
    result = replace(case.events[4], tool_output="def foo():\n    return 1\nclass A:\n    pass")
    case = replace(case, events=(*case.events[:3], action, result, case.events[5]))
    generator = Generator(None)
    cache = TraceEvidenceCache(case, grounder, generator, prompt_version="fixture")
    parsed = cache.get(3)
    assert generator.prompts == []
    assert [op.kind for op in parsed.calls[0].operations] == ["read", "read"]
    assert parsed.calls[0].operations[0].functions == ("foo",)
    assert parsed.calls[0].operations[1].classes == ("A",)


def test_operation_evidence_must_refer_to_the_selected_pair(tmp_path):
    case, grounder = fixture(tmp_path)
    row = operation()
    row["evidence"][0]["result_event_id"] = 999
    generator = Generator(json.dumps({"operations": [row]}))
    cache = TraceEvidenceCache(case, grounder, generator, prompt_version="fixture")
    assert not cache.get(1).calls[0].operations
    assert len(generator.prompts) == 1


def test_trace_local_ids_and_duplicate_call_ids(tmp_path):
    case, grounder = fixture(tmp_path)
    generator = Generator('{"operations":[]}')
    first = TraceEvidenceCache(case, grounder, generator, prompt_version="fixture")
    second = TraceEvidenceCache(case, grounder, generator, prompt_version="fixture")
    first.get(1)
    second.get(1)
    assert len(generator.prompts) == 2
    duplicate = replace(case.events[1], tool_calls=case.events[1].tool_calls * 2)
    case = replace(case, events=(case.events[0], duplicate, case.events[2]))
    cache = TraceEvidenceCache(case, grounder, generator, prompt_version="fixture")
    assert all(call.error == "unpaired_call" for call in cache.get(1).calls)
    assert len(generator.prompts) == 2


@pytest.mark.parametrize("position,first_line", [(2, 2), (0, 2), (2, 1), (999, 2)])
def test_same_call_usage_requires_verified_command_and_output_order(tmp_path, position, first_line):
    case, grounder = fixture(tmp_path)
    action = replace(
        case.events[1],
        tool_calls=(
            ToolCall("search", "bash", "cd /app && grep -n foo pkg/a.py && sed -n '1,2p' pkg/a.py"),
        ),
    )
    result = replace(case.events[2], tool_output="1:def foo():\ndef foo():\n    return 1")
    case = replace(case, events=(case.events[0], action, result))
    read = {
        **operation(),
        "kind": "read",
        "command_index": position,
        "evidence": [
            {"source": "output", "result_event_id": 2, "start_line": first_line, "end_line": 3}
        ],
    }
    generator = Generator(json.dumps({"operations": [operation(), read]}))
    cache = TraceEvidenceCache(case, grounder, generator, prompt_version="fixture")
    task = supervise_search_task(
        case, SearchTaskSegment((1, 2), "Find behavior"), grounder=grounder, evidence_cache=cache
    )
    assert bool(task) == (position == 2 and first_line == 2)
    assert len(generator.prompts) == 1


def test_parallel_read_cannot_confirm_search_before_result(tmp_path):
    case, grounder = fixture(tmp_path)
    action = replace(
        case.events[1], tool_calls=(*case.events[1].tool_calls, *case.events[3].tool_calls)
    )
    case = replace(case, events=(case.events[0], action, case.events[4], case.events[2]))
    cache = TraceEvidenceCache(
        case,
        grounder,
        Generator(json.dumps({"operations": [operation()]})),
        prompt_version="fixture",
    )
    assert (
        supervise_search_task(
            case,
            SearchTaskSegment((1, 2), "Find behavior"),
            grounder=grounder,
            evidence_cache=cache,
        )
        is None
    )


def test_failed_read_does_not_confirm_gold(tmp_path):
    case, grounder = fixture(tmp_path)
    result = replace(case.events[4], tool_output="cat: pkg/a.py: Permission denied")
    case = replace(case, events=(*case.events[:4], result))
    cache = TraceEvidenceCache(
        case,
        grounder,
        Generator(json.dumps({"operations": [operation()]})),
        prompt_version="fixture",
    )
    assert (
        supervise_search_task(
            case,
            SearchTaskSegment((1, 2), "Find behavior"),
            grounder=grounder,
            evidence_cache=cache,
        )
        is None
    )


def test_partial_static_output_survives_failed_fallback(tmp_path):
    case, grounder = fixture(tmp_path)
    action = replace(
        case.events[3],
        tool_calls=(
            ToolCall(
                "read", "bash", "cd /app && sed -n '1,2p' pkg/a.py && unknown_reader pkg/a.py"
            ),
        ),
    )
    result = replace(case.events[4], tool_output="def foo():\n    return 1\nunknown output")
    case = replace(case, events=(*case.events[:3], action, result))
    generator = Generator(None)
    cache = TraceEvidenceCache(case, grounder, generator, prompt_version="fixture")
    assert cache.get(3).calls[0].operations[0].functions == ("foo",)
    assert cache.get(3).calls[0].error == "invalid_operation_response"
    assert len(generator.prompts) == 1


def test_build_chain_without_source_operations_never_calls_model(tmp_path):
    case, grounder = fixture(tmp_path)
    action = replace(case.events[3], tool_calls=(ToolCall("read", "bash", "cd /app && pytest -q"),))
    case = replace(case, events=(action, case.events[4]))
    generator = Generator(None)
    cache = TraceEvidenceCache(case, grounder, generator, prompt_version="fixture")
    assert cache.get(3).calls[0].status == "empty"
    assert not generator.prompts


def test_different_symbols_in_one_file_do_not_confirm_each_other(tmp_path):
    case, grounder = fixture(tmp_path)
    later = TraceEvent(
        3, "assistant", "", tool_calls=(ToolCall("class", "bash", "grep -n 'class A' pkg/a.py"),)
    )
    found = TraceEvent(4, "tool", "", tool_output="4:class A:", tool_call_id="class")
    read = TraceEvent(
        5, "assistant", "", tool_calls=(ToolCall("read", "bash", "sed -n '4,5p' pkg/a.py"),)
    )
    result = TraceEvent(6, "tool", "", tool_output="class A:\n    pass", tool_call_id="read")
    case = replace(case, events=(*case.events[:3], later, found, read, result))
    cache = TraceEvidenceCache(
        case,
        grounder,
        Generator(json.dumps({"operations": [operation()]})),
        prompt_version="fixture",
    )
    first = supervise_search_task(
        case,
        SearchTaskSegment((1, 2), "Find function behavior"),
        grounder=grounder,
        evidence_cache=cache,
    )
    second = supervise_search_task(
        case,
        SearchTaskSegment((3, 4), "Find class behavior"),
        grounder=grounder,
        evidence_cache=cache,
    )
    assert first is None
    assert second.answer == (CodeLocation("pkg/a.py", (), ("A",)),)


def test_unique_named_call_can_bind_an_untagged_result(tmp_path):
    case, grounder = fixture(tmp_path)
    result = replace(case.events[2], tool_call_id=None)
    case = replace(case, events=(*case.events[:2], result))
    cache = TraceEvidenceCache(
        case,
        grounder,
        Generator(json.dumps({"operations": [operation()]})),
        prompt_version="fixture",
    )
    assert cache.get(1).calls[0].status == "parsed"


def test_two_broad_searches_do_not_confirm_incidental_hits(tmp_path):
    case, grounder = fixture(tmp_path)
    action = TraceEvent(1, "assistant", "", tool_calls=(ToolCall("a", "bash", "rg -n foo ."),))
    result = TraceEvent(2, "tool", "", tool_output="pkg/a.py:1:def foo():", tool_call_id="a")
    again = replace(action, index=3, tool_calls=(ToolCall("b", "bash", "rg -n foo ."),))
    returned = replace(result, index=4, tool_call_id="b")
    case = replace(case, events=(action, result, again, returned))
    cache = TraceEvidenceCache(case, grounder, None, prompt_version="fixture")
    assert (
        supervise_search_task(
            case, SearchTaskSegment((1, 2), "Find concern"), grounder=grounder, evidence_cache=cache
        )
        is None
    )


def test_llm_cannot_attribute_first_file_output_to_unexecuted_later_read(tmp_path):
    case, grounder = fixture(tmp_path)
    (tmp_path / "pkg/b.py").write_text("def target():\n    return 2\n")
    action = TraceEvent(
        6,
        "assistant",
        "",
        tool_calls=(ToolCall("read", "bash", "cat pkg/a.py && false && cat pkg/b.py"),),
    )
    result = TraceEvent(7, "tool", "", tool_output="def foo():\n    return 1", tool_call_id="read")
    row = {
        "kind": "read",
        "file": "pkg/b.py",
        "functions": ["target"],
        "classes": [],
        "command_index": 2,
        "evidence": [{"source": "output", "result_event_id": 7, "start_line": 1, "end_line": 2}],
    }
    case = replace(case, events=(action, result))
    cache = TraceEvidenceCache(
        case, grounder, Generator(json.dumps({"operations": [row]})), prompt_version="fixture"
    )
    assert not any(op.file == "pkg/b.py" for call in cache.get(6).calls for op in call.operations)


@pytest.mark.parametrize("absolute", [False, True])
def test_java_reads_normalize_workspace_and_validate_baseline_lines(tmp_path, absolute):
    file = "src/main/java/A.java"
    path = tmp_path / file
    path.parent.mkdir(parents=True)
    path.write_text("class A {\n    void first() {}\n}\n")
    spelling = "/workspace/acme__proj__1.0/" + file if absolute else file
    action = TraceEvent(
        1,
        "assistant",
        "",
        tool_calls=(
            ToolCall(
                "read",
                "str_replace_editor",
                json.dumps({"command": "view", "path": spelling, "view_range": [2, 2]}),
            ),
        ),
    )
    result = TraceEvent(2, "tool", "", tool_output="    void newlyAdded() {}", tool_call_id="read")
    case = TraceCase("acme/proj", "java", "issue", "trace", "issue", "base", (action, result), {})
    cache = TraceEvidenceCache(case, FunctionGrounder(tmp_path), None, prompt_version="fixture")
    operations = cache.get(1).calls[0].operations
    assert len(operations) == 1
    assert operations[0].file == file
    assert operations[0].functions == ()
    assert operations[0].evidence


def test_static_python_edit_diff_and_new_file_are_cached_without_model(tmp_path):
    case, grounder = fixture(tmp_path)
    action = TraceEvent(
        6,
        "assistant",
        "",
        tool_calls=(ToolCall("write", "bash", "python -c 'p.write_text(text)'"),),
    )
    diff = (
        "+++ b/pkg/a.py\n@@ -1,2 +1,2 @@\n def foo():\n-    return 1\n+    return 2\n"
        "+++ b/pkg/new.py\n@@ -0,0 +1 @@\n+def created(): pass"
    )
    result = TraceEvent(7, "tool", "", tool_output=diff, tool_call_id="write")
    case = replace(case, events=(action, result))
    generator = Generator(None)
    cache = TraceEvidenceCache(case, grounder, generator, prompt_version="fixture")
    operations = cache.get(6).calls[0].operations
    assert [(op.kind, op.file, op.functions) for op in operations] == [
        ("edit", "pkg/a.py", ("foo",)),
        ("edit", "pkg/new.py", ()),
    ]
    assert not generator.prompts


def test_same_compound_call_can_confirm_search_then_edit_with_diff(tmp_path):
    case, grounder = fixture(tmp_path)
    command = "cd /app && grep -n foo pkg/a.py && sed -i 's/1/2/' pkg/a.py && git diff -- pkg/a.py"
    action = replace(case.events[1], tool_calls=(ToolCall("search", "bash", command),))
    result = replace(
        case.events[2],
        tool_output=(
            "1:def foo():\n+++ b/pkg/a.py\n@@ -1,2 +1,2 @@\n"
            " def foo():\n-    return 1\n+    return 2"
        ),
    )
    edit = {
        **operation(),
        "kind": "edit",
        "command_index": 2,
        "evidence": [{"source": "output", "result_event_id": 2, "start_line": 2, "end_line": 6}],
    }
    case = replace(case, events=(case.events[0], action, result))
    generator = Generator(json.dumps({"operations": [operation(), edit]}))
    cache = TraceEvidenceCache(case, grounder, generator, prompt_version="fixture")
    task = supervise_search_task(
        case, SearchTaskSegment((1, 2), "Find behavior"), grounder=grounder, evidence_cache=cache
    )
    assert task.answer == (CodeLocation("pkg/a.py", ("foo",)),)
    evidence = task.usage_evidence[0].to_dict()
    assert evidence["search_call_id"] == evidence["usage_call_id"] == "search"
    assert evidence["search_result_event_ids"] == evidence["usage_result_event_ids"] == [2]
    assert len(generator.prompts) == 1


def test_outside_slice_usage_enters_symbol_fallback_but_not_query(tmp_path):
    from evaluation.query_mining import mine_task_queries

    case, grounder = fixture(tmp_path)
    search = replace(case.events[1], tool_calls=(ToolCall("search", "bash", "rg --files pkg"),))
    result = replace(case.events[2], tool_output="pkg/a.py")
    case = replace(case, events=(case.events[0], search, result, *case.events[3:5]))

    class PipelineGenerator:
        prompts = []

        def generate(self, prompt):
            self.prompts.append(prompt)
            if prompt.startswith("Extract independent"):
                return json.dumps({"tasks": [{"event_ids": [1, 2], "summary": "Find behavior"}]})
            if prompt.startswith("Extract Python code symbols"):
                assert "def foo():" in prompt and "cat pkg/a.py" in prompt
                return json.dumps(
                    {
                        "tasks": [
                            {
                                "task_index": 0,
                                "answer": [
                                    {"file": "pkg/a.py", "functions": ["foo"], "classes": []}
                                ],
                            }
                        ]
                    }
                )
            if prompt.startswith("Summarize one code-search task"):
                assert "def foo():" not in prompt and "cat pkg/a.py" not in prompt
                return json.dumps(
                    {
                        "task_index": 0,
                        "exploratory": True,
                        "goal_focus": "Understand shared settings during startup.",
                        "actions": [],
                        "findings": [],
                    }
                )
            assert prompt.startswith("Write one early exploratory")
            assert "def foo():" not in prompt and "cat pkg/a.py" not in prompt
            assert "ASSISTANT EXPLANATIONS BETWEEN SEARCHES" not in prompt
            assert "NEARBY ASSISTANT SUMMARIES AFTER SEARCH RESULTS" not in prompt
            return json.dumps(
                {
                    "task_index": 0,
                    "status": "valid",
                    "query": "How does startup coordinate shared settings?",
                    "reason": "The issue describes startup behavior.",
                    "anchor_terms": ["startup"],
                    "semantic_constraints": ["shared settings across components"],
                    "query_basis_event_ids": [],
                    "actions": [],
                    "findings": [],
                }
            )

    generator = PipelineGenerator()
    batch = mine_task_queries(
        case,
        generator,
        query_mode="sequential",
        grounder=grounder,
        segmentation_prompt_version="fixture",
        query_prompt_version="fixture",
        max_segmentation_prompt_chars=100000,
    )
    assert len(batch.queries) == 1
    assert len(generator.prompts) == 4
    assert batch.fallback_successes == 1
    query = batch.queries[0]
    assert query.answer == (CodeLocation("pkg/a.py", ("foo",)),)
    assert query.provenance["first_search_event_index"] == 1
    assert query.provenance["context_event_ids"] == []
    assert query.usage_evidence[0].usage_result_event_ids == (4,)
