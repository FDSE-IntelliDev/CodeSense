from pathlib import Path

import pytest

from evaluation.function_grounding import FunctionGrounder
from evaluation.models import CodeLocation, ToolCall, TraceCase, TraceEvent
from evaluation.trace_search import (
    CandidateLocation,
    SearchEpisode,
    extract_trace_answer,
    find_search_episodes,
    is_search_event,
    parse_episode_candidates,
    supervise_search_episodes,
)


def test_find_search_episodes_uses_call_id_before_position() -> None:
    events = (
        TraceEvent(index=0, role="user", text="Fix pool order."),
        TraceEvent(index=1, role="assistant", text="I will inspect both pool paths."),
        TraceEvent(
            index=2,
            role="assistant",
            text="",
            tool_calls=(
                ToolCall("search-a", "rg", "rg fifo src"),
                ToolCall("search-b", "find", "find src -name '*.java'"),
            ),
        ),
        TraceEvent(
            index=3,
            role="tool",
            text="",
            tool_output="src/A.java",
            tool_call_id="search-a",
        ),
        TraceEvent(
            index=4,
            role="tool",
            text="",
            tool_output="src/B.java",
            tool_call_id="search-b",
        ),
    )

    found = find_search_episodes(events)

    assert [
        (episode.tool_call.id, [event.index for event in episode.result_events])
        for episode in found.episodes
    ] == [("search-a", [3]), ("search-b", [4])]
    assert [event.index for event in found.episodes[0].context_events] == [1, 2]


def test_find_search_episodes_rejects_ambiguous_unidentified_multiple_calls() -> None:
    events = (
        TraceEvent(
            index=0,
            role="assistant",
            text="",
            tool_calls=(
                ToolCall(None, "rg", "rg fifo src"),
                ToolCall(None, "rg", "rg lifo src"),
            ),
        ),
        TraceEvent(index=1, role="tool", text="", tool_output="src/Pool.java"),
    )

    found = find_search_episodes(events)

    assert found.episodes == ()
    assert found.skip_reasons == ("ambiguous_tool_result",)


def test_find_search_episodes_rejects_unidentified_search_mixed_with_other_call() -> None:
    events = (
        TraceEvent(
            index=0,
            role="assistant",
            text="",
            tool_calls=(
                ToolCall(None, "rg", "rg fifo src"),
                ToolCall(None, "view", '{"path":"src/Pool.java"}'),
            ),
        ),
        TraceEvent(index=1, role="tool", text="", tool_output="src/Pool.java"),
        TraceEvent(index=2, role="tool", text="", tool_output="class Pool {}"),
    )

    found = find_search_episodes(events)

    assert found.episodes == ()
    assert found.skip_reasons == ("ambiguous_tool_result",)


def test_find_search_episodes_falls_back_to_contiguous_tool_result() -> None:
    events = (
        TraceEvent(index=0, role="assistant", text="I will inspect pool order."),
        TraceEvent(index=1, role="assistant", text="", tool_name="rg", tool_input="rg pool src"),
        TraceEvent(index=2, role="tool", text="", tool_output="src/Pool.java"),
        TraceEvent(index=3, role="assistant", text="Now I will read it."),
    )

    found = find_search_episodes(events)

    assert len(found.episodes) == 1
    assert [event.index for event in found.episodes[0].result_events] == [2]
    assert [event.index for event in found.episodes[0].context_events] == [0, 1]


def test_search_command_recognizes_chained_source_searches_not_log_pipes() -> None:
    def bash(action: str) -> TraceEvent:
        return TraceEvent(0, "assistant", "", "bash", action, None)

    assert is_search_event(bash("cd /workspace/repo && grep -R Retry src/main/java"))
    assert is_search_event(bash("cd /workspace/repo; find src/main/java -name '*.java'"))
    assert is_search_event(bash('{"command":"cd /workspace/repo && rg PageRequest src/main/java"}'))
    assert is_search_event(bash("{'command': 'cd /workspace/repo || grep Retry src/main/java'}"))
    assert not is_search_event(bash("mvn test | grep ERROR"))
    assert not is_search_event(bash("'cd /workspace/repo && grep \"unterminated"))


def _episode_with_output(output: str) -> SearchEpisode:
    call = ToolCall("search-a", "rg", "rg pool src/main/java")
    action = TraceEvent(index=2, role="assistant", text="", tool_calls=(call,))
    result = TraceEvent(
        index=3,
        role="tool",
        text="",
        tool_output=output,
        tool_call_id="search-a",
    )
    return SearchEpisode(2, action, call, (action,), (result,), call.arguments or "")


def _episode_with_call(name: str, arguments: str, output: str) -> SearchEpisode:
    call = ToolCall("search-a", name, arguments)
    action = TraceEvent(2, "assistant", "", tool_calls=(call,))
    result = TraceEvent(3, "tool", "", tool_output=output, tool_call_id="search-a")
    return SearchEpisode(2, action, call, (action,), (result,), arguments)


def test_parse_candidates_normalizes_workspace_paths_and_declarations() -> None:
    raw = (
        "/workspace/open-feature__java-sdk__1.0/src/main/java/dev/Client.java:42: "
        "public Evaluation getDoubleValue(String key) {"
    )

    found = parse_episode_candidates(_episode_with_output(raw), "open-feature/java-sdk")

    assert found == (
        CandidateLocation("src/main/java/dev/Client.java", ("getDoubleValue",), 42, raw),
    )


def test_parse_candidates_excludes_tests_and_does_not_infer_call_names() -> None:
    raw = (
        "src/test/java/dev/ClientTest.java\n"
        "src/main/java/dev/Client.java:80: provider.getDoubleValue(key);"
    )

    found = parse_episode_candidates(_episode_with_output(raw), "open-feature/java-sdk")

    assert found == (
        CandidateLocation(
            "src/main/java/dev/Client.java",
            (),
            80,
            "src/main/java/dev/Client.java:80: provider.getDoubleValue(key);",
        ),
    )


def test_parse_candidates_prefers_output_paths() -> None:
    episode = _episode_with_call(
        "grep",
        "grep -n Dfp src/main/java/Dfp.java",
        "src/main/java/Other.java:105:public class Other {}",
    )

    assert parse_episode_candidates(episode, "acme/repo") == (
        CandidateLocation(
            "src/main/java/Other.java",
            (),
            105,
            "src/main/java/Other.java:105:public class Other {}",
        ),
    )


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("code_search", '{"query":"Dfp","path":"src/main/java/Dfp.java"}'),
        ("symbol_search", '{"file_path":"src/main/java/Dfp.java","query":"Dfp"}'),
        ("grep", "grep -n 'class Dfp' src/main/java/Dfp.java"),
        ("bash", '{"command":"rg -n Dfp src/main/java/Dfp.java"}'),
    ],
)
def test_parse_candidates_falls_back_to_unique_input_file(name: str, arguments: str) -> None:
    raw = "105:public class Dfp {"
    episode = _episode_with_call(name, arguments, raw)

    assert parse_episode_candidates(episode, "acme/repo") == (
        CandidateLocation("src/main/java/Dfp.java", (), 105, raw),
    )


@pytest.mark.parametrize(
    ("arguments", "output"),
    [
        ("grep -n Dfp src/main/java/A.java src/main/java/B.java", "105:public class Dfp {}"),
        ('{"path":"src/main/java/"}', "105:public class Dfp {}"),
        ('{"path":"src/main/java/*.java"}', "105:public class Dfp {}"),
        ('{"path":"src/test/java/DfpTest.java"}', "105:public class Dfp {}"),
        ('{"query":"Dfp.java"}', "105:public class Dfp {}"),
        ("rg Dfp.java src/main/java", "105:public class Dfp {}"),
        ("cd /workspace/repo && grep src/main/java/Dfp.java", "105:public class Dfp {}"),
        ('{"path":"src/main/java/Dfp.java"}', ""),
        ('{"path":"src/main/java/Dfp.java"}', "No matches found"),
        ('{"path":"src/main/java/Dfp.java"}', "No results"),
        ('{"path":"src/main/java/Dfp.java"}', "0 results"),
        ('{"path":"src/main/java/Dfp.java"}', "[]"),
        ('{"path":"src/main/java/Dfp.java"}', '{"results":[]}'),
        ('{"path":"src/main/java/Dfp.java"}', "error: permission denied"),
        ('{"path":"src/main/java/Dfp.java"}', "rg: src/main/java/Dfp.java: Permission denied"),
    ],
)
def test_parse_candidates_rejects_ambiguous_or_non_hit_fallback(
    arguments: str, output: str
) -> None:
    episode = _episode_with_call("rg", arguments, output)

    assert parse_episode_candidates(episode, "acme/repo") == ()


def _trace_case(
    events: tuple[TraceEvent, ...], *, answer: tuple[CodeLocation, ...] = ()
) -> TraceCase:
    return TraceCase(
        repo="acme/project",
        language="java",
        instance_id="issue-1",
        trajectory_id="trace-1",
        issue_statement="Pool reuse order is inconsistent.",
        base_commit=None,
        events=events,
        raw={},
        answer=answer,
    )


def _finish_event(message: str, index: int = 10) -> TraceEvent:
    return TraceEvent(
        index,
        "assistant",
        "",
        tool_calls=(ToolCall("finish-1", "finish", f'{{"message":{message!r}}}'),),
    )


def _strict_grounder(tmp_path: Path) -> FunctionGrounder:
    path = tmp_path / "src/main/java/Foo.java"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "package sample;\n"
        "public final class Foo {\n"
        "    public void alpha() {\n"
        "        int first = 1;\n"
        "    }\n"
        "    public void beta() {\n"
        "        int second = 2;\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    return FunctionGrounder(tmp_path)


def _foo_search(output: str = "src/main/java/Foo.java") -> tuple[TraceEvent, TraceEvent]:
    return (
        TraceEvent(0, "assistant", "", "rg", "rg behavior src/main/java", None),
        TraceEvent(1, "tool", "", "rg", None, output),
    )


def _foo_view(start: int, end: int, index: int = 2) -> TraceEvent:
    return TraceEvent(
        index,
        "assistant",
        "",
        "str_replace_editor",
        f'{{"command":"view","path":"src/main/java/Foo.java","view_range":[{start},{end}]}}',
        None,
    )


def test_open_edit_and_followup_search_create_usage_evidence() -> None:
    events = (
        TraceEvent(0, "assistant", "", "rg", "rg pool src/main/java", None),
        TraceEvent(1, "tool", "", "rg", None, "src/main/java/Pool.java"),
        TraceEvent(
            2,
            "assistant",
            "",
            "str_replace_editor",
            '{"command":"view","path":"src/main/java/Pool.java"}',
            None,
        ),
        TraceEvent(3, "tool", "", "str_replace_editor", None, "class Pool {}"),
        TraceEvent(4, "assistant", "", "bash", '{"command":"rg Pool.java notes.txt"}', None),
        TraceEvent(5, "tool", "", "bash", None, "no matches"),
        TraceEvent(
            6,
            "assistant",
            "",
            "str_replace_editor",
            '{"command":"str_replace","path":"src/main/java/Pool.java"}',
            None,
        ),
    )

    episode = supervise_search_episodes(_trace_case(events)).episodes[0]

    assert [(item.file, item.kind) for item in episode.usage_evidence] == [
        ("src/main/java/Pool.java", "opened"),
        ("src/main/java/Pool.java", "searched"),
        ("src/main/java/Pool.java", "edited"),
    ]


def test_tool_output_alone_is_not_usage_evidence() -> None:
    events = (
        TraceEvent(0, "assistant", "", "rg", "rg pool src/main/java", None),
        TraceEvent(1, "tool", "", "rg", None, "src/main/java/Pool.java"),
        TraceEvent(2, "assistant", "The search completed."),
        TraceEvent(3, "tool", "", "unknown", None, "src/main/java/Pool.java"),
    )

    batch = supervise_search_episodes(_trace_case(events))

    assert batch.episodes == ()
    assert "no_usage_evidence" in batch.skip_reasons


def test_unsupported_tool_action_is_not_assistant_reference_evidence() -> None:
    events = (
        TraceEvent(0, "assistant", "", "rg", "rg pool src/main/java", None),
        TraceEvent(1, "tool", "", "rg", None, "src/main/java/Pool.java"),
        TraceEvent(
            2,
            "assistant",
            "",
            "unknown_tool",
            '{"path":"src/main/java/Pool.java"}',
            None,
        ),
    )

    batch = supervise_search_episodes(_trace_case(events))

    assert batch.episodes == ()


def test_basename_only_matches_when_unique() -> None:
    events = (
        TraceEvent(0, "assistant", "", "rg", "rg Client src/main/java", None),
        TraceEvent(
            1,
            "tool",
            "",
            "rg",
            None,
            "src/main/java/a/Client.java\nsrc/main/java/b/Client.java",
        ),
        TraceEvent(2, "assistant", "", "view", '{"path":"Client.java"}', None),
    )

    batch = supervise_search_episodes(_trace_case(events))

    assert batch.episodes == ()


def test_usage_is_assigned_to_the_most_recent_producer() -> None:
    events = (
        TraceEvent(2, "assistant", "", "rg", "rg pool src/main/java", None),
        TraceEvent(3, "tool", "", "rg", None, "src/main/java/Pool.java"),
        TraceEvent(8, "assistant", "", "rg", "rg pool src/main/java", None),
        TraceEvent(9, "tool", "", "rg", None, "src/main/java/Pool.java"),
        TraceEvent(
            10,
            "assistant",
            "",
            "str_replace_editor",
            '{"command":"view","path":"src/main/java/Pool.java"}',
            None,
        ),
    )

    batch = supervise_search_episodes(_trace_case(events))

    assert [episode.episode.anchor_event for episode in batch.episodes] == [8]


def test_complete_assistant_path_and_function_create_reference_evidence() -> None:
    events = (
        TraceEvent(0, "assistant", "", "rg", "rg select src/main/java", None),
        TraceEvent(
            1,
            "tool",
            "",
            "rg",
            None,
            "src/main/java/Pool.java:42: public void select() {",
        ),
        TraceEvent(
            2,
            "assistant",
            "src/main/java/Pool.java and select explain the ordering behavior.",
        ),
    )

    episode = supervise_search_episodes(_trace_case(events)).episodes[0]

    assert episode.answer == (CodeLocation("src/main/java/Pool.java", ("select",)),)
    assert episode.usage_evidence[0].kind == "referenced"


def test_read_range_promotes_only_the_declaration_inside_the_range() -> None:
    events = (
        TraceEvent(0, "assistant", "", "rg", "rg select src/main/java", None),
        TraceEvent(
            1,
            "tool",
            "",
            "rg",
            None,
            "src/main/java/Pool.java:42: public void select() {",
        ),
        TraceEvent(
            2,
            "assistant",
            "",
            "str_replace_editor",
            '{"command":"view","path":"src/main/java/Pool.java","view_range":[40,50]}',
            None,
        ),
    )

    episode = supervise_search_episodes(_trace_case(events)).episodes[0]

    assert episode.answer == (CodeLocation("src/main/java/Pool.java", ("select",)),)


def test_strict_grounding_requires_precise_read_after_search_result(
    tmp_path: Path,
) -> None:
    events = (
        *_foo_search("src/main/java/Foo.java:3: public void alpha() {"),
        TraceEvent(2, "assistant", "", "view", '{"path":"src/main/java/Foo.java"}', None),
        TraceEvent(3, "assistant", "src/main/java/Foo.java Foo.alpha explains the behavior."),
    )

    episode = supervise_search_episodes(
        _trace_case(events), grounder=_strict_grounder(tmp_path)
    ).episodes[0]

    assert episode.answer == (CodeLocation("src/main/java/Foo.java", ()),)


def test_strict_file_only_fallback_never_uses_legacy_function_inference() -> None:
    events = (
        *_foo_search("src/main/java/Foo.java:3: public void alpha() {"),
        _foo_view(3, 5),
        TraceEvent(3, "assistant", "src/main/java/Foo.java Foo.alpha is relevant."),
    )

    episode = supervise_search_episodes(_trace_case(events), strict_functions=True).episodes[0]

    assert episode.answer == (CodeLocation("src/main/java/Foo.java", ()),)


def test_precise_sed_is_file_evidence_only_in_strict_mode() -> None:
    events = (
        *_foo_search(),
        TraceEvent(
            2,
            "assistant",
            "",
            "bash",
            "sed -n '3,5p' src/main/java/Foo.java",
            None,
        ),
    )
    case = _trace_case(events)

    assert supervise_search_episodes(case).episodes == ()
    assert supervise_search_episodes(case, strict_functions=True).episodes[0].answer == (
        CodeLocation("src/main/java/Foo.java", ()),
    )


def test_strict_grounding_does_not_let_one_view_confirm_itself(tmp_path: Path) -> None:
    events = (*_foo_search(), _foo_view(3, 5))

    episode = supervise_search_episodes(
        _trace_case(events), grounder=_strict_grounder(tmp_path)
    ).episodes[0]

    assert episode.answer == (CodeLocation("src/main/java/Foo.java", ()),)


def test_class_gold_requires_later_independent_use_after_declaration_read(tmp_path: Path) -> None:
    file = "src/main/java/Dfp.java"
    path = tmp_path / file
    path.parent.mkdir(parents=True)
    path.write_text("\n" * 104 + "public class Dfp {}\n", encoding="utf-8")
    events = (
        TraceEvent(0, "assistant", "", "grep", f"grep -n Dfp {file}"),
        TraceEvent(1, "tool", "", "grep", tool_output="105:public class Dfp {}"),
        TraceEvent(2, "assistant", "", "view", f'{{"path":"{file}","view_range":[100,115]}}'),
        TraceEvent(3, "assistant", "Dfp controls the numeric representation."),
    )
    case = _trace_case(events)
    grounder = FunctionGrounder(tmp_path)

    read_only = supervise_search_episodes(_trace_case(events[:3]), grounder=grounder).episodes[0]
    confirmed = supervise_search_episodes(case, grounder=grounder).episodes[0]

    assert read_only.answer == (CodeLocation(file, ()),)
    assert confirmed.answer == (CodeLocation(file, (), ("Dfp",)),)
    assert confirmed.usage_evidence[-1].classes == ("Dfp",)


@pytest.mark.parametrize(
    "later_event",
    [
        TraceEvent(3, "tool", "", "view", tool_output="Dfp is here"),
        _finish_event("Changed src/main/java/Foo.java and Foo.", index=3),
    ],
)
def test_class_gold_ignores_tool_output_and_finish(tmp_path: Path, later_event: TraceEvent) -> None:
    events = (*_foo_search(), _foo_view(2, 2), later_event)

    episode = supervise_search_episodes(
        _trace_case(events), grounder=_strict_grounder(tmp_path)
    ).episodes[0]

    assert episode.answer == (CodeLocation("src/main/java/Foo.java", ()),)


def test_class_gold_rejects_method_only_read_and_replaced_producer(tmp_path: Path) -> None:
    grounder = _strict_grounder(tmp_path)
    method_only = (*_foo_search(), _foo_view(3, 5), TraceEvent(3, "assistant", "Foo matters."))
    replaced = (
        *_foo_search(),
        _foo_view(2, 2),
        TraceEvent(3, "assistant", "", "rg", "rg second src/main/java"),
        TraceEvent(4, "tool", "", "rg", tool_output="src/main/java/Foo.java"),
        TraceEvent(5, "assistant", "Foo matters."),
    )

    assert supervise_search_episodes(_trace_case(method_only), grounder=grounder).episodes[
        0
    ].answer == (CodeLocation("src/main/java/Foo.java", ()),)
    assert all(
        item.answer == (CodeLocation("src/main/java/Foo.java", ()),)
        for item in supervise_search_episodes(_trace_case(replaced), grounder=grounder).episodes
    )


def test_strict_grounding_confirms_viewed_function_from_later_reference(
    tmp_path: Path,
) -> None:
    events = (
        *_foo_search(),
        _foo_view(3, 5),
        TraceEvent(3, "assistant", "src/main/java/Foo.java Foo.alpha controls the behavior."),
    )

    episode = supervise_search_episodes(
        _trace_case(events), grounder=_strict_grounder(tmp_path)
    ).episodes[0]

    assert episode.answer == (CodeLocation("src/main/java/Foo.java", ("alpha",)),)


def test_strict_grounding_accepts_unique_basename_with_pending_function(
    tmp_path: Path,
) -> None:
    events = (
        *_foo_search(),
        _foo_view(3, 5),
        TraceEvent(3, "assistant", "Foo.java Foo.alpha controls the behavior."),
    )

    episode = supervise_search_episodes(
        _trace_case(events), grounder=_strict_grounder(tmp_path)
    ).episodes[0]

    assert episode.answer == (CodeLocation("src/main/java/Foo.java", ("alpha",)),)


def test_strict_grounding_accepts_unambiguous_later_function_search(
    tmp_path: Path,
) -> None:
    events = (
        *_foo_search(),
        _foo_view(3, 5),
        TraceEvent(3, "assistant", "", "bash", "rg alpha src/main/java", None),
    )

    episode = supervise_search_episodes(
        _trace_case(events), grounder=_strict_grounder(tmp_path)
    ).episodes[0]

    assert episode.answer == (CodeLocation("src/main/java/Foo.java", ("alpha",)),)


def test_strict_grounding_rejects_ambiguous_later_function_search(
    tmp_path: Path,
) -> None:
    grounder = _strict_grounder(tmp_path)
    bar = tmp_path / "src/main/java/Bar.java"
    bar.write_text(
        "public final class Bar {\n    public void alpha() {}\n}\n",
        encoding="utf-8",
    )
    events = (
        *_foo_search("src/main/java/Foo.java\nsrc/main/java/Bar.java"),
        _foo_view(3, 5),
        TraceEvent(
            3,
            "assistant",
            "",
            "str_replace_editor",
            '{"command":"view","path":"src/main/java/Bar.java","view_range":[2,2]}',
            None,
        ),
        TraceEvent(4, "assistant", "", "bash", "rg alpha src/main/java", None),
    )

    episode = supervise_search_episodes(_trace_case(events), grounder=grounder).episodes[0]

    assert episode.answer == (
        CodeLocation("src/main/java/Foo.java", ()),
        CodeLocation("src/main/java/Bar.java", ()),
    )


def test_strict_grounding_keeps_only_used_functions_from_wide_range(
    tmp_path: Path,
) -> None:
    events = (
        *_foo_search(),
        _foo_view(3, 8),
        TraceEvent(3, "assistant", "src/main/java/Foo.java Foo.beta is the relevant path."),
    )

    episode = supervise_search_episodes(
        _trace_case(events), grounder=_strict_grounder(tmp_path)
    ).episodes[0]

    assert episode.answer == (CodeLocation("src/main/java/Foo.java", ("beta",)),)


def test_strict_grounding_allows_multiple_later_confirmed_functions(tmp_path: Path) -> None:
    events = (
        *_foo_search(),
        _foo_view(3, 8),
        TraceEvent(3, "assistant", "src/main/java/Foo.java Foo.alpha starts the analysis."),
        TraceEvent(4, "assistant", "src/main/java/Foo.java Foo.beta completes the analysis."),
    )

    episode = supervise_search_episodes(
        _trace_case(events), grounder=_strict_grounder(tmp_path)
    ).episodes[0]

    assert episode.answer == (CodeLocation("src/main/java/Foo.java", ("alpha", "beta")),)


def test_strict_grounding_later_narrow_read_confirms_only_earlier_pending(
    tmp_path: Path,
) -> None:
    events = (*_foo_search(), _foo_view(3, 8), _foo_view(3, 5, index=3))

    episode = supervise_search_episodes(
        _trace_case(events), grounder=_strict_grounder(tmp_path)
    ).episodes[0]

    assert episode.answer == (CodeLocation("src/main/java/Foo.java", ("alpha",)),)


def test_strict_grounding_ignores_function_names_only_in_tool_output(
    tmp_path: Path,
) -> None:
    events = (
        *_foo_search(),
        _foo_view(3, 5),
        TraceEvent(3, "tool", "", "view", None, "public void alpha() {}"),
    )

    episode = supervise_search_episodes(
        _trace_case(events), grounder=_strict_grounder(tmp_path)
    ).episodes[0]

    assert episode.answer == (CodeLocation("src/main/java/Foo.java", ()),)


def test_strict_grounding_parses_sed_ranges_and_single_lines(tmp_path: Path) -> None:
    for command in (
        "sed -n '3,5p' src/main/java/Foo.java",
        "sed -n '3p' src/main/java/Foo.java",
    ):
        events = (
            *_foo_search(),
            TraceEvent(2, "assistant", "", "bash", command, None),
            TraceEvent(3, "assistant", "src/main/java/Foo.java Foo.alpha is relevant."),
        )

        episode = supervise_search_episodes(
            _trace_case(events), grounder=_strict_grounder(tmp_path)
        ).episodes[0]

        assert episode.answer == (CodeLocation("src/main/java/Foo.java", ("alpha",)),)


def test_strict_grounding_rejects_sed_range_without_quiet_flag() -> None:
    events = (
        *_foo_search(),
        TraceEvent(
            2,
            "assistant",
            "",
            "bash",
            "sed '3p' src/main/java/Foo.java",
            None,
        ),
    )

    assert supervise_search_episodes(_trace_case(events), strict_functions=True).episodes == ()


def test_strict_grounding_edit_confirms_only_existing_pending_function(
    tmp_path: Path,
) -> None:
    events = (
        *_foo_search(),
        _foo_view(3, 5),
        TraceEvent(
            3,
            "assistant",
            "",
            "str_replace_editor",
            '{"command":"str_replace","path":"src/main/java/Foo.java",'
            '"new_str":"public void alpha() {} public void addedLater() {}"}',
            None,
        ),
    )

    episode = supervise_search_episodes(
        _trace_case(events), grounder=_strict_grounder(tmp_path)
    ).episodes[0]

    assert episode.answer == (CodeLocation("src/main/java/Foo.java", ("alpha",)),)


def test_strict_grounding_later_search_supersedes_pending_function(
    tmp_path: Path,
) -> None:
    events = (
        *_foo_search(),
        _foo_view(3, 5),
        TraceEvent(3, "assistant", "", "rg", "rg second src/main/java", None),
        TraceEvent(4, "tool", "", "rg", None, "src/main/java/Foo.java"),
        TraceEvent(5, "assistant", "src/main/java/Foo.java Foo.alpha is relevant."),
    )

    episodes = supervise_search_episodes(
        _trace_case(events), grounder=_strict_grounder(tmp_path)
    ).episodes

    assert len(episodes) == 2
    assert all(item.answer == (CodeLocation("src/main/java/Foo.java", ()),) for item in episodes)


def test_strict_grounding_final_answer_confirms_only_pending_existing_function(
    tmp_path: Path,
) -> None:
    events = (
        *_foo_search(),
        _foo_view(3, 5),
        _finish_event(
            "Changed src/main/java/Foo.java alpha and addedLater to fix the behavior.",
            index=3,
        ),
    )

    episode = supervise_search_episodes(
        _trace_case(events), grounder=_strict_grounder(tmp_path)
    ).episodes[0]

    assert episode.answer == (CodeLocation("src/main/java/Foo.java", ("alpha",)),)


def test_strict_grounding_deduplicates_final_evidence_after_repeated_reads(
    tmp_path: Path,
) -> None:
    events = (
        *_foo_search(),
        _foo_view(3, 5),
        _foo_view(3, 5, index=3),
        _finish_event("Changed src/main/java/Foo.java alpha to fix the behavior.", index=4),
    )

    episode = supervise_search_episodes(
        _trace_case(events), grounder=_strict_grounder(tmp_path)
    ).episodes[0]

    assert sum(item.kind == "final_answer" for item in episode.usage_evidence) == 1


def test_strict_grounding_tracks_same_event_search_producers_by_position(
    tmp_path: Path,
) -> None:
    events = (
        TraceEvent(
            0,
            "assistant",
            "",
            tool_calls=(
                ToolCall("foo", "rg", "rg Foo src/main/java"),
                ToolCall("bar", "rg", "rg Bar src/main/java"),
            ),
        ),
        TraceEvent(1, "tool", "", tool_output="src/main/java/Foo.java", tool_call_id="foo"),
        TraceEvent(2, "tool", "", tool_output="src/main/java/Bar.java", tool_call_id="bar"),
        _foo_view(3, 5, index=3),
        _finish_event("Changed src/main/java/Foo.java alpha to fix the behavior.", index=4),
    )

    episodes = supervise_search_episodes(
        _trace_case(events), grounder=_strict_grounder(tmp_path)
    ).episodes

    assert len(episodes) == 1
    assert episodes[0].answer == (CodeLocation("src/main/java/Foo.java", ("alpha",)),)


def test_gold_files_are_removed_from_candidate_answers() -> None:
    events = (
        TraceEvent(0, "assistant", "", "rg", "rg pool src/main/java", None),
        TraceEvent(
            1,
            "tool",
            "",
            "rg",
            None,
            "src/main/java/Pool.java\nsrc/main/java/PoolConfig.java",
        ),
        TraceEvent(2, "assistant", "", "view", '{"path":"src/main/java/Pool.java"}', None),
    )

    episode = supervise_search_episodes(_trace_case(events)).episodes[0]

    assert episode.answer == (CodeLocation("src/main/java/Pool.java", ()),)
    assert episode.candidate_answers == (CodeLocation("src/main/java/PoolConfig.java", ()),)


def test_final_answer_enriches_empty_gold_with_functions_seen_in_edits() -> None:
    events = (
        TraceEvent(0, "assistant", "", "rg", "rg PageRequest src/main/java", None),
        TraceEvent(
            1,
            "tool",
            "",
            "rg",
            None,
            "src/main/java/PageRequest.java:1: public void existingMethod() {",
        ),
        TraceEvent(
            2,
            "assistant",
            "",
            "view",
            '{"path":"src/main/java/PageRequest.java"}',
            None,
        ),
        TraceEvent(
            3,
            "assistant",
            "",
            "str_replace_editor",
            '{"command":"str_replace","path":"src/main/java/PageRequest.java",'
            '"new_str":"public static PageRequest ofPage(long page) {\\n'
            "return new Pagination(page);\\n}"
            '\\npublic static Cursor forKey(Object... values) {\\n}"}',
            None,
        ),
        TraceEvent(
            4,
            "assistant",
            "",
            tool_calls=(
                ToolCall(
                    "finish-1",
                    "finish",
                    '{"message":"Added PageRequest.ofPage(...) to '
                    "/workspace/acme__project__1.0/src/main/java/PageRequest.java. "
                    "It delegates to the Pagination record, whose constructor performs "
                    "all input validation for page size and cursor state. "
                    'Cursor.forKey(...) already exists."}',
                ),
            ),
        ),
    )

    episode = supervise_search_episodes(_trace_case(events)).episodes[0]

    assert episode.answer == (CodeLocation("src/main/java/PageRequest.java", ("ofPage",)),)
    assert episode.usage_evidence[-1].kind == "final_answer"
    assert episode.usage_evidence[-1].functions == ("ofPage",)


def test_final_answer_does_not_promote_candidate_without_edit_evidence() -> None:
    events = (
        TraceEvent(0, "assistant", "", "rg", "rg pool src/main/java", None),
        TraceEvent(
            1,
            "tool",
            "",
            "rg",
            None,
            "src/main/java/Pool.java\nsrc/main/java/PoolConfig.java",
        ),
        TraceEvent(2, "assistant", "", "view", '{"path":"src/main/java/Pool.java"}', None),
        TraceEvent(
            3,
            "assistant",
            "",
            tool_calls=(
                ToolCall(
                    "finish-1",
                    "finish",
                    '{"message":"Changed PoolConfig.configure() in '
                    '/workspace/acme__project__1.0/src/main/java/PoolConfig.java."}',
                ),
            ),
        ),
    )

    episode = supervise_search_episodes(_trace_case(events)).episodes[0]

    assert episode.answer == (CodeLocation("src/main/java/Pool.java", ()),)
    assert episode.candidate_answers == (CodeLocation("src/main/java/PoolConfig.java", ()),)
    assert all(item.kind != "final_answer" for item in episode.usage_evidence)


def test_trace_answer_extracts_existing_file_and_explicit_function() -> None:
    case = _trace_case(
        (_finish_event("Updated Navigation.afterCursor() in src/main/java/Navigation.java."),),
        answer=(CodeLocation("src/main/java/Navigation.java", ("afterCursor",)),),
    )

    assert extract_trace_answer(case) == (
        CodeLocation("src/main/java/Navigation.java", ("afterCursor",)),
    )


def test_trace_answer_recovers_explicit_function_from_edit() -> None:
    case = _trace_case(
        (
            TraceEvent(
                1,
                "assistant",
                "",
                "str_replace_editor",
                '{"command":"str_replace","path":"src/main/java/Navigation.java",'
                '"new_str":"public void afterCursor() {}"}',
                None,
            ),
            _finish_event("Updated Navigation.afterCursor() in src/main/java/Navigation.java."),
        ),
        answer=(CodeLocation("src/main/java/Navigation.java", ()),),
    )

    assert extract_trace_answer(case) == (
        CodeLocation("src/main/java/Navigation.java", ("afterCursor",)),
    )


def test_trace_answer_accepts_only_a_unique_basename() -> None:
    case = _trace_case(
        (_finish_event("The behavior is implemented by Navigation.java."),),
        answer=(CodeLocation("src/main/java/Navigation.java", ()),),
    )

    assert extract_trace_answer(case) == (CodeLocation("src/main/java/Navigation.java", ()),)


def test_trace_answer_rejects_ambiguous_basename() -> None:
    case = _trace_case(
        (_finish_event("The behavior is implemented by Navigation.java."),),
        answer=(
            CodeLocation("module-a/src/Navigation.java", ()),
            CodeLocation("module-b/src/Navigation.java", ()),
        ),
    )

    assert extract_trace_answer(case) == ()


def test_trace_answer_accepts_backticked_exact_path_with_ambiguous_basename() -> None:
    case = _trace_case(
        (_finish_event("Updated `module-a/src/Navigation.java`."),),
        answer=(
            CodeLocation("module-a/src/Navigation.java", ()),
            CodeLocation("module-b/src/Navigation.java", ()),
        ),
    )

    assert extract_trace_answer(case) == (CodeLocation("module-a/src/Navigation.java", ()),)


def test_trace_answer_ignores_missing_or_malformed_finish_message() -> None:
    missing = _trace_case(())
    malformed = _trace_case(
        (
            TraceEvent(
                1,
                "assistant",
                "",
                tool_calls=(ToolCall("finish-1", "finish", '{"message": 42}'),),
            ),
        )
    )

    assert extract_trace_answer(missing) == ()
    assert extract_trace_answer(malformed) == ()


def test_trace_answer_requires_qualification_for_shared_function_name() -> None:
    answers = (
        CodeLocation("src/main/java/First.java", ("run",)),
        CodeLocation("src/main/java/Second.java", ("run",)),
    )
    unqualified = _trace_case(
        (_finish_event("First.java and Second.java use run()."),), answer=answers
    )
    qualified = _trace_case(
        (_finish_event("First.java uses First.run(); Second.java is involved."),),
        answer=answers,
    )

    assert extract_trace_answer(unqualified) == (
        CodeLocation("src/main/java/First.java", ()),
        CodeLocation("src/main/java/Second.java", ()),
    )
    assert extract_trace_answer(qualified)[0].functions == ("run",)
    assert extract_trace_answer(qualified)[1].functions == ()


def test_exact_duplicate_episodes_keep_the_later_search() -> None:
    events = (
        TraceEvent(0, "assistant", "", "rg", "rg pool src/main/java", None),
        TraceEvent(1, "tool", "", "rg", None, "src/main/java/Pool.java"),
        TraceEvent(2, "assistant", "", "view", '{"path":"src/main/java/Pool.java"}', None),
        TraceEvent(4, "assistant", "", "rg", "rg pool src/main/java", None),
        TraceEvent(5, "tool", "", "rg", None, "src/main/java/Pool.java"),
        TraceEvent(6, "assistant", "", "view", '{"path":"src/main/java/Pool.java"}', None),
    )

    batch = supervise_search_episodes(_trace_case(events))

    assert [episode.episode.anchor_event for episode in batch.episodes] == [4]
    assert "duplicate_episode" in batch.skip_reasons
